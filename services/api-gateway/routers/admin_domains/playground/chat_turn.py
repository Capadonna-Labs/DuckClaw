"""Lógica compartida de turno chat/voz para admin playground."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from fastapi.responses import StreamingResponse

from core.agent_chat import invoke_chat, invoke_chat_sse_body
from core.background_tasks import spawn_background
from core.chat_visual_artifacts import admin_visual_fields_from_invoke_result
from core.models import ChatRequest
from duckclaw.channels import GatewayDeliveryContext
from routers.admin_domains.admin_common import admin_audit, problem
from routers.admin_domains.playground.project_rag_context import project_context_message
from routers.admin_domains.playground.schemas import (
    PlaygroundChatBody,
    PlaygroundDocumentIn,
    PlaygroundImageIn,
)
from routers.admin_domains.playground.team_context import playground_team_context
from routers.admin_domains.playground.tenant_resolution import gateway_effective_tenant_id
from routers.admin_domains.playground.vault_access import resolved_vault_for_admin_chat

_log = logging.getLogger("duckclaw.gateway.playground")


@dataclass
class PlaygroundActorTurn:
    wid: str
    project_id: str
    knowledge_scope: str
    eff_tenant: str
    profile: dict[str, Any]
    catalog_allowed: bool
    project_context: dict[str, Any] | None


def resolve_playground_actor_turn(
    actor: str,
    *,
    worker_id: str,
    project_id: str | None,
    knowledge_scope: str | None = None,
    chat_id: str = "",
) -> PlaygroundActorTurn:
    from core.admin_identity import (
        get_visible_worker_for_actor,
        open_gateway_db,
        project_context_for_actor,
        resolve_playground_worker_for_project,
    )
    from duckclaw.admin_user_profiles import ensure_profile_for_user

    project_id_clean = (project_id or "").strip()
    wid = re.sub(r"[^a-zA-Z0-9_-]", "", worker_id.strip())
    if not wid:
        raise problem(400, "worker_id requerido", worker_id or "")
    profile: dict[str, Any] = {
        "email": actor,
        "tenant_id": gateway_effective_tenant_id("default"),
        "telegram_user_id": "",
    }
    catalog_allowed = False
    project_context: dict[str, Any] | None = None
    try:
        with open_gateway_db(read_only=True) as db:
            profile = ensure_profile_for_user(db, email=actor)
            # Project scope remaps ``default`` → project coordinator even when the
            # scaffold ``default`` row is not itself catalog-visible.
            if project_id_clean:
                try:
                    wid, project_id_clean = resolve_playground_worker_for_project(
                        db,
                        actor_email=actor,
                        project_id=project_id_clean,
                        worker_id=wid,
                    )
                except PermissionError as exc:
                    raise problem(403, str(exc), wid) from exc
                project_context = project_context_for_actor(
                    db,
                    actor_email=actor,
                    project_id=project_id_clean,
                )
            if get_visible_worker_for_actor(db, actor_email=actor, worker_id=wid):
                catalog_allowed = True
    except FileNotFoundError:
        pass
    eff_tenant = str(profile.get("tenant_id") or "").strip() or gateway_effective_tenant_id("default")
    scope = "platform"
    try:
        with open_gateway_db(read_only=True) as db:
            from routers.admin_domains.playground.knowledge_scope_resolution import (
                resolve_playground_knowledge_scope,
            )

            scope = resolve_playground_knowledge_scope(
                db,
                chat_id=chat_id,
                tenant_id=eff_tenant,
                project_id=project_id_clean,
                body_scope=knowledge_scope,
            )
    except FileNotFoundError:
        from duckclaw.knowledge_scope import default_knowledge_scope_for_project, normalize_knowledge_scope

        scope = normalize_knowledge_scope(
            knowledge_scope or default_knowledge_scope_for_project(project_id_clean),
            project_id=project_id_clean,
        )
    return PlaygroundActorTurn(
        wid=wid,
        project_id=project_id_clean,
        knowledge_scope=scope,
        eff_tenant=eff_tenant,
        profile=profile,
        catalog_allowed=catalog_allowed,
        project_context=project_context,
    )


def enforce_playground_worker_access(
    *,
    wid: str,
    catalog_allowed: bool,
    team_ctx: dict[str, Any],
    actor: str,
    request: Request,
) -> None:
    del team_ctx, actor, request
    if not catalog_allowed:
        raise problem(403, "Worker no asignado al catálogo del actor", wid)


def _playground_message_is_fly_command(*, user_incoming: str, message: str) -> bool:
    """Slash/fly commands no deben pasar por VLM (evita 502 MLX colgado en paralelo)."""
    from duckclaw.commands.fast_replies import resolve_fly_command_text

    fly_cmd = resolve_fly_command_text(user_incoming=user_incoming, message=message)
    return fly_cmd.startswith("/")


async def ingest_playground_message_with_images(
    msg: str,
    images: list[PlaygroundImageIn],
    *,
    eff_tenant: str,
) -> str:
    from core.comfyui_inbound import ingest_admin_visual_edit_inbound, should_route_comfyui_edit
    from core.vlm_ingest import decode_admin_image_b64, enrich_message_with_admin_images

    if should_route_comfyui_edit(has_visual=True, caption=msg):
        first_image = images[0]
        try:
            return ingest_admin_visual_edit_inbound(
                image_bytes=decode_admin_image_b64(first_image.data_base64),
                caption=msg,
                tenant_id=eff_tenant,
                mime_type=first_image.mime_type,
            )
        except ValueError as exc:
            raise problem(400, str(exc), "images") from exc
        except Exception as exc:
            raise problem(502, "Error preparando imagen para edición", str(exc)) from exc
    try:
        # Attachment ingest siempre; VLM solo si la caption pide análisis visual.
        return await enrich_message_with_admin_images(
            msg,
            [img.model_dump() for img in images],
            tenant_id=eff_tenant,
        )
    except ValueError as exc:
        raise problem(400, str(exc), "images") from exc
    except Exception as exc:
        raise problem(502, "Error procesando imagen adjunta", str(exc)) from exc


_CHAT_DOC_MAX_BYTES = 5 * 1024 * 1024
_CHAT_DOC_MAX_CHARS_PER_FILE = 50_000
_CHAT_DOC_MAX_CHARS_TOTAL = 120_000


def _decode_playground_document_b64(data_base64: str) -> bytes:
    import base64

    raw = (data_base64 or "").strip()
    if not raw:
        raise ValueError("data_base64 vacío")
    try:
        return base64.b64decode(raw, validate=False)
    except Exception as exc:
        raise ValueError("data_base64 inválido") from exc


def _document_bytes_to_text(*, data: bytes, filename: str) -> str:
    from pathlib import Path

    from duckclaw.document_toolbox.extract import convert_bytes_to_text
    from duckclaw.document_toolbox.registry import EXTRACT_SUFFIXES, INGEST_NATIVE_SUFFIXES

    suffix = Path(filename).suffix.lower()
    if suffix in INGEST_NATIVE_SUFFIXES:
        return data.decode("utf-8", errors="replace").strip()
    if suffix in EXTRACT_SUFFIXES:
        return convert_bytes_to_text(data=data, filename=filename)
    allowed = ", ".join(sorted(INGEST_NATIVE_SUFFIXES | EXTRACT_SUFFIXES))
    raise ValueError(f"Extensión no admitida ({suffix or 'sin extensión'}). Permitidas: {allowed}")


def enrich_message_with_playground_documents(
    msg: str,
    documents: list[PlaygroundDocumentIn],
    *,
    tenant_id: str = "",
) -> tuple[str, list[str]]:
    """Extrae texto, guarda copia en inbound/ y antepone bloque al mensaje.

    La copia en vault es independiente del archivo original del usuario.
    La extracción siempre usa temp (document_toolbox); el original del usuario
    nunca se abre en escritura.
    """
    if not documents:
        return msg, []

    from core.comfyui_inbound import save_inbound_bytes_for_tenant

    tid = (tenant_id or "").strip()
    blocks: list[str] = []
    names: list[str] = []
    saved_paths: list[str] = []
    total_chars = 0
    for doc in documents:
        name = (doc.filename or "").replace("\\", "/").split("/")[-1].strip() or "documento"
        names.append(name)
        raw = _decode_playground_document_b64(doc.data_base64)
        if len(raw) > _CHAT_DOC_MAX_BYTES:
            raise ValueError(f"{name}: supera {_CHAT_DOC_MAX_BYTES // (1024 * 1024)} MB")
        text = _document_bytes_to_text(data=raw, filename=name)
        if not text:
            raise ValueError(f"{name}: no se extrajo texto")
        saved_path = ""
        if tid:
            try:
                saved = save_inbound_bytes_for_tenant(
                    raw,
                    tid,
                    mime_type=(doc.mime_type or "").strip() or "application/octet-stream",
                    filename=name,
                )
                saved_path = str(saved)
                saved_paths.append(saved_path)
            except Exception as exc:
                _log.warning("playground doc inbound copy failed for %s: %s", name, exc)
                saved_path = ""
        remaining = _CHAT_DOC_MAX_CHARS_TOTAL - total_chars
        if remaining <= 0:
            line = f"[Documento adjunto: {name}]"
            if saved_path:
                line += f"\npath={saved_path}\n(omitido: límite total de contexto; usa extract_document_text con este path)"
            else:
                line += "\n(omitido: límite total de contexto)"
            blocks.append(line)
            continue
        clipped = text[: min(_CHAT_DOC_MAX_CHARS_PER_FILE, remaining)]
        if len(text) > len(clipped):
            clipped = f"{clipped}\n…[truncado]"
        total_chars += len(clipped)
        header = f"[Documento adjunto: {name}]"
        if saved_path:
            header += (
                f"\npath={saved_path}\n"
                "(Copia en vault inbound; el archivo original del usuario no se modifica. "
                "Si necesitas re-leer o el texto está truncado, usa extract_document_text con este path.)"
            )
        blocks.append(f"{header}\n{clipped}")

    prefix = "\n\n".join(blocks)
    header = (
        "[DOCUMENTOS_ADJUNTOS] El usuario adjuntó "
        f"{len(names)} archivo(s); su contenido extraído va a continuación."
    )
    if saved_paths:
        listing = "\n".join(f"documento_{i} → {p}" for i, p in enumerate(saved_paths, start=1))
        header = f"{header}\nCopias en el vault inbound (no son el archivo original).\n{listing}"
    prefix = f"{header}\n\n{prefix}"
    body = (msg or "").strip()
    if body:
        return f"{prefix}\n\n--- Mensaje del usuario ---\n{body}", names
    return (
        f"{prefix}\n\n--- Mensaje del usuario ---\n"
        "Revisa los documentos adjuntos y responde según el contenido.",
        names,
    )


@dataclass
class PlaygroundPreparedChat:
    wid: str
    project_id: str
    knowledge_scope: str
    eff_tenant: str
    msg: str
    original_user_message: str | None
    session_id: str
    guard_user_id: str
    vault_path: str
    rag_context_count: int
    chat: ChatRequest


async def prepare_playground_chat_turn(
    body: PlaygroundChatBody,
    *,
    actor: str,
    request: Request,
    telegram_user_id_override: str | None = None,
) -> PlaygroundPreparedChat:
    turn = await asyncio.to_thread(
        resolve_playground_actor_turn,
        actor,
        worker_id=body.worker_id,
        project_id=body.project_id,
        knowledge_scope=body.knowledge_scope,
        chat_id=body.chat_id,
    )
    msg = (body.message or "").strip()
    original_user_message = ((body.user_incoming or "").strip() or msg)
    if not msg and not body.images and not body.documents:
        raise problem(400, "message, images o documents requeridos", "")
    # Si un directive skill matchea, "msg" (lo que ve el LLM) queda con la instrucción
    # antepuesta, pero "original_user_message" (lo que se persiste en historial) se deja
    # intacto — el usuario ve lo que realmente escribió, no el ensayo inyectado.
    fly_check_incoming = original_user_message
    if msg.startswith("/"):
        from core.admin_identity import effective_actor_email
        from routers.admin_domains.playground.directive_skills import extract_directive_skill

        msg, directive_rest = await asyncio.to_thread(
            extract_directive_skill,
            msg,
            tenant_id=turn.eff_tenant,
            actor_email=effective_actor_email(actor),
        )
        if directive_rest is not None:
            # Matchéo un directive skill: ya no es fly command, es un turno normal
            # (con adjuntos/RAG habilitados) cuyo texto real es "directive_rest".
            fly_check_incoming = directive_rest
    elif msg.startswith("[Canal voz en vivo") and (body.user_incoming or "").strip():
        # Live voice: "skill/comando <nombre>" spoken instead of typed "/nombre".
        from core.admin_identity import effective_actor_email
        from routers.admin_domains.playground.directive_skills import extract_spoken_directive_skill

        spoken = body.user_incoming.strip()
        expanded, directive_rest = await asyncio.to_thread(
            extract_spoken_directive_skill,
            spoken,
            tenant_id=turn.eff_tenant,
            actor_email=effective_actor_email(actor),
        )
        if directive_rest is not None:
            # Keep the voice-channel prefix (short spoken reply) ahead of the directive.
            msg = msg[: len(msg) - len(spoken)] + expanded if msg.endswith(spoken) else expanded
            fly_check_incoming = directive_rest
    is_fly = _playground_message_is_fly_command(
        user_incoming=fly_check_incoming,
        message=msg,
    )
    doc_names: list[str] = []
    if body.documents and not is_fly:
        try:
            msg, doc_names = enrich_message_with_playground_documents(
                msg,
                body.documents,
                tenant_id=turn.eff_tenant,
            )
        except ValueError as exc:
            raise problem(400, str(exc), "documents") from exc
        except Exception as exc:
            raise problem(502, "Error extrayendo texto del documento", str(exc)) from exc
        if not original_user_message:
            original_user_message = "📎 " + ", ".join(doc_names) if doc_names else "📎 documento"
        admin_audit(
            "playground.chat.documents",
            (body.chat_id or "admin-playground").strip() or "admin-playground",
            f"count={len(body.documents)} names={','.join(doc_names)[:200]}",
            actor=actor,
        )
    if body.images and not is_fly:
        msg = await ingest_playground_message_with_images(msg, body.images, eff_tenant=turn.eff_tenant)
        if not original_user_message or original_user_message.startswith("📎 "):
            from core.vlm_ingest import default_intent_for_image_only_turn

            if not (body.user_incoming or "").strip() and not (body.message or "").strip():
                original_user_message = default_intent_for_image_only_turn(msg)
    if not msg:
        raise problem(400, "message vacío tras adjuntos", body.message)

    team_ctx = playground_team_context(
        telegram_user_id=turn.profile.get("telegram_user_id") or telegram_user_id_override or body.telegram_user_id,
        tenant_id=turn.eff_tenant,
        chat_id=body.chat_id,
    )
    enforce_playground_worker_access(
        wid=turn.wid,
        catalog_allowed=turn.catalog_allowed,
        team_ctx=team_ctx,
        actor=actor,
        request=request,
    )

    session_id = (body.chat_id or "admin-playground").strip() or "admin-playground"
    if body.images:
        admin_audit(
            "playground.chat.images",
            session_id,
            f"count={len(body.images)}",
            actor=actor,
        )
    owner_uid = str(team_ctx.get("telegram_user_id") or "").strip()
    guard_user_id = owner_uid or (actor or "admin-ui")

    vault_info = await resolved_vault_for_admin_chat(
        session_id,
        team_ctx,
        turn.wid,
        body_override=(body.vault_db_path or "").strip() or None,
        request=request,
    )
    vault_path = vault_info.get("effective_path") or ""
    rag_context_count = 0
    msg, rag_context_count = await asyncio.to_thread(
        project_context_message,
        msg=msg,
        project_context=turn.project_context,
        worker_id=turn.wid,
        tenant_id=turn.eff_tenant,
        project_id=turn.project_id,
        knowledge_scope=turn.knowledge_scope,
    )
    from routers.admin_domains.playground.canvas_context import enrich_message_with_canvas_context

    msg = enrich_message_with_canvas_context(
        msg=msg,
        chat_id=session_id,
        vault_path=vault_path,
    )

    chat = ChatRequest(
        message=msg,
        user_incoming=original_user_message or None,
        # El texto original se persiste en historial; el grafo recibe el adjunto
        # extraído para que un handoff al worker no lo descarte.
        graph_user_incoming=msg if doc_names else None,
        # Aísla el análisis actual de respuestas anteriores que pueden haber
        # derivado a un menú de herramientas/DB.
        document_turn=bool(doc_names),
        chat_id=session_id,
        user_id=guard_user_id,
        username=actor or guard_user_id,
        chat_type="private",
        tenant_id=turn.eff_tenant,
        project_id=turn.project_id,
        knowledge_scope=turn.knowledge_scope,
        stream=body.stream,
        vault_db_path=vault_path or None,
    )
    return PlaygroundPreparedChat(
        wid=turn.wid,
        project_id=turn.project_id,
        knowledge_scope=turn.knowledge_scope,
        eff_tenant=turn.eff_tenant,
        msg=msg,
        original_user_message=original_user_message,
        session_id=session_id,
        guard_user_id=guard_user_id,
        vault_path=vault_path,
        rag_context_count=rag_context_count,
        chat=chat,
    )


async def prepare_playground_voice_turn(
    *,
    actor: str,
    worker_id: str,
    chat_id: str,
    project_id: str | None,
    knowledge_scope: str | None = None,
    msg: str,
    request: Request,
) -> PlaygroundPreparedChat:
    turn = await asyncio.to_thread(
        resolve_playground_actor_turn,
        actor,
        worker_id=worker_id,
        project_id=project_id,
        knowledge_scope=knowledge_scope,
        chat_id=chat_id,
    )
    team_ctx = playground_team_context(tenant_id=turn.eff_tenant, chat_id=chat_id)
    if not turn.catalog_allowed:
        raise problem(403, "Worker no asignado al catálogo del actor", turn.wid)

    session_id = (chat_id or "admin-playground").strip() or "admin-playground"
    owner_uid = str(team_ctx.get("telegram_user_id") or "").strip()
    guard_user_id = owner_uid or (actor or "admin-ui")

    vault_info = await resolved_vault_for_admin_chat(session_id, team_ctx, turn.wid, request=request)
    vault_path = vault_info.get("effective_path") or ""
    msg, rag_context_count = await asyncio.to_thread(
        project_context_message,
        msg=msg,
        project_context=turn.project_context,
        worker_id=turn.wid,
        tenant_id=turn.eff_tenant,
        project_id=turn.project_id,
        knowledge_scope=turn.knowledge_scope,
    )

    chat = ChatRequest(
        message=msg,
        chat_id=session_id,
        user_id=guard_user_id,
        username=actor or guard_user_id,
        chat_type="private",
        tenant_id=turn.eff_tenant,
        project_id=turn.project_id,
        knowledge_scope=turn.knowledge_scope,
        stream=False,
        vault_db_path=vault_path or None,
    )
    return PlaygroundPreparedChat(
        wid=turn.wid,
        project_id=turn.project_id,
        knowledge_scope=turn.knowledge_scope,
        eff_tenant=turn.eff_tenant,
        msg=msg,
        original_user_message=None,
        session_id=session_id,
        guard_user_id=guard_user_id,
        vault_path=vault_path,
        rag_context_count=rag_context_count,
        chat=chat,
    )


def playground_wants_stream(body: PlaygroundChatBody, request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return bool(body.stream) or "text/event-stream" in accept


_PUSH_MD = re.compile(r"[*#`_>|~]+")
_PUSH_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_PUSH_VERDICT = re.compile(r"veredicto\s*:\s*(.+)", re.IGNORECASE)
_PUSH_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(\S.*)")
_PUSH_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def _push_clean(text: str) -> str:
    return re.sub(r"\s+", " ", _PUSH_MD.sub("", _PUSH_LINK.sub(r"\1", text))).strip()


def _push_cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _playground_push_parts(reply: str, wid: str) -> tuple[str, str]:
    """(title, body) of the turn-done push: the answer's headline as title (its "Veredicto:" line
    when it has one, like the proactive pushes) and up to 3 bullets as body. Tables, code and
    rules are skipped; an answer without bullets gets its next sentences as bullets."""
    lines, in_code = [], False
    for raw in (reply or "").splitlines():
        s = raw.strip()
        if s.startswith("```"):
            in_code = not in_code
        elif s and not in_code and not s.startswith("|") and not re.fullmatch(r"[-=_*\s]+", s):
            lines.append(raw)
    if not lines:
        return f"DuckClaw · {wid}", "Turno completado."
    head_i = next((i for i, ln in enumerate(lines) if _PUSH_VERDICT.search(_push_clean(ln))), 0)
    head = _push_clean(_PUSH_BULLET.sub(r"\1", lines[head_i]))
    verdict = _PUSH_VERDICT.search(head)
    title_src = verdict.group(1) if verdict else head
    first, *tail = _PUSH_SENTENCE.split(title_src, 1)
    rest = lines[:head_i] + lines[head_i + 1:]
    bullets = [_push_clean(m.group(1)) for ln in rest if (m := _PUSH_BULLET.match(ln))]
    if len(bullets) < 2:
        prose = " ".join(tail + [_push_clean(ln) for ln in rest if not _PUSH_BULLET.match(ln)])
        bullets += [x for x in _PUSH_SENTENCE.split(prose) if x.strip()]
    title = _push_cut(first.strip(), 80) or f"DuckClaw · {wid}"
    bullets = [b for b in (_push_cut(x, 70) for x in bullets if x) if b and b != title][:3]
    return title, "\n".join(f"• {b}" for b in bullets) or "Turno completado."


async def _suggestion_selected_prefix(redis_client: Any, chat_id: str, incoming_message: str) -> str:
    """"Elegiste la opción N" si ``incoming_message`` matchea una sugerencia cacheada.

    Cubre tanto un tap del chip en la UI como un POST a /chat/suggestions/select —
    ninguno de los dos le avisa explícitamente a este helper "vino de una sugerencia",
    así que lo inferimos comparando contra el último set de 3 cacheado en Redis.
    """
    needle = (incoming_message or "").strip().casefold()
    if not needle or redis_client is None:
        return ""
    try:
        from routers.admin_domains.chat_suggestions import _read_cached_suggestions

        cached = await _read_cached_suggestions(redis_client, chat_id)
        suggestions = (cached or {}).get("suggestions") or []
        for i, text in enumerate(suggestions):
            if str(text or "").strip().casefold() == needle:
                return f"Elegiste la opción {i + 1}.\n"   # the person sent it; "automáticamente" read as a timeout default (30-nov)
    except Exception:
        _log.debug("suggestion-selection check skipped", exc_info=True)
    return ""


async def _notify_playground_turn_done(
    session_id: str,
    wid: str,
    reply: str = "",
    *,
    redis_client: Any = None,
    incoming_message: str = "",
) -> None:
    """Push best-effort al terminar un turno de playground (éxito, error o desconexión).

    Espejo de ``_send_web_push_notification`` en services/heartbeat/main.py, pero
    disparado por turnos interactivos en vez de ticks proactivos — permite salir
    de la PWA y enterarse cuando el turno termina.
    """
    try:
        from duckclaw.gateway_db import get_gateway_db_path
        from duckclaw.web_push import list_web_push_subscriptions, send_web_push_notifications

        db_path = str(get_gateway_db_path())
        push_tag = f"duckclaw-playground-{session_id}"
        subscriptions = await asyncio.to_thread(list_web_push_subscriptions, db_path, push_tag)
        if not subscriptions:
            return
        prefix = await _suggestion_selected_prefix(redis_client, session_id, incoming_message)
        title, body = _playground_push_parts(reply, wid)
        result = await asyncio.to_thread(
            send_web_push_notifications,
            subscriptions,
            title=title,
            body=prefix + body,
            url="/playground",
            tag=push_tag,
        )
        if result.error or result.failed:
            _log.warning(
                "playground push send incomplete session_id=%s sent=%s failed=%s error=%s",
                session_id,
                result.sent,
                result.failed,
                result.error,
            )
    except Exception:
        _log.warning("playground push notification failed", exc_info=True)


async def _sse_body_with_push_notification(
    body: Any,
    *,
    session_id: str,
    wid: str,
    redis_client: Any = None,
    incoming_message: str = "",
) -> Any:
    reply = ""
    try:
        async for chunk in body:
            if '"type": "done"' in chunk:   # the final SSE event carries the whole reply (see sse_done)
                try:
                    reply = str(json.loads(chunk.removeprefix("data: ").strip()).get("response") or "")
                except ValueError:
                    pass
            yield chunk
    finally:
        spawn_background(
            _notify_playground_turn_done(
                session_id,
                wid,
                reply,
                redis_client=redis_client,
                incoming_message=incoming_message,
            )
        )


def playground_streaming_response(
    prepared: PlaygroundPreparedChat,
    *,
    request: Request,
    voice_response: bool,
) -> StreamingResponse:
    from core.sse_stream import SSE_HEADERS

    redis_client = getattr(request.app.state, "redis", None)
    delivery_context = GatewayDeliveryContext.trusted_admin_console()
    return StreamingResponse(
        _sse_body_with_push_notification(
            invoke_chat_sse_body(
                prepared.chat,
                prepared.wid,
                prepared.session_id,
                prepared.eff_tenant,
                redis_client=redis_client,
                delivery_context=delivery_context,
                http_request=request,
                voice_response=voice_response,
                invoke_chat=invoke_chat,
            ),
            session_id=prepared.session_id,
            wid=prepared.wid,
            redis_client=redis_client,
            incoming_message=prepared.original_user_message or "",
        ),
        media_type="text/event-stream",
        headers=dict(SSE_HEADERS),
    )


async def invoke_playground_chat_sync(
    prepared: PlaygroundPreparedChat,
    *,
    request: Request,
    notify: bool = True,   # False for background turns nobody is waiting on (a world's planner): no push
) -> Any:
    redis_client = getattr(request.app.state, "redis", None)
    delivery_context = GatewayDeliveryContext.trusted_admin_console()
    try:
        result = await invoke_chat(
            prepared.chat,
            prepared.wid,
            session_id=prepared.session_id,
            tenant_id=prepared.eff_tenant,
            redis_client=redis_client,
            delivery_context=delivery_context,
        )
    except Exception as exc:
        raise problem(500, "Error en playground chat", str(exc)) from exc
    if notify:
        spawn_background(
            _notify_playground_turn_done(
                prepared.session_id,
                prepared.wid,
                extract_playground_reply(result),
                redis_client=redis_client,
                incoming_message=prepared.original_user_message or "",
            )
        )
    return result


def format_playground_chat_payload(
    prepared: PlaygroundPreparedChat,
    result: Any,
) -> dict[str, Any]:
    if isinstance(result, dict):
        visual = admin_visual_fields_from_invoke_result(
            prepared.session_id,
            result,
            prepared.eff_tenant,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "worker_id": prepared.wid,
            "project_id": prepared.project_id or None,
            "response": str(result.get("response") or result.get("reply") or ""),
            "assigned_worker_id": result.get("assigned_worker_id"),
            "usage_tokens": result.get("usage_tokens"),
            "rag_context_count": prepared.rag_context_count,
        }
        ctx_est = result.get("context_estimated_tokens")
        if isinstance(ctx_est, (int, float)) and ctx_est >= 0:
            payload["context_estimated_tokens"] = int(ctx_est)
        breakdown = result.get("context_token_breakdown")
        if isinstance(breakdown, dict) and breakdown:
            payload["context_token_breakdown"] = breakdown
        if visual:
            payload.update(visual)
        return payload
    return {"ok": True, "worker_id": prepared.wid, "response": str(result or "")}


def extract_playground_reply(result: Any) -> str:
    if isinstance(result, dict):
        return str(result.get("response") or result.get("reply") or "").strip()
    return str(result or "").strip()


def admin_visual_from_result(session_id: str, result: Any, tenant_id: str) -> dict[str, Any]:
    return admin_visual_fields_from_invoke_result(session_id, result, tenant_id)
