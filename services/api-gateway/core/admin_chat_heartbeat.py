"""Heartbeats de chat admin → SSE (Redis pub/sub), sin egress Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

_log = logging.getLogger(__name__)

ADMIN_HEARTBEAT_CHANNEL_PREFIX = "duckclaw:admin-heartbeat:"
ADMIN_HEARTBEAT_BACKLOG_PREFIX = "duckclaw:admin-heartbeat-backlog:"


def admin_heartbeat_channel(chat_id: str) -> str:
    cid = str(chat_id or "").strip() or "unknown"
    return f"{ADMIN_HEARTBEAT_CHANNEL_PREFIX}{cid}"


def admin_heartbeat_backlog_key(chat_id: str) -> str:
    cid = str(chat_id or "").strip() or "unknown"
    return f"{ADMIN_HEARTBEAT_BACKLOG_PREFIX}{cid}"


def parse_admin_heartbeat_payload(raw: str) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    text = str(data.get("text") or "").strip()
    if not text:
        return None
    kind = str(data.get("kind") or "status").strip() or "status"
    out: dict[str, Any] = {"text": text, "kind": kind}
    wid = str(data.get("worker_id") or "").strip()
    if wid:
        out["worker_id"] = wid
    raw_slot = data.get("swarm_slot")
    if raw_slot is not None:
        try:
            out["swarm_slot"] = max(1, int(raw_slot))
        except (TypeError, ValueError):
            out["swarm_slot"] = 1
    raw_turn = data.get("turn_user_index")
    if raw_turn is not None:
        try:
            out["turn_user_index"] = max(1, int(raw_turn))
        except (TypeError, ValueError):
            pass
    aid = str(data.get("artifact_id") or "").strip()
    if aid:
        out["artifact_id"] = aid
    tid = str(data.get("artifact_tenant_id") or "").strip()
    if tid:
        out["artifact_tenant_id"] = tid
    tn = str(data.get("tool_name") or "").strip()
    if tn:
        out["tool_name"] = tn
    tp = str(data.get("tool_phase") or "").strip().lower()
    if tp in ("start", "done", "error"):
        out["tool_phase"] = tp
    td = str(data.get("tool_detail") or "").strip()
    if td:
        out["tool_detail"] = td
    tr = str(data.get("tool_rename") or "").strip()
    if tr:
        out["tool_rename"] = tr
    # run_sandbox artifacts (charts): without these the detached/iOS poll never
    # learned about them, so images could not render inline.
    aids = data.get("artifact_ids")
    if isinstance(aids, list):
        clean = [str(a).strip() for a in aids if str(a).strip()]
        if clean:
            out["artifact_ids"] = clean
    srid = str(data.get("sandbox_run_id") or "").strip()
    if srid:
        out["sandbox_run_id"] = srid
    ts = data.get("ts")
    if ts is not None:
        try:
            out["ts"] = float(ts)
        except (TypeError, ValueError):
            pass
    em = data.get("elapsed_ms")
    if em is not None:
        try:
            out["elapsed_ms"] = max(0.0, float(em))
        except (TypeError, ValueError):
            pass
    return out


async def iter_admin_heartbeats(
    redis_client: Any,
    chat_id: str,
    *,
    stop: asyncio.Event | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Escucha pub/sub hasta que ``stop`` se active o se cancele la tarea."""
    if redis_client is None:
        return
    channel = admin_heartbeat_channel(chat_id)
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(channel)
    try:
        while stop is None or not stop.is_set():
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.25)
            if not msg:
                await asyncio.sleep(0.05)
                continue
            if msg.get("type") != "message":
                continue
            data = msg.get("data")
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            parsed = parse_admin_heartbeat_payload(str(data or ""))
            if parsed:
                yield parsed
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.debug("admin heartbeat listener stopped chat_id=%r: %s", chat_id, exc)
    finally:
        try:
            await pubsub.unsubscribe(channel)
        except Exception:
            pass
        try:
            await pubsub.aclose()
        except Exception:
            pass


# Last backlog event of a detached turn; the polling client stops on it.
TURN_DONE_KIND = "turn_done"


async def reset_admin_heartbeat_backlog(redis_client: Any, chat_id: str) -> None:
    """Start each turn with an empty backlog.

    The backlog only rehydrates the *in-flight* turn after a PWA detach; the UI
    pastes it under the latest user message, so leftovers from the previous turn
    showed up there as that turn's (frozen) tool box.
    """
    if redis_client is None or not (chat_id or "").strip():
        return
    try:
        await redis_client.delete(admin_heartbeat_backlog_key(chat_id))
    except Exception as exc:
        _log.debug("admin heartbeat backlog reset failed chat_id=%r: %s", chat_id, exc)


ADMIN_DETACHED_TURN_PREFIX = "duckclaw:admin-detached-turn:"


async def claim_admin_detached_turn(redis_client: Any, chat_id: str) -> str:
    """Mark a newly accepted detached turn as the chat's latest and return its id."""
    turn_id = uuid.uuid4().hex
    if redis_client is not None and (chat_id or "").strip():
        try:
            await redis_client.set(f"{ADMIN_DETACHED_TURN_PREFIX}{chat_id}", turn_id, ex=6 * 3600)
        except Exception as exc:
            _log.debug("admin detached turn claim failed chat_id=%r: %s", chat_id, exc)
    return turn_id


async def is_latest_admin_detached_turn(redis_client: Any, chat_id: str, turn_id: str) -> bool:
    """False once a newer detached turn was accepted for the chat.

    That newer turn waits on the chat lock while this one finishes; its client polls
    the same backlog, so this turn's ``turn_done`` ended that poll and showed
    "no reply" while the newer turn had not even started.
    """
    if redis_client is None:
        return True
    try:
        current = await redis_client.get(f"{ADMIN_DETACHED_TURN_PREFIX}{chat_id}")
    except Exception:
        return True
    if isinstance(current, bytes):
        current = current.decode("utf-8", errors="replace")
    return current in (None, turn_id)


async def close_orphaned_admin_turns(redis_client: Any) -> int:
    """At gateway startup, end every turn a restart killed mid-flight.

    A killed turn never publishes ``turn_done``, so a detached (iOS/PWA) client
    kept polling for up to 4 h with the composer locked. Any backlog whose last
    event is not ``turn_done`` belonged to this (now dead) process.
    ponytail: assumes one gateway process; with several, track the owner pid.
    """
    if redis_client is None:
        return 0
    closed = 0
    try:
        async for key in redis_client.scan_iter(match=f"{ADMIN_HEARTBEAT_BACKLOG_PREFIX}*"):
            last = await redis_client.lrange(key, -1, -1)
            raw = last[0] if last else ""
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            parsed = parse_admin_heartbeat_payload(str(raw or ""))
            if parsed is None or parsed.get("kind") == TURN_DONE_KIND:
                continue
            payload = {"text": "turn interrupted", "kind": TURN_DONE_KIND, "ts": time.time() * 1000}
            await redis_client.rpush(key, json.dumps(payload))
            closed += 1
    except Exception as exc:
        _log.debug("close_orphaned_admin_turns failed: %s", exc)
    return closed


ADMIN_TURN_TOKENS_PREFIX = "duckclaw:admin-turn-tokens:"
_TURN_TOKEN_FIELDS = ("usage_tokens", "context_estimated_tokens", "context_token_breakdown")


async def save_admin_turn_tokens(redis_client: Any, chat_id: str, payload: dict[str, Any]) -> None:
    """Keep the last turn's token meta so the header survives reloads and detached
    (iOS) turns, which finish from history and never see the turn response."""
    meta = {k: payload[k] for k in _TURN_TOKEN_FIELDS if payload.get(k) not in (None, {}, "")}
    if redis_client is None or not meta or not (chat_id or "").strip():
        return
    try:
        await redis_client.set(
            f"{ADMIN_TURN_TOKENS_PREFIX}{chat_id}", json.dumps(meta), ex=30 * 24 * 3600
        )
    except Exception as exc:
        _log.debug("admin turn tokens save failed chat_id=%r: %s", chat_id, exc)


async def load_admin_turn_tokens(redis_client: Any, chat_id: str) -> dict[str, Any] | None:
    if redis_client is None or not (chat_id or "").strip():
        return None
    try:
        raw = await redis_client.get(f"{ADMIN_TURN_TOKENS_PREFIX}{chat_id}")
        data = json.loads(raw) if raw else None
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def list_admin_heartbeat_backlog(
    redis_client: Any,
    chat_id: str,
    *,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Devuelve los últimos heartbeats persistidos temporalmente para un chat admin."""
    if redis_client is None:
        return []
    from duckclaw.graphs.chat_heartbeat import ADMIN_HEARTBEAT_BACKLOG_MAX

    safe_limit = max(1, min(int(limit or 40), ADMIN_HEARTBEAT_BACKLOG_MAX))
    key = admin_heartbeat_backlog_key(chat_id)
    try:
        rows = await redis_client.lrange(key, -safe_limit, -1)
    except Exception as exc:
        _log.debug("admin heartbeat backlog read failed chat_id=%r: %s", chat_id, exc)
        return []
    out: list[dict[str, Any]] = []
    for row in rows or []:
        if isinstance(row, bytes):
            row = row.decode("utf-8", errors="replace")
        parsed = parse_admin_heartbeat_payload(str(row or ""))
        if parsed:
            out.append(parsed)
    return out
