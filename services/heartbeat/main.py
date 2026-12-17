from __future__ import annotations

"""
DuckClaw Heartbeat Daemon

Bucle asÃ­ncrono que evalÃºa homeostasis periÃ³dicamente y, cuando detecta anomalÃ­as,
inyecta un pensamiento interno ([SYSTEM_EVENT]) en el API Gateway.

Incluye un ticker de revisiÃ³n /crons --delta (intervalo corto, independiente del
ciclo largo de homeostasis).
"""

import asyncio
import calendar
import json
import logging
import os
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import quote

import httpx
import redis.asyncio as redis

from duckclaw import DuckClaw
from duckclaw.duckdb_read_compat import duckclaw_open_for_read_scan
from duckclaw.db_write_queue import enqueue_typed_command, poll_task_status_sync
from duckclaw.write_commands import PatchCronWallCommand, UpsertAgentConfigEntriesCommand
from duckclaw.homeostasis import BeliefRegistry, HomeostasisManager
from duckclaw.gateway_db import get_gateway_db_path, iter_goals_ticker_duckdb_paths
from duckclaw.runtime.scheduling.cron_wall_schedule import (
    default_cron_wall_tz,
    is_goals_review_item,
    load_wall_items,
    wall_once_expired,
    wall_schedule_should_fire,
)
from duckclaw.commands.goals import get_manager_goals
from duckclaw.graphs.on_the_fly_commands import (
    _GOALS_CRON_WALL_KEY,
    _GOALS_DELTA_META_KEY,
    _GOALS_PROACTIVE_NOTIFY_KEY,
    _MEDITATE_DELTA_SECONDS_KEY,
    _MEDITATE_LAST_FIRE_KEY,
    _MEDITATE_TENANT_KEY,
    _MEDITATE_WORKER_KEY,
    _GOALS_PROACTIVE_LAST_FIRE_KEY,
    _GOALS_PROACTIVE_TENANT_KEY,
    build_goals_proactive_system_event_message,
    chat_id_from_goals_cron_wall_key,
    chat_id_from_goals_delta_config_key,
    chat_id_from_loop_delta_config_key,
    get_chat_state,
)
from harness_core.targets import get_manifest_goals_for_chat
from duckclaw.workers.factory import list_workers
from duckclaw.workers.manifest import load_manifest


logger = logging.getLogger("heartbeat")
logging.basicConfig(level=logging.INFO)


from duckclaw.env_config import resolve_agent_chat_url, resolve_redis_url

REDIS_URL = resolve_redis_url()
GATEWAY_URL = resolve_agent_chat_url()
HEARTBEAT_INTERVAL_SECONDS = int(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "3600"))
GOALS_TICKER_POLL_SECONDS = int(os.getenv("GOALS_TICKER_POLL_SECONDS", "45"))
MEDITATE_DEFAULT_DELTA_SECONDS = int(os.getenv("MEDITATE_DELTA_SECONDS", "14400"))
GITHUB_MCP_HEALTH_SECONDS = float(os.getenv("DUCKCLAW_GITHUB_MCP_HEALTH_SECONDS", "300"))
_GITHUB_PAT_401_AUDIT_COOLDOWN_KEY = "duckclaw:heartbeat:github_pat_401_audit_v1"
# POST a /api/v1/agent/chat para jobs proactivos que pueden ejecutar varias tools.
# Proactive turns run in the background (see _spawn_proactive), so this only guards against a
# hung Gateway; agent turns themselves may legitimately run for hours.
# ponytail: one fixed cap for every chat; per-worker caps if some agent needs more than 6 h.
_GOALS_PROACTIVE_HTTP_TIMEOUT = float(os.environ.get("DUCKCLAW_GOALS_PROACTIVE_HTTP_TIMEOUT", "21600"))
TAILSCALE_AUTH_KEY = os.getenv("DUCKCLAW_TAILSCALE_AUTH_KEY", "").strip()

# Una advertencia corta por ruta cuando el .duckdb no abre (p. ej. WAL inconsistente); evita spam cada poll.
_GOALS_WAL_WARNED_PATHS: set[str] = set()
_GOALS_LOCK_WARNED_PATHS: set[str] = set()


def _short_duckdb_exception_message(exc: BaseException) -> str:
    """Una lÃ­nea Ãºtil; DuckDB adjunta pÃ¡rrafos de ayuda y stack al mensaje."""
    s = str(exc)
    for sep in (
        "Stack Trace:",
        "This error signals an assertion failure",
        "For more information, see",
    ):
        if sep in s:
            s = s.split(sep, 1)[0].strip()
    s = " ".join(s.split())
    if len(s) > 320:
        s = s[:317] + "..."
    return s


def _goals_proactive_db_wal_or_corruption(exc: BaseException) -> bool:
    """WAL daÃ±ado o estado interno DuckDB al abrir (no es 'tabla ausente' ni lock)."""
    m = str(exc).lower()
    if "failure while replaying" in m:
        return True
    if "replaying wal" in m:
        return True
    if "wal file" in m and "internal" in m:
        return True
    if "getdefaultdatabase" in m and "no default database" in m:
        return True
    return False


def _agent_config_chat_key(chat_id: Any, suffix: str) -> str:
    try:
        cid = int(str(chat_id).strip())
        return f"chat_{cid}_{suffix}"
    except (TypeError, ValueError):
        return f"chat_{str(chat_id)[:64]}_{suffix}"


def _enqueue_chat_state_write_sync(
    *,
    db_path: str,
    chat_id: Any,
    tenant_id: str,
    key: str,
    value: str | None = None,
    patch: dict | None = None,
) -> None:
    """Upsert one chat_state ``key`` = ``value``, or apply ``patch`` (remove / last_fire) to the clock-cron list ``key``."""
    try:
        target_db_path = str(Path(db_path).expanduser().resolve())
    except OSError:
        target_db_path = db_path

    ck = _agent_config_chat_key(chat_id, key)[:128]
    chat_actor = f"chat:{str(chat_id or 'default').strip() or 'default'}"
    tid = str(tenant_id or "default").strip() or "default"
    command = (
        PatchCronWallCommand(tenant_id=tid, actor_email=chat_actor, key=ck, **patch)
        if patch is not None
        else UpsertAgentConfigEntriesCommand(tenant_id=tid, actor_email=chat_actor, entries={ck: str(value)[:16384]})
    )
    task_id = enqueue_typed_command(
        command,
        db_path=target_db_path,
        user_id=str(chat_id or "default").strip() or "default",
    )
    status = poll_task_status_sync(task_id, timeout_sec=30.0)
    if status is None:
        # The command sits in the reliable queue and will still be applied; a slow confirmation
        # (the writer runs ~2 s tasks back to back on large vaults) used to abort the rest of a
        # finished tick, including its watch push.
        logger.warning("chat_state: db-writer sin confirmar en 30 s key=%s task=%s (sigue en cola)", key, task_id)
        return
    if status.status != "success":
        raise RuntimeError((status.detail or "db-writer failed")[:500])


async def _enqueue_chat_state_write(
    *,
    db_path: str,
    chat_id: Any,
    tenant_id: str,
    key: str,
    value: str | None = None,
    patch: dict | None = None,
) -> None:
    await asyncio.to_thread(
        _enqueue_chat_state_write_sync,
        db_path=db_path,
        chat_id=chat_id,
        tenant_id=tenant_id,
        key=key,
        value=value,
        patch=patch,
    )


def _goals_ticker_scan_db_paths() -> List[str]:
    """Delega en ``iter_goals_ticker_duckdb_paths`` (paquete shared) para una sola fuente de verdad."""
    return iter_goals_ticker_duckdb_paths()


def _goals_proactive_db_open_error_is_expected(exc: BaseException) -> bool:
    """Evita WARNING ruidoso al escanear todo *.duckdb (legacy, sin esquema, o bloqueado)."""
    msg = str(exc).lower()
    if "agent_config" in msg and ("does not exist" in msg or "catalog error" in msg):
        return True
    if "could not set lock" in msg or "conflicting lock" in msg:
        return True
    return False


def _log_goals_lock_skip(db_path: str, exc: BaseException) -> None:
    """Rate-limit lock-conflict skips so vault contention is visible once per path."""
    path_key = str(db_path or "").strip()
    if not path_key:
        return
    if path_key in _GOALS_LOCK_WARNED_PATHS:
        logger.debug("meditate_proactive: lock skip %s: %s", path_key, exc)
        return
    _GOALS_LOCK_WARNED_PATHS.add(path_key)
    logger.info(
        "meditate_proactive: vault lock conflict (skipping scan until free): %s | %s",
        path_key,
        exc,
    )


def _agent_chat_url_for_worker(gateway_url: str, worker_id: str) -> str:
    base = gateway_url.rstrip("/").rsplit("/", 1)[0]
    return f"{base}/{quote(worker_id, safe='')}/chat?deliver_outbound=1"



_VERDICT_RE = re.compile(r"veredicto\s*:\s*(.+)", re.IGNORECASE)
_NO_NEWS_RE = re.compile(r"^\W*sin novedad", re.IGNORECASE)
# A question asking the user to approve something: never silenced by a "sin novedades" verdict.
_APPROVAL_ASK_RE = re.compile(r"¿[^?\n]*\baprueb[^?\n]*\?", re.IGNORECASE)


def _loop_reply_text(raw_body: Any) -> str:
    raw = str(raw_body or "")
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return str(data.get("response") or data.get("reply") or "")
    except ValueError:
        m = re.search(r'"(?:response|reply)"\s*:\s*"((?:[^"\\]|\\.)*)', raw)  # truncated JSON
        if m:
            frag = m.group(1).rstrip("\\")  # cut may land mid-escape
            try:
                return json.loads(f'"{frag}"')
            except ValueError:
                return frag
    return ""


_TABLE_SEP_RE = re.compile(r"^\|?[\s:|-]*-{3,}[\s:|-]*$")
# Agents often prefix the detail line with a label; on a watch those characters are wasted.
_BODY_LABEL_RE = re.compile(r"^(detalle|detail|resumen|summary)\s*:\s*", re.IGNORECASE)


def _broken(s: str) -> bool:
    """A chunk lost upstream leaves unbalanced parentheses or an odd number of double quotes."""
    return s.count("(") != s.count(")") or s.count('"') % 2 == 1


def _push_body(after: str, clean: Any, prose: bool = True) -> str:
    """Notification body: the first prose line after the verdict. A markdown table there used to
    become "hora fuente hecho con cifra ... -------" on the watch; when the reply goes straight
    into a table, its first data row is used instead (header and separator skipped)."""
    rows: list[str] = []
    for line in after.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("|") or _TABLE_SEP_RE.match(s):
            rows.append(s)
            continue
        if rows:
            break
        if prose:
            return _BODY_LABEL_RE.sub("", clean(s), count=1)
    data = [r for r in rows if not _TABLE_SEP_RE.match(r)]
    if len(data) < 2:
        return ""
    return clean(" · ".join(c.strip() for c in data[1].strip("|").split("|") if c.strip()))


def _force_rx() -> "re.Pattern[str] | None":
    pattern = (os.getenv("DUCKCLAW_PUSH_FORCE_PATTERN") or "").strip()
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        logger.warning("DUCKCLAW_PUSH_FORCE_PATTERN inválido: %s", pattern)
        return None


def _forced_push_line(text: str, clean: Any) -> str:
    """The first line of a "sin novedades" reply that matches DUCKCLAW_PUSH_FORCE_PATTERN (a regex,
    unset = off): events the deployment always wants on the watch, whatever the model concluded.
    Repeats are still dropped by _remember_verdict."""
    rx = _force_rx()
    if rx is None:
        return ""
    text = text.replace("\\n", "\n")
    words = lambda s: set(re.findall(r"[^\W\d_]{4,}", s.lower()))
    # Sentences where the model says something already went out ("la parada de Jazan ya se avisaron el 26-nov"):
    # a forced row on the same story is the model's own repeat, not a missed event (27-nov, Jazan forced again).
    sent = [words(s) for s in re.split(r"(?<=[.;\n])", text) if re.search(r"\bya (se )?avis", s, re.I)]
    for line in text.splitlines():
        if rx.search(line):
            cells = [c.strip() for c in line.strip().strip("|").split("|") if c.strip()]
            # A table row with no time of day is an undated headline (26-nov: a morning "crude falls Thursday"
            # forced at 14:51 while the same reply quoted crude +1.6 %): not forced.
            if len(cells) > 1 and not re.search(r"\b\d{1,2}:\d{2}\b", line):
                continue
            if re.search(r"\bya (se )?avis", line, re.I):   # the model itself says it went out already (27-nov)
                continue
            # Table row: date | source | fact | ... → the fact is the longest cell.
            # A URL does not count toward the length: the source cell with a long link won over the fact (CNA, 27-nov).
            fact = max(cells, key=lambda c: len(re.sub(r"https?://\S+", "", c))) if len(cells) > 1 else line
            if any(len(words(fact) & s) >= 2 for s in sent):
                continue
            return clean(fact).lstrip("-*• ").strip()
    return ""


_FORCED_TITLE = "Alerta forzada (el barrido dijo sin novedades)"


def _cut_title(verdict: str, n: int = 80) -> str:
    """Shorten the head, keep "→ target": a plain [:80] cut the target to "→ svc (r", so _repeats saw
    another target and the same story went out twice (29-nov)."""
    if len(verdict) <= n:
        return verdict
    head, arrow, target = verdict.partition("→")
    if not arrow or len(target) > n // 2:
        return verdict[:n]
    return head[: n - len(target) - 3].rstrip() + "… →" + target


def _loop_push_parts(raw_body: Any) -> tuple[str, str] | None:
    """(title, body) for the loop push, or None when the tick has nothing to report.

    The tick starts with "Veredicto: ..." (see build_loop_self_system_event_message): it becomes
    the title, which is what a watch shows. "sin novedades" skips the push; the reply stays in
    the chat. Replies without a verdict fall back to a generic title and the first ~140 chars.
    """
    text = _loop_reply_text(raw_body)
    clean = lambda s: re.sub(r"[*#`_>|]+", "", re.sub(r"\s+", " ", s)).strip()
    m = _VERDICT_RE.search(text)
    if m:
        verdict = clean(m.group(1).splitlines()[0])
        if _NO_NEWS_RE.search(verdict):
            # "sin novedades" over a reply that asks for approval (17-nov: HRP plan of 104k) hid the decision.
            ask = _APPROVAL_ASK_RE.search(text)
            forced = _forced_push_line(text, clean)
            if forced:
                # The model listed it and still said "sin novedades" (Ormuz mines, 24-nov).
                # Title = a short label, body = the fact (25-nov: the title repeated the body and kept the "- " bullet).
                return _FORCED_TITLE, forced if len(forced) <= 140 else forced[:139] + "…"
            if not ask:
                return None
            q = clean(ask.group(0))
            return "Decisión pendiente", q if len(q) <= 140 else q[:139] + "…"
        rest = _push_body(text[m.end():], clean) or verdict
        if _broken(rest):
            # Same loss in the detail line ("…comprometidos con el de) (La Jornada…"): the table row of facts is intact more often.
            rest = _push_body(text[m.end():], clean, prose=False)
            rest = rest if rest and not _broken(rest) else verdict
        if _broken(verdict):
            # A chunk lost upstream ("WTI cie) pese a…"): don't put the broken line on the watch.
            verdict = "DuckClaw · aviso"
        return _cut_title(verdict), rest if len(rest) <= 140 else rest[:139] + "…"
    body = clean(text) or "Ciclo proactivo ejecutado."
    # No verdict line but the opening says nothing happened ("Tick cerrado sin novedades"): a
    # generic "DuckClaw · ciclo /aware" push woke the watch for nothing on 20-Oct.
    if re.search(r"\bsin novedad", body[:200], re.IGNORECASE):
        return None
    return "DuckClaw · ciclo /aware", body if len(body) <= 140 else body[:139] + "…"


def _push_quiet_now(hour: int | None = None) -> bool:
    """DUCKCLAW_PUSH_QUIET_HOURS="22-6": local hours (DUCKCLAW_CRONS_WALL_TZ) when interval and /loop
    turns still run and stay in the chat but send no push. Clock crons and "Decisión pendiente" are
    not held. Unset or malformed = never quiet."""
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", os.getenv("DUCKCLAW_PUSH_QUIET_HOURS") or "")
    if not m:
        return False
    start, end = int(m.group(1)), int(m.group(2))
    if hour is None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            hour = datetime.now(ZoneInfo(default_cron_wall_tz())).hour
        except Exception:  # noqa: BLE001 - a bad zone name must not drop pushes
            return False
    return (hour >= start or hour < end) if start > end else start <= hour < end


def _held_by_quiet_hours(parts: tuple[str, str], tag: str) -> bool:
    if parts[0] == "Decisión pendiente" or not _push_quiet_now():
        return False
    rx = _force_rx()
    if rx is not None and rx.search(f"{parts[0]} {parts[1]}"):
        # DUCKCLAW_PUSH_FORCE_PATTERN events also wake the watch at night (Ras Tanura held 25-nov).
        return False
    logger.info("web_push: omitida tag=%s (horas de silencio %s): %s", tag, os.getenv("DUCKCLAW_PUSH_QUIET_HOURS"), parts[0])
    return True


# One proactive turn per chat at a time, run as a background task: a long turn neither blocks
# the poll loop (loop ticks, crons, homeostasis) nor stacks a second turn on the same vault lock.
# The dict also keeps a strong reference so the task is not garbage-collected mid-flight.
_PROACTIVE_IN_FLIGHT: Dict[str, "asyncio.Task[None]"] = {}
# Tests flip this to await turns inline.
PROACTIVE_TURNS_IN_BACKGROUND = True


def _proactive_busy(chat_id: Any) -> bool:
    task = _PROACTIVE_IN_FLIGHT.get(str(chat_id))
    return task is not None and not task.done()


_WALL_DUE_SOON_S = 600


def _wall_cron_due_soon(db: Any, chat_id: Any, now: float, horizon_s: int = _WALL_DUE_SOON_S) -> bool:
    """True when a clock cron of this chat fires within ``horizon_s``: an interval turn started now
    would still be running at that minute and the cron (FIFO behind it) would run late."""
    items = load_wall_items(get_chat_state(db, chat_id, _GOALS_CRON_WALL_KEY) or "")
    return any(
        # last_fire >= now: only slots still ahead count, not one inside its catch-up grace.
        wall_schedule_should_fire(now + off, it, max(now, float(it.get("last_fire") or 0.0)), 0)
        for it in items
        if str(it.get("kind") or "").strip().lower() != "interval" and not is_goals_review_item(it)
        for off in range(60, horizon_s + 1, 60)
    )


async def _spawn_proactive(chat_id: Any, coro: Any, *, after_running: bool = False) -> None:
    """Run ``coro`` (a proactive turn + its push) without blocking the poller.

    ``after_running`` queues it behind the chat's running turn instead of overlapping (used by
    wall crons, which only fire in their exact minute and would otherwise lose the slot).
    """
    key = str(chat_id)
    prev = _PROACTIVE_IN_FLIGHT.get(key) if after_running else None

    async def _run() -> None:
        if prev is not None and not prev.done():
            await asyncio.wait({prev})
        try:
            await coro
        except Exception as exc:  # noqa: BLE001
            logger.exception("proactive turn failed chat=%s: %s", key, exc)

    if not PROACTIVE_TURNS_IN_BACKGROUND:
        await _run()
        return
    task = asyncio.create_task(_run())
    _PROACTIVE_IN_FLIGHT[key] = task

    def _done(t: "asyncio.Task[None]") -> None:
        if _PROACTIVE_IN_FLIGHT.get(key) is t:
            _PROACTIVE_IN_FLIGHT.pop(key, None)

    task.add_done_callback(_done)


# Verdicts already pushed to the watch (48 h): fed back to each cron prompt so the agent does not
# re-announce the same event. A "don't repeat" rule in the skill relied on the model reading the
# chat history and failed (the same news alert went out 3 times in one day).
_VERDICTS_KEY = "duckclaw:watch_verdicts:{}"
_VERDICTS_TTL_S = 48 * 3600
_VERDICTS_KEEP = 20


_REPEAT_WINDOW_S = 6 * 3600
_REPEAT_JACCARD = 0.25


def _verdict_key(verdict: str) -> tuple[str, frozenset[str]]:
    """(what it points at after "→", its words without figures) of a watch verdict."""
    head, _, target = verdict.partition("→")
    words = re.findall(r"[^\W\d_]{3,}", head.lower())
    return re.sub(r"\s+", "", target.lower()), frozenset(words)


def _repeats(verdict: str, recent: list[str], now: float, *, any_target: bool = False) -> bool:
    """True when a verdict pushed within 6 h points at the same thing and shares a quarter of its
    words: the same story with a moved figure ("sube a 76%" then "sube a 78,5%", 06-Nov) is not
    news. The prompt already asks for this; this is the backstop when the model ignores it.
    any_target: a forced fact has no "→ target", so any recent verdict with the words counts.
    ponytail: word overlap, not semantics; a reworded repeat with other words still goes out."""
    target, words = _verdict_key(verdict)
    if not words or not (target or any_target):
        return False
    for line in recent:
        stamp, _, old = line.partition(" · ")
        try:
            age = now - calendar.timegm(time.strptime(f"{time.gmtime(now).tm_year} {stamp}", "%Y %d-%b %H:%M UTC"))
        except ValueError:
            continue
        old_target, old_words = _verdict_key(old)
        if 0 <= age <= _REPEAT_WINDOW_S and (any_target or old_target == target) and len(words & old_words) / len(words | old_words) >= _REPEAT_JACCARD:
            return True
    return False


async def _remember_verdict(chat_id: Any, verdict: str, body: str = "") -> bool:
    """Store a pushed verdict; False (nothing stored, don't push) when it repeats a recent one.
    A forced push is remembered and compared by its fact (body): its title is always the same label,
    so Jazan and the Ormuz mines went out again as "Alerta forzada" hours after their own alert (27-nov)."""
    forced = verdict == _FORCED_TITLE and bool(body)
    if forced:
        verdict = body
    if not REDIS_URL:
        return True
    try:
        r = redis.from_url(REDIS_URL)
        try:
            key = _VERDICTS_KEY.format(chat_id)
            recent = [x.decode() if isinstance(x, bytes) else str(x) for x in await r.lrange(key, 0, _VERDICTS_KEEP - 1) or []]
            if _repeats(verdict, recent, time.time(), any_target=forced):
                logger.info("web_push: omitida chat=%s (repite un aviso reciente): %s", chat_id, verdict)
                return False
            await r.lpush(key, f"{time.strftime('%d-%b %H:%M UTC', time.gmtime())} · {verdict}")
            await r.ltrim(key, 0, _VERDICTS_KEEP - 1)
            await r.expire(key, _VERDICTS_TTL_S)
        finally:
            await r.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("watch_verdicts: no se pudo guardar chat=%s: %s", chat_id, exc)
    return True


async def _already_notified_note(chat_id: Any) -> str:
    if not REDIS_URL:
        return ""
    try:
        r = redis.from_url(REDIS_URL)
        try:
            raw = await r.lrange(_VERDICTS_KEY.format(chat_id), 0, _VERDICTS_KEEP - 1)
        finally:
            await r.aclose()
    except Exception as exc:  # noqa: BLE001
        logger.warning("watch_verdicts: no se pudo leer chat=%s: %s", chat_id, exc)
        return ""
    lines = [x.decode() if isinstance(x, bytes) else str(x) for x in raw or []]
    if not lines:
        return ""
    return (
        "\n\n[YA AVISADO AL RELOJ, últimas 48 h] No repitas estos hechos, tampoco el mismo evento "
        "contado con más detalle o con otras palabras, ni una desviación que sigue igual y solo cambia "
        "su cifra (p. ej. la misma métrica unas horas más vieja). Solo vuelve a avisar si hay un cambio material: "
        "una decisión nueva, una cifra que cambia la conclusión, la confirmación oficial de lo que era "
        "rumor o un desmentido. Si no, `Veredicto: sin novedades`.\n- "
        + "\n- ".join(lines)
    )


async def _send_web_push_notification(*, title: str, body: str, url: str = "/", tag: str = "duckclaw") -> None:
    # Every outcome is logged: success and the silent skips used to leave no trace, so a
    # missing notification could not be told apart from one that was never sent.
    try:
        from duckclaw.gateway_db import get_gateway_db_path
        from duckclaw.web_push import list_web_push_subscriptions, send_web_push_notifications

        db_path = str(get_gateway_db_path())
        subscriptions = await asyncio.to_thread(list_web_push_subscriptions, db_path, tag)
        if not subscriptions:
            logger.warning("web_push: omitida tag=%s (sin suscripciones o silenciada en todos los dispositivos)", tag)
            return
        result = await asyncio.to_thread(
            send_web_push_notifications,
            subscriptions,
            title=title,
            body=body,
            url=url,
            tag=tag,
        )
        if result.error or result.failed:
            logger.warning(
                "web_push: tag=%s sent=%s failed=%s skipped=%s error=%s",
                tag, result.sent, result.failed, result.skipped, result.error,
            )
        else:
            logger.info("web_push: enviada tag=%s sent=%s", tag, result.sent)
    except Exception as exc:  # noqa: BLE001
        logger.warning("web_push: omitida tag=%s (%s: %s)", tag, type(exc).__name__, exc)
async def check_cooldown(r: redis.Redis, tenant_id: str, alert_type: str) -> bool:
    """Verifica si ya enviamos esta alerta recientemente (Anti-Spam)."""
    key = f"cooldown:{tenant_id}:{alert_type}"
    if await r.exists(key):
        return False
    # Bloquear futuras alertas de este tipo por 24 horas (86400 segundos)
    await r.setex(key, 86400, "locked")
    return True


async def check_alignment_nudge_cooldown(
    r: redis.Redis | None,
    tenant_id: str,
    chat_id: str,
    delta_s: int,
) -> bool:
    """True si se puede enviar nudge de alineaciÃ³n; si ok, fija cooldown."""
    if r is None:
        return True
    key = f"cooldown:{tenant_id}:{chat_id}:alignment_nudge"
    if await r.exists(key):
        return False
    ttl = max(60, min(int(delta_s), 14400))
    await r.setex(key, ttl, "locked")
    return True


async def _evaluate_homeostasis() -> List[Dict[str, Any]]:
    """
    Recorre workers con homeostasis_config y evalÃºa sus beliefs.

    Devuelve una lista de dicts con:
    - tenant_id: normalmente el schema/worker_id configurado en DB
    - belief_key
    - observed_value (target como proxy cuando no hay observaciÃ³n externa)
    - admin_chat_id: chat al que notificar (por ahora, configurado vÃ­a env)
    """
    db_path = get_gateway_db_path()
    db = DuckClaw(db_path)
    anomalies: List[Dict[str, Any]] = []
    default_admin_chat_id = os.getenv("DUCKCLAW_ADMIN_CHAT_ID", "").strip()
    try:
        for wid in list_workers():
            try:
                spec = load_manifest(wid)
                config = getattr(spec, "homeostasis_config", None) or {}
                registry = BeliefRegistry.from_config(config)
                if not registry.beliefs:
                    continue
                schema = spec.schema_name
                manager = HomeostasisManager(db=db, schema=schema, registry=registry)

                for belief in registry.beliefs:
                    observed_value = belief.target
                    plan = manager.check(
                        belief.key,
                        observed_value,
                        auto_update=True,
                        invoke_restoration=False,
                    )
                    if plan.get("action") == "restore":
                        anomalies.append(
                            {
                                "tenant_id": schema,
                                "belief_key": plan.get("belief_key", belief.key),
                                "observed_value": plan.get("observed", observed_value),
                                "admin_chat_id": default_admin_chat_id,
                            }
                        )
            except Exception as e:  # noqa: BLE001
                logger.exception("Error evaluando homeostasis para worker %s: %s", wid, e)
        return anomalies
    finally:
        try:
            db.close()
        except Exception:
            pass


def _attach_scanned_vault(payload: Dict[str, Any], db_path: str) -> None:
    """Run the turn on the vault the chat state was read from (like /aware ticks).

    Without it the gateway resolves a per-chat-id vault (private/<chat>/default) and the
    worker sees an empty DB. The hub is never passed: it is not a worker vault.
    """
    try:
        is_hub = Path(db_path).resolve() == Path(get_gateway_db_path() or "").resolve()
    except OSError:
        is_hub = False
    if db_path and not is_hub:
        payload["vault_db_path"] = db_path


def _scheduled_prompt_message(prompt: str, tenant_id: str) -> str:
    """Scheduled ``/skill`` prompts arrive via the agent endpoint, which doesn't expand
    directive skills (only the admin chat does), so expand them here from the hub.

    Every scheduled prompt also gets the watch verdict rule: without a "Veredicto:" line the
    push could only say "Cron completado: /skill", which tells the user nothing.
    """
    from duckclaw.commands.loop import WATCH_VERDICT_RULE

    message = prompt
    hub = (get_gateway_db_path() or "").strip() if prompt.startswith("/") else ""
    if hub:
        try:
            from duckclaw.directive_skills import expand_directive_skill

            with duckclaw_open_for_read_scan(hub) as db:
                message, _rest = expand_directive_skill(db, prompt, tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("goals_proactive_wall: no se pudo expandir %r: %s", prompt[:60], exc)
    return f"{message}\n\n[AVISO AL RELOJ] {WATCH_VERDICT_RULE}"


async def _run_goals_proactive_tick() -> None:
    """Escanea agent_config y dispara SYSTEM_EVENT de revisiÃ³n /crons cuando toca."""
    now = time.time()
    scan_paths = _goals_ticker_scan_db_paths()
    headers: Dict[str, str] = {}
    if TAILSCALE_AUTH_KEY:
        headers["X-Tailscale-Auth-Key"] = TAILSCALE_AUTH_KEY
    r_client: redis.Redis | None = None
    if REDIS_URL:
        try:
            r_client = redis.from_url(REDIS_URL)
        except Exception:
            r_client = None

    for db_path in scan_paths:
        await _run_goals_proactive_tick_one_db(
            db_path,
            now=now,
            headers=headers,
            scan_paths_n=len(scan_paths),
            redis_client=r_client,
        )


async def _run_goals_proactive_tick_one_db(
    db_path: str,
    *,
    now: float,
    headers: Dict[str, str],
    scan_paths_n: int,
    redis_client: redis.Redis | None = None,
) -> None:
    try:
        with duckclaw_open_for_read_scan(db_path) as db_ro:
            raw = db_ro.query(
                "SELECT key, value FROM agent_config WHERE key LIKE 'chat_%_goals_delta_seconds'"
            )
            rows = json.loads(raw) if isinstance(raw, str) else (raw or [])
            raw_w = db_ro.query("SELECT key, value FROM agent_config WHERE key LIKE 'chat_%_goals_cron_wall'")
            wrows = json.loads(raw_w) if isinstance(raw_w, str) else (raw_w or [])
    except Exception as exc:  # noqa: BLE001
        path_key = str(Path(db_path).expanduser().resolve())
        if _goals_proactive_db_open_error_is_expected(exc):
            logger.debug(
                "goals_proactive: omitiendo lectura agent_config (%s): %s",
                db_path,
                exc,
            )
        elif _goals_proactive_db_wal_or_corruption(exc):
            if path_key not in _GOALS_WAL_WARNED_PATHS:
                _GOALS_WAL_WARNED_PATHS.add(path_key)
                logger.warning(
                    "goals_proactive: bÃ³veda ilegible (WAL/corrupciÃ³n); se omite goals ticker para %s. "
                    "Detener servicios que usen el archivo, respaldar .duckdb y .wal, reparar o regenerar (p. ej. bootstrap). %s",
                    db_path,
                    _short_duckdb_exception_message(exc),
                )
            else:
                logger.debug(
                    "goals_proactive: omitiendo %s (DuckDB no disponible)",
                    db_path,
                )
        else:
            logger.warning("goals_proactive: no se pudo leer agent_config (%s): %s", db_path, exc)
        return

    if not rows and not (wrows or []):
        return

    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or "")
        chat_id = chat_id_from_goals_delta_config_key(key)
        if not chat_id:
            continue
        try:
            delta_s = int(str(row.get("value") or "0").strip() or "0")
        except ValueError:
            continue
        if delta_s <= 0:
            continue

        with duckclaw_open_for_read_scan(db_path) as db:
            tenant_id_pre = (get_chat_state(db, chat_id, _GOALS_PROACTIVE_TENANT_KEY) or "").strip()
            goals = get_manifest_goals_for_chat(db, chat_id, tenant_id=tenant_id_pre or None)
            if not goals:
                goals = get_manager_goals(db, chat_id)
            meta_raw_pre = (get_chat_state(db, chat_id, _GOALS_DELTA_META_KEY) or "").strip()
            meta_pre: Dict[str, Any] = {}
            if meta_raw_pre:
                try:
                    _mp = json.loads(meta_raw_pre)
                    if isinstance(_mp, dict):
                        meta_pre = _mp
                except Exception:
                    meta_pre = {}
            tenant_id = (get_chat_state(db, chat_id, _GOALS_PROACTIVE_TENANT_KEY) or "").strip()
            worker_id = (get_chat_state(db, chat_id, "worker_id") or "").strip()
            _wid_pre = (worker_id or "").strip()
            _gw_trigger = str(meta_pre.get("trigger") or "").strip().lower() == "goals_wall"
            # A --prompt interval runs its own prompt, so it needs no /goals.
            allow_empty_goals = bool(not goals and (_gw_trigger or str(meta_pre.get("prompt") or "").strip()))
            if not goals and not allow_empty_goals:
                logger.info(
                    "goals_proactive: chat=%s sin goals; limpiando delta",
                    chat_id,
                )
                try:
                    for _k, _v in (
                        ("goals_delta_seconds", "0"),
                        ("goals_proactive_last_fire", ""),
                        ("goals_proactive_anchor", ""),
                        ("goals_proactive_tenant_id", ""),
                        ("goals_delta_anchor", ""),
                        ("goals_delta_meta", ""),
                    ):
                        await _enqueue_chat_state_write(
                            db_path=db_path,
                            chat_id=chat_id,
                            tenant_id="default",
                            key=_k,
                            value=_v,
                        )
                except Exception as _exc:
                    logger.warning(
                        "goals_proactive: error al limpiar delta chat=%s: %s",
                        chat_id,
                        _exc,
                    )
                continue

            if not worker_id or worker_id.lower() == "manager":
                logger.debug(
                    "goals_proactive: omitiendo chat=%s (worker_id=%r tenant_id=%r)",
                    chat_id,
                    worker_id,
                    tenant_id,
                )
                continue

            if not tenant_id:
                logger.warning(
                    "goals_proactive: chat=%s sin goals_proactive_tenant_id; "
                    "repite /crons --delta tras actualizar",
                    chat_id,
                )
                continue

            meta_raw = (get_chat_state(db, chat_id, _GOALS_DELTA_META_KEY) or "").strip()
            meta: Dict[str, Any] = {}
            if meta_raw:
                try:
                    maybe_meta = json.loads(meta_raw)
                    if isinstance(maybe_meta, dict):
                        meta = maybe_meta
                except Exception:
                    meta = {}
            from duckclaw.homeostasis.goals_alignment import normalize_jitter_ratio

            jitter_ratio = normalize_jitter_ratio(meta.get("jitter_ratio"))
            effective_delta = float(delta_s) * (
                1.0 - jitter_ratio + 2.0 * jitter_ratio * random.random()
            )
            last_raw = (get_chat_state(db, chat_id, _GOALS_PROACTIVE_LAST_FIRE_KEY) or "").strip()
            try:
                last_fire = float(last_raw) if last_raw else 0.0
            except ValueError:
                last_fire = 0.0
            if last_fire > 0 and (now - last_fire) < effective_delta:
                continue
            if _wall_cron_due_soon(db, chat_id, now):
                logger.debug("goals_proactive: chat=%s con cron de reloj en <10 min; espera", chat_id)
                continue
            notify_channel = ""
            message = ""
            from duckclaw.homeostasis.goals_alignment import (
                assess_goals_alignment,
                build_alignment_nudge_system_event,
                normalize_notify_channel,
                normalize_proactive_mode,
            )

            delta_prompt = str(meta.get("prompt") or "").strip()
            if delta_prompt:
                message = _scheduled_prompt_message(delta_prompt, tenant_id)
            else:
                if "mode" in meta and str(meta.get("mode") or "").strip():
                    proactive_mode = normalize_proactive_mode(str(meta.get("mode")))
                else:
                    # Schedules legacy (pre GOALS_ALIGNMENT) y tests sin meta.mode: tick periÃ³dico.
                    proactive_mode = "always"
                report = assess_goals_alignment(db, chat_id, worker_id=_wid_pre)
                notify_channel = normalize_notify_channel(
                    get_chat_state(db, chat_id, _GOALS_PROACTIVE_NOTIFY_KEY)
                )
                if proactive_mode == "on_misalignment" and report.aligned:
                    logger.debug(
                        "goals_proactive: alineado; omitiendo tick chat=%s mode=%s",
                        chat_id,
                        proactive_mode,
                    )
                    continue
                if not report.aligned:
                    if not await check_alignment_nudge_cooldown(
                        redis_client, tenant_id or "default", str(chat_id), delta_s
                    ):
                        logger.debug(
                            "goals_proactive: cooldown alineaciÃ³n chat=%s",
                            chat_id,
                        )
                        continue
                    message = build_alignment_nudge_system_event(
                        report,
                        chat_id=str(chat_id),
                        epoch=now,
                    )
                else:
                    message = build_goals_proactive_system_event_message(goals)
            message += await _already_notified_note(chat_id)

            if not notify_channel:
                from duckclaw.homeostasis.goals_alignment import normalize_notify_channel

                notify_channel = normalize_notify_channel(
                    get_chat_state(db, chat_id, _GOALS_PROACTIVE_NOTIFY_KEY)
                )

        payload = {
            "message": message,
            "chat_id": str(chat_id),
            "user_id": str(chat_id),
            "username": "Usuario",
            "chat_type": "private",
            "tenant_id": tenant_id,
            "is_system_prompt": True,
            "skip_session_lock": True,
            "notify_channel": notify_channel,
        }
        if delta_prompt:
            payload["user_incoming"] = f"[Cron] {delta_prompt}"
        _attach_scanned_vault(payload, db_path)
        if _proactive_busy(chat_id):
            logger.debug("goals_proactive: chat=%s con turno en curso; espera", chat_id)
            continue
        # Claim the slot before posting: a failed tick waits for the next interval instead of
        # re-firing every poll.
        await _enqueue_chat_state_write(
            db_path=db_path,
            chat_id=chat_id,
            tenant_id=tenant_id or "default",
            key=_GOALS_PROACTIVE_LAST_FIRE_KEY,
            value=str(now),
        )
        await _spawn_proactive(
            chat_id,
            _deliver_goals_delta_turn(
                url=_agent_chat_url_for_worker(GATEWAY_URL, worker_id),
                payload=payload,
                headers=headers,
                chat_id=chat_id,
                tenant_id=tenant_id,
                worker_id=worker_id,
            ),
        )

    wall_poll = float(GOALS_TICKER_POLL_SECONDS)
    for wrow in wrows or []:
        if not isinstance(wrow, dict):
            continue
        chat_id_w = chat_id_from_goals_cron_wall_key(str(wrow.get("key") or ""))
        if not chat_id_w:
            continue
        items = load_wall_items(str(wrow.get("value") or ""))
        if not items:
            continue
        await _run_wall_items_for_chat(
            db_path, chat_id_w, items, now=now, wall_poll=wall_poll, headers=headers
        )


async def _deliver_goals_delta_turn(
    *, url: str, payload: Dict[str, Any], headers: Dict[str, str], chat_id: Any, tenant_id: str, worker_id: str
) -> None:
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                params={"tenant_id": tenant_id, "deliver_outbound": "1"},
                json=payload,
                headers=headers,
                timeout=_GOALS_PROACTIVE_HTTP_TIMEOUT,
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception("goals_proactive: error HTTP chat=%s worker=%s: %s", chat_id, worker_id, exc)
        return
    if not (200 <= resp.status_code < 300):
        logger.warning("goals_proactive: HTTP %s chat=%s body=%s", resp.status_code, chat_id, (resp.text or "")[:200])
        return
    logger.info("goals_proactive: tick OK chat=%s worker=%s", chat_id, worker_id)
    # Watch-friendly: "Veredicto:" line as title, nothing on "sin novedades".
    parts = _loop_push_parts(resp.text)
    if parts is None:
        logger.info("web_push: omitida tag=duckclaw-goals-%s (veredicto sin novedades)", chat_id)
        return
    if _held_by_quiet_hours(parts, f"duckclaw-goals-{chat_id}"):
        return
    has_verdict = parts[0] != "DuckClaw · ciclo /aware"
    if has_verdict and not await _remember_verdict(chat_id, *parts):
        return
    await _send_web_push_notification(
        title=parts[0] if has_verdict else "DuckClaw",
        body=parts[1] if has_verdict else "Revisión proactiva completada.",
        url="/playground",
        tag=f"duckclaw-goals-{chat_id}",
    )


async def _deliver_wall_cron_turn(
    *, payload: Dict[str, Any], headers: Dict[str, str], chat_id: Any, tenant_id: str,
    worker_id: str, cron_id: Any, prompt: str,
) -> None:
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                _agent_chat_url_for_worker(GATEWAY_URL, worker_id),
                params={"tenant_id": tenant_id, "deliver_outbound": "1"},
                json=payload,
                headers=headers,
                timeout=_GOALS_PROACTIVE_HTTP_TIMEOUT,
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception("goals_proactive_wall: error HTTP chat=%s cron=%s: %s", chat_id, cron_id, exc)
        return
    if not (200 <= resp.status_code < 300):
        logger.warning(
            "goals_proactive_wall: HTTP %s chat=%s cron=%s body=%s",
            resp.status_code, chat_id, cron_id, (resp.text or "")[:200],
        )
        return
    logger.info("goals_proactive_wall: tick OK chat=%s cron=%s worker=%s", chat_id, cron_id, worker_id)
    # Same watch-friendly push as the loop: the reply's "Veredicto:" line is the title and
    # "sin novedades" sends nothing; replies without a verdict keep the generic text.
    parts = _loop_push_parts(resp.text)
    tag = f"duckclaw-goals-wall-{chat_id}-{cron_id}"
    if parts is None:
        logger.info("web_push: omitida tag=%s (veredicto sin novedades)", tag)
        return
    has_verdict = parts[0] != "DuckClaw · ciclo /aware"
    if has_verdict and not await _remember_verdict(chat_id, *parts):
        return
    await _send_web_push_notification(
        title=parts[0] if has_verdict else "DuckClaw",
        body=parts[1] if has_verdict else (f"Cron completado: {prompt[:80]}" if prompt else "Recordatorio programado completado."),
        url="/playground",
        tag=tag,
    )


async def _run_wall_items_for_chat(
    db_path: str,
    chat_id: str,
    items: List[Dict[str, Any]],
    *,
    now: float,
    wall_poll: float,
    headers: Dict[str, str],
) -> None:
    """Fire every due clock schedule of one chat (several per chat since multi-cron).

    Each item keeps its own ``last_fire``; legacy single specs fall back to the shared
    goals_proactive_last_fire key. Changes go to the writer as a patch (ids to drop, last_fire per id), never as
    the whole list: ``items`` was read before the turn and rewriting it undid a /crons --rm made meanwhile (1-dic).
    """
    with duckclaw_open_for_read_scan(db_path) as db:
        try:
            ds = int(str(get_chat_state(db, chat_id, "goals_delta_seconds") or "0").strip() or "0")
        except ValueError:
            ds = 0
        # The chat's own tenant backs up the --delta one: clearing the interval review (or a lost
        # write) emptied goals_proactive_tenant_id and every clock cron of the chat went silent (10-dic).
        tenant_id = (
            get_chat_state(db, chat_id, _GOALS_PROACTIVE_TENANT_KEY) or get_chat_state(db, chat_id, "tenant_id") or ""
        ).strip()
        worker_id = (get_chat_state(db, chat_id, "worker_id") or "").strip()
        goals = get_manifest_goals_for_chat(db, chat_id, tenant_id=tenant_id or None)
        if not goals:
            goals = get_manager_goals(db, chat_id)
        meta_raw = (get_chat_state(db, chat_id, _GOALS_DELTA_META_KEY) or "").strip()
        legacy_last_raw = (get_chat_state(db, chat_id, _GOALS_PROACTIVE_LAST_FIRE_KEY) or "").strip()
    try:
        meta = json.loads(meta_raw) if meta_raw else {}
    except Exception:
        meta = {}
    goals_wall_trigger = isinstance(meta, dict) and str(meta.get("trigger") or "").strip().lower() == "goals_wall"
    try:
        legacy_last = float(legacy_last_raw) if legacy_last_raw else 0.0
    except ValueError:
        legacy_last = 0.0

    drop: List[str] = []
    fired: Dict[str, float] = {}
    for item in items:
        prompt = str(item.get("prompt") or "").strip()
        is_review = is_goals_review_item(item)
        if wall_once_expired(item, now):
            drop.append(str(item.get("id")))  # one-shot slot already passed: drop it
            continue
        if is_review and ds > 0:
            continue  # the interval review (--delta) owns /goals reviews
        if is_review and not goals and not goals_wall_trigger:
            logger.info("goals_proactive_wall: chat=%s sin goals; quitando revisión por reloj", chat_id)
            drop.append(str(item.get("id")))
            continue
        try:
            last_fire = float(item.get("last_fire") or 0.0) or legacy_last
        except (TypeError, ValueError):
            last_fire = legacy_last
        if not wall_schedule_should_fire(now, item, last_fire, wall_poll):
            continue
        if not worker_id or worker_id.lower() == "manager" or not tenant_id:
            # Only a due slot gets here, so this logs once per missed run, not every poll.
            logger.warning(
                "goals_proactive_wall: cron omitido chat=%s cron=%s (worker_id=%r tenant_id=%r)",
                chat_id, item.get("id"), worker_id, tenant_id,
            )
            continue

        message = (
            _scheduled_prompt_message(prompt, tenant_id) + await _already_notified_note(chat_id)
            if prompt
            else build_goals_proactive_system_event_message(goals)
        )
        payload = {
            "message": message,
            "chat_id": str(chat_id),
            "user_id": str(chat_id),
            "username": "Usuario",
            "chat_type": "private",
            "tenant_id": tenant_id,
            "is_system_prompt": True,
            "skip_session_lock": True,
        }
        _attach_scanned_vault(payload, db_path)
        if prompt:
            # What the chat history shows as the "user" line of this turn.
            payload["user_incoming"] = f"[Cron] {prompt}"
        # The slot counts as run once posted (a failed run is not retried: it would re-fire every
        # poll of this minute). The turn runs in the background, queued behind any running one.
        if str(item.get("kind") or "").strip().lower() != "once":
            fired[str(item.get("id"))] = now
        else:
            drop.append(str(item.get("id")))
        await _spawn_proactive(
            chat_id,
            _deliver_wall_cron_turn(
                payload=payload, headers=headers, chat_id=chat_id, tenant_id=tenant_id,
                worker_id=worker_id, cron_id=item.get("id"), prompt=prompt,
            ),
            after_running=True,
        )

    if drop or fired:
        try:
            await _enqueue_chat_state_write(
                db_path=db_path,
                chat_id=chat_id,
                tenant_id=tenant_id or "default",
                key=_GOALS_CRON_WALL_KEY,
                patch={"remove": drop, "last_fire": fired},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("goals_proactive_wall: no se pudo guardar la lista chat=%s: %s", chat_id, exc)

async def _run_loop_proactive_tick() -> None:
    """Escanea agent_config y dispara auto-mejora meditate (SYSTEM_EVENT al worker)."""
    now = time.time()
    scan_paths = _goals_ticker_scan_db_paths()
    headers: Dict[str, str] = {}
    if TAILSCALE_AUTH_KEY:
        headers["X-Tailscale-Auth-Key"] = TAILSCALE_AUTH_KEY
    for db_path in scan_paths:
        await _run_loop_proactive_tick_one_db(db_path, now=now, headers=headers)


async def _run_loop_proactive_tick_one_db(
    db_path: str,
    *,
    now: float,
    headers: Dict[str, str] | None = None,
) -> None:
    from duckclaw.commands.loop import (
        build_loop_self_system_event_message,
        get_loop_last_activity_epoch,
        is_loop_active_mode,
        is_loop_awaiting_user,
        is_loop_delta_idle_mode,
        post_loop_self_tick_async,
    )
    from duckclaw.commands.loop_state_keys import (
        LOOP_AWAITING_USER_KEY,
        LOOP_CATCHUP_DUE_KEY,
        LOOP_LAST_ACTIVITY_KEY,
        LOOP_PENDING_TICK_KEY,
        get_loop_chat_state,
    )

    try:
        with duckclaw_open_for_read_scan(db_path) as db_ro:
            raw = db_ro.query(
                "SELECT key, value FROM agent_config WHERE "
                "key LIKE 'chat_%_loop_delta_seconds' OR key LIKE 'chat_%_meditate_delta_seconds'"
            )
            rows = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception as exc:  # noqa: BLE001
        if _goals_proactive_db_open_error_is_expected(exc):
            msg = str(exc).lower()
            if "could not set lock" in msg or "conflicting lock" in msg:
                _log_goals_lock_skip(db_path, exc)
            else:
                logger.debug("meditate_proactive: omitiendo %s: %s", db_path, exc)
        else:
            logger.warning("meditate_proactive: no se pudo leer agent_config (%s): %s", db_path, exc)
        return

    seen_chats: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or "")
        chat_id = chat_id_from_loop_delta_config_key(key)
        if not chat_id or chat_id in seen_chats:
            continue
        seen_chats.add(chat_id)
        try:
            delta_s = int(str(row.get("value") or "0").strip() or "0")
        except ValueError:
            continue
        if delta_s <= 0:
            continue

        with duckclaw_open_for_read_scan(db_path) as db:
            tenant_id = (get_loop_chat_state(db, chat_id, _MEDITATE_TENANT_KEY) or "").strip()
            worker_id = (get_loop_chat_state(db, chat_id, _MEDITATE_WORKER_KEY) or "").strip()
            if not worker_id:
                worker_id = (get_chat_state(db, chat_id, "worker_id") or "").strip()
            if not tenant_id:
                tenant_id = (get_chat_state(db, chat_id, "tenant_id") or "").strip()
            if not tenant_id:
                # /aware off deja loop_tenant vacÃ­o; Integraciones guarda API keys
                # bajo admin_conversations.tenant_id (workspace), no "default".
                try:
                    from duckclaw.shared_db_grants import _sql_lit

                    cid = _sql_lit(str(chat_id or ""), 128)
                    rows = db.execute(
                        "SELECT tenant_id FROM main.admin_conversations "
                        f"WHERE conversation_id = '{cid}' LIMIT 1"
                    )
                    if rows:
                        tenant_id = str(rows[0][0] or "").strip()
                except Exception:
                    tenant_id = ""
            if not tenant_id:
                tenant_id = "default"
            if not worker_id or worker_id.lower() == "manager":
                logger.debug("meditate_proactive: omitiendo chat=%s sin worker", chat_id)
                continue

            idle_mode = is_loop_delta_idle_mode(db, chat_id)
            active_mode = is_loop_active_mode(db, chat_id)
            pending_tick = (get_loop_chat_state(db, chat_id, LOOP_PENDING_TICK_KEY) or "").strip() == "1"
            catchup_due = (get_loop_chat_state(db, chat_id, LOOP_CATCHUP_DUE_KEY) or "").strip() == "1"

            if idle_mode:
                last_act = get_loop_last_activity_epoch(db, chat_id)
                silence = (now - last_act) if last_act > 0 else 0.0
                if not catchup_due:
                    if pending_tick:
                        stale_after = max(float(delta_s) * 2.0, 180.0)
                        if last_act <= 0 or silence < stale_after:
                            continue
                    if last_act <= 0 or silence < float(delta_s):
                        continue
                message = build_loop_self_system_event_message(
                    db, chat_id, tenant_id, scheduled=True, active_mode=active_mode
                )
            else:
                last_raw = (get_loop_chat_state(db, chat_id, _MEDITATE_LAST_FIRE_KEY) or "").strip()
                try:
                    last_fire = float(last_raw) if last_raw else 0.0
                except ValueError:
                    last_fire = 0.0
                if not catchup_due:
                    if last_fire > 0 and (now - last_fire) < float(delta_s):
                        continue
                message = build_loop_self_system_event_message(
                    db, chat_id, tenant_id, scheduled=True
                )

            try:
                from duckclaw.graphs.activity import get_activity

                activity = get_activity(chat_id) or {}
                if str(activity.get("status") or "").upper() == "BUSY":
                    # Due tick missed while chat is BUSY — queue catch-up for next IDLE poll.
                    # Do not reuse loop_pending_tick (in-flight + 2× silence semantics).
                    await _enqueue_chat_state_write(
                        db_path=db_path,
                        chat_id=chat_id,
                        tenant_id=tenant_id,
                        key=LOOP_CATCHUP_DUE_KEY,
                        value="1",
                    )
                    logger.debug(
                        "meditate_proactive: BUSY catch-up queued chat=%s",
                        chat_id,
                    )
                    continue
            except Exception:
                pass

        if _proactive_busy(chat_id):
            logger.debug("meditate_proactive: chat=%s con turno en curso; espera", chat_id)
            continue
        # In-flight guard for concurrent Heartbeat/Gateway pollers. Cleared on
        # success/failure below — never leave pending=1 after a completed tick
        # (that forced silence >= 2× interval while the footer promised 1×).
        if idle_mode:
            await _enqueue_chat_state_write(
                db_path=db_path,
                chat_id=chat_id,
                tenant_id=tenant_id,
                key=LOOP_PENDING_TICK_KEY,
                value="1",
            )

        async def _deliver_loop_turn(
            chat_id: Any, tenant_id: str, worker_id: str, message: str, idle_mode: bool, active_mode: bool
        ) -> None:
            try:
                result = await post_loop_self_tick_async(
                    chat_id=chat_id,
                    tenant_id=tenant_id,
                    worker_id=worker_id,
                    message=message,
                    headers=headers or {},
                    timeout=_GOALS_PROACTIVE_HTTP_TIMEOUT,
                    vault_db_path=db_path,
                )
                if not result.get("ok"):
                    logger.warning(
                        "meditate_proactive: HTTP failed chat=%s status=%s err=%s",
                        chat_id,
                        result.get("status_code"),
                        result.get("error") or result.get("body"),
                    )
                    if idle_mode:
                        await _enqueue_chat_state_write(
                            db_path=db_path,
                            chat_id=chat_id,
                            tenant_id=tenant_id,
                            key=LOOP_PENDING_TICK_KEY,
                            value="0",
                        )
                    return
                logger.info("meditate_proactive: tick OK chat=%s worker=%s", chat_id, worker_id)
                await _enqueue_chat_state_write(
                    db_path=db_path,
                    chat_id=chat_id,
                    tenant_id=tenant_id,
                    key=LOOP_CATCHUP_DUE_KEY,
                    value="0",
                )
                # One push per tick, verdict as title (watch-friendly); none when nothing new.
                parts = _loop_push_parts(result.get("body"))
                if parts is None:
                    logger.info("web_push: omitida tag=duckclaw-loop-%s (veredicto sin novedades)", chat_id)
                elif _held_by_quiet_hours(parts, f"duckclaw-loop-{chat_id}"):
                    pass
                elif await _remember_verdict(chat_id, *parts):
                    await _send_web_push_notification(
                        title=parts[0],
                        body=parts[1],
                        url="/playground",
                        tag=f"duckclaw-loop-{chat_id}",
                    )
                if idle_mode:
                    # Re-anchor even when gateway skip persist/touch (Telegram SYSTEM_EVENT).
                    await _enqueue_chat_state_write(
                        db_path=db_path,
                        chat_id=chat_id,
                        tenant_id=tenant_id,
                        key=LOOP_LAST_ACTIVITY_KEY,
                        value=str(time.time()),
                    )
                    await _enqueue_chat_state_write(
                        db_path=db_path,
                        chat_id=chat_id,
                        tenant_id=tenant_id,
                        key=LOOP_PENDING_TICK_KEY,
                        value="0",
                    )
                    if active_mode:
                        await _enqueue_chat_state_write(
                            db_path=db_path,
                            chat_id=chat_id,
                            tenant_id=tenant_id,
                            key=LOOP_AWAITING_USER_KEY,
                            value="0",
                        )
                else:
                    await _enqueue_chat_state_write(
                        db_path=db_path,
                        chat_id=chat_id,
                        tenant_id=tenant_id,
                        key=_MEDITATE_LAST_FIRE_KEY,
                        value=str(now),
                    )
            except Exception as exc:  # noqa: BLE001
                if idle_mode:
                    try:
                        await _enqueue_chat_state_write(
                            db_path=db_path,
                            chat_id=chat_id,
                            tenant_id=tenant_id,
                            key=LOOP_PENDING_TICK_KEY,
                            value="0",
                        )
                    except Exception:  # noqa: BLE001
                        pass
                logger.exception("meditate_proactive: invoke failed chat=%s: %s", chat_id, exc)

        message += await _already_notified_note(chat_id)
        await _spawn_proactive(
            chat_id, _deliver_loop_turn(chat_id, tenant_id, worker_id, message, idle_mode, active_mode)
        )


async def _docker_daemon_reachable() -> bool:
    """Comprueba si el CLI ``docker`` puede hablar con el daemon (OrbStack / Docker Desktop)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker",
            "info",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return False
    try:
        rc = await asyncio.wait_for(proc.wait(), timeout=18.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return False
    return rc == 0


async def _github_pat_api_user_status(token: str) -> int | None:
    """GET /user; retorna status HTTP o None si error de red/timeouts. No loguear el token."""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"token {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=15.0,
            )
            return int(resp.status_code)
    except Exception:
        return None


def _enqueue_github_pat_invalid_task_audit() -> None:
    """Mejor esfuerzo: registrar en task_audit_log vÃ­a singleton writer (401 PAT)."""
    from duckclaw.db_write_queue import enqueue_typed_command, poll_task_status_sync
    from duckclaw.write_commands import AppendTaskAuditCommand

    dp = ""
    try:
        dp = str(get_gateway_db_path() or "").strip()
    except Exception:
        return
    if not dp:
        return
    db_path = str(Path(dp).expanduser().resolve())
    task_id = f"TASK-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    qp = "GitHub PAT invÃ¡lido o expirado (401) â€” revisa GITHUB_TOKEN en .env"
    plan = "github_pat_invalid"
    tenant = (os.environ.get("DUCKCLAW_GITHUB_MCP_HEALTH_AUDIT_TENANT") or "system").strip() or "system"
    cmd = AppendTaskAuditCommand(
        task_id=task_id,
        tenant_id=tenant,
        audit_task_id=task_id,
        worker_id="heartbeat",
        query_prefix=qp,
        status="FAILED",
        duration_ms=0,
        plan_title=plan,
    )
    tid = enqueue_typed_command(cmd, db_path=db_path, user_id="default")
    poll_task_status_sync(tid, timeout_sec=12.0)


async def _github_mcp_health_tick(r: redis.Redis) -> None:
    docker_ok = await _docker_daemon_reachable()
    if not docker_ok:
        logger.warning(
            "GitHub MCP health: docker no responde (`docker info`). GitHub MCP desde gateway requerirÃ¡ Docker."
        )

    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if not token:
        return

    status = await _github_pat_api_user_status(token)
    if status is None:
        logger.warning("GitHub MCP health: error de red o timeout al llamar api.github.com/user")
        return
    if status == 200:
        logger.debug("GitHub MCP health: PAT OK (api.github.com/user 200)")
        return
    if status == 401:
        try:
            set_ok = await r.set(_GITHUB_PAT_401_AUDIT_COOLDOWN_KEY, "1", ex=3600, nx=True)
        except Exception:
            set_ok = True
        if set_ok:
            logger.error("GitHub MCP health: GITHUB_TOKEN inválido o expirado (401)")
            try:
                await asyncio.to_thread(_enqueue_github_pat_invalid_task_audit)
            except Exception:
                logger.debug("GitHub PAT 401 audit enqueue failed", exc_info=True)
        else:
            logger.debug("GitHub MCP health: GITHUB_TOKEN 401 (cooldown activo)")
        return

    logger.warning("GitHub MCP health: api.github.com/user â†’ HTTP %s", status)


async def run_heartbeat() -> None:
    r = redis.from_url(REDIS_URL)
    interval = float(HEARTBEAT_INTERVAL_SECONDS)
    poll = max(5, GOALS_TICKER_POLL_SECONDS)
    # Primer ciclo debe poder evaluar homeostasis de inmediato (antes: evaluar y luego sleep).
    last_homeo = time.time() - interval
    last_github_health = 0.0

    while True:
        try:
            await _run_goals_proactive_tick()
        except Exception as exc:  # noqa: BLE001
            logger.exception("goals_proactive: ciclo: %s", exc)

        try:
            await _run_loop_proactive_tick()
        except Exception as exc:  # noqa: BLE001
            logger.exception("meditate_proactive: ciclo: %s", exc)

        now_mono = time.monotonic()
        if now_mono - last_github_health >= GITHUB_MCP_HEALTH_SECONDS:
            try:
                await _github_mcp_health_tick(r)
            except Exception as exc:  # noqa: BLE001
                logger.exception("GitHub MCP health: tick fallÃ³: %s", exc)
            last_github_health = now_mono

        try:
            # Sandbox zombies: the gateway reaps on use; this covers days with no runs.
            # Throttled inside (every 10 min); no-op without Docker access.
            from duckclaw.graphs.sandbox import reap_idle_sandboxes

            await asyncio.to_thread(reap_idle_sandboxes)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sandbox reaper: %s", exc)

        now = time.time()
        if now - last_homeo >= interval:
            logger.info("Iniciando ciclo de evaluaciÃ³n de Homeostasis...")
            try:
                anomalies = await _evaluate_homeostasis()
                logger.info("AnomalÃ­as encontradas: %s", len(anomalies))

                for anomaly in anomalies:
                    tenant_id = str(anomaly.get("tenant_id", "")).strip() or "default"
                    alert_type = str(anomaly.get("belief_key", "")).strip() or "unknown"
                    admin_chat_id = str(anomaly.get("admin_chat_id", "")).strip()
                    observed_value = anomaly.get("observed_value")

                    if not admin_chat_id:
                        logger.warning(
                            "AnomalÃ­a sin admin_chat_id (tenant_id=%s, alert_type=%s)",
                            tenant_id,
                            alert_type,
                        )
                        continue

                    if not await check_cooldown(r, tenant_id, alert_type):
                        logger.info(
                            "Cooldown activo para tenant=%s alert_type=%s; no se envÃ­a.",
                            tenant_id,
                            alert_type,
                        )
                        continue

                    logger.info(
                        "AnomalÃ­a detectada en tenant=%s, belief=%s. Inyectando pensamiento...",
                        tenant_id,
                        alert_type,
                    )

                    message = (
                        "[SYSTEM_EVENT: AnomalÃ­a detectada en "
                        f"{alert_type}. Valor actual: {observed_value}. "
                        "EvalÃºa la situaciÃ³n y notifica al usuario si es crÃ­tico.]"
                    )
                    payload = {
                        "message": message,
                        "chat_id": admin_chat_id,
                        "is_system_prompt": True,
                    }

                    headers: Dict[str, str] = {}
                    if TAILSCALE_AUTH_KEY:
                        headers["X-Tailscale-Auth-Key"] = TAILSCALE_AUTH_KEY

                    try:
                        async with httpx.AsyncClient() as client:
                            resp = await client.post(
                                GATEWAY_URL,
                                params={"tenant_id": tenant_id},
                                json=payload,
                                headers=headers,
                                timeout=30,
                            )
                            if 200 <= resp.status_code < 300:
                                await _send_web_push_notification(
                                    title="DuckClaw alerta",
                                    body=f"Anomalía detectada: {alert_type}",
                                    url="/admin/overview",
                                    tag=f"duckclaw-anomaly-{tenant_id}-{alert_type}",
                                )
                    except Exception as e:  # noqa: BLE001
                        logger.exception("Error enviando evento al Gateway: %s", e)

            except Exception as e:  # noqa: BLE001
                logger.exception("Error en ciclo de heartbeat: %s", e)

            last_homeo = time.time()

        await asyncio.sleep(poll)


if __name__ == "__main__":
    asyncio.run(run_heartbeat())
