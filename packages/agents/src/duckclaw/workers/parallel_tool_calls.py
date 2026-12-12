"""Run a step's independent tool calls at the same time (tools_node)."""

from __future__ import annotations

import contextvars
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

# ponytail: allowlist by name prefix; stateful MCPs (Android, browsers) keep running in order.
_PARALLEL_TOOL_PREFIXES = ("mcp__google_",)
_PARALLEL_TOOL_MAX = 6


def parallel_safe_tool_calls(tool_calls: list[dict[str, Any]]) -> bool:
    """True when a step's calls can run at the same time (all to stateless REST connectors)."""
    names = [str(tc.get("name") or "").strip() for tc in tool_calls]
    return len(names) > 1 and all(n.startswith(_PARALLEL_TOOL_PREFIXES) for n in names)


def start_parallel_tool_calls(
    tool_calls: list[dict[str, Any]],
    tool_lookup: dict[str, Any],
    precheck: Callable[[str, Any], Optional[str]],
) -> tuple[dict[int, Optional[str]], dict[int, tuple[float, Future]]]:
    """Precheck every call in order, then start the allowed ones together.

    12-dic: 31 get_thread + 31 unlabel_thread one by one took ~20 min. Returns the
    precheck result per call index and (start time, future) per started call; the
    caller consumes them in call order.
    """
    prechecked: dict[int, Optional[str]] = {}
    started: dict[int, tuple[float, Future]] = {}
    if not parallel_safe_tool_calls(tool_calls):
        return prechecked, started
    pool = ThreadPoolExecutor(max_workers=min(len(tool_calls), _PARALLEL_TOOL_MAX))
    for i, tc in enumerate(tool_calls):
        name = (tc.get("name") or "").strip()
        args = tc.get("args") or {}
        prechecked[i] = precheck(name, args)
        tool = tool_lookup.get(name)
        if prechecked[i] is None and tool is not None:
            inv = {**args} if isinstance(args, dict) else args
            started[i] = (time.perf_counter(), pool.submit(contextvars.copy_context().run, tool.invoke, inv))
    pool.shutdown(wait=False)  # queued calls still run; threads exit when done
    return prechecked, started
