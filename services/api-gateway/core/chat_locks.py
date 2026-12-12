"""Mutex por chat_id vía Redis para serializar invocaciones concurrentes."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from typing import Any

# Turns running per chat in this process. The Redis lock below expires after 10 s,
# so it does not tell whether a long turn is still running.
# ponytail: in-process, assumes one gateway process; use a Redis counter with several.
_TURNS_IN_FLIGHT: dict[str, int] = {}


def chat_turn_in_flight(chat_id: str) -> bool:
    return _TURNS_IN_FLIGHT.get(chat_id, 0) > 0


async def clear_cancel_after_cancelled_turn(chat_id: str) -> None:
    """Clear a pending cancel for a new turn, but only once the turn it targeted stopped.

    The cancel flag is per chat. Clearing it as soon as the next message arrived
    erased the cancel before the running turn checked it (the turn was still building
    its worker), so both ran to the end: 12-dic, /revisar_correos twice in parallel.
    Ends when that turn stops or the flag expires (300 s).
    """
    from duckclaw.graphs.chat_cancel import clear_chat_cancel, is_chat_cancel_requested

    while chat_turn_in_flight(chat_id) and is_chat_cancel_requested(chat_id):
        await asyncio.sleep(0.5)
    clear_chat_cancel(chat_id)


@asynccontextmanager
async def chat_lock(redis_client: Any, chat_id: str):
    """
    Mutex por chat_id usando Redis (si está disponible).

    - Clave: lock:chat:{chat_id}
    - timeout: evita locks huérfanos si el proceso muere durante la ejecución.
    - blocking_timeout: tiempo máximo esperando el lock antes de soltar y continuar.
    """
    if redis_client is None:
        yield
        return
    lock_key = f"lock:chat:{chat_id}"
    lock = redis_client.lock(lock_key, timeout=10, blocking_timeout=15)
    acquired = False
    try:
        acquired = await lock.acquire()
        yield
    finally:
        if acquired:
            try:
                await lock.release()
            except Exception:
                pass


def chat_parallel_invocations_enabled() -> bool:
    """
    Si True, no se serializa por chat_id: varios POST concurrentes (p. ej. Telegram)
    pueden ejecutar el grafo a la vez.

    ``CHAT_PARALLEL_INVOCATIONS`` es alias de ``DUCKCLAW_CHAT_PARALLEL_INVOCATIONS``.
    """
    for key in ("DUCKCLAW_CHAT_PARALLEL_INVOCATIONS", "CHAT_PARALLEL_INVOCATIONS"):
        if (os.environ.get(key) or "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


@asynccontextmanager
async def maybe_chat_lock(redis_client: Any, chat_id: str):
    if chat_parallel_invocations_enabled():
        yield
        return
    async with chat_lock(redis_client, chat_id):
        yield


@asynccontextmanager
async def maybe_chat_lock_for_request(redis_client: Any, chat_id: str, skip_session_lock: bool):
    """Evita lock de sesión para tareas internas (p. ej. SUMMARIZE_NEW_CONTEXT)."""
    if skip_session_lock:
        yield
        return
    _TURNS_IN_FLIGHT[chat_id] = _TURNS_IN_FLIGHT.get(chat_id, 0) + 1
    try:
        async with maybe_chat_lock(redis_client, chat_id):
            yield
    finally:
        left = _TURNS_IN_FLIGHT.get(chat_id, 1) - 1
        if left > 0:
            _TURNS_IN_FLIGHT[chat_id] = left
        else:
            _TURNS_IN_FLIGHT.pop(chat_id, None)
