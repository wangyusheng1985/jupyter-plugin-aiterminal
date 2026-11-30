"""Server-owned AI sessions that outlive their browser sockets.

A WebSocket attaches and detaches. It does not own the ACP session or the DSH
runtime. Explicit workspace shutdown is the only per-workspace close path.

Several browser sockets may attach to the same workspace session at once (for
example a duplicated tab). Every one of them receives the session's events: a
newest-sink-only model silently stranded the older tab, which kept showing a
cell as running after the turn had already finished.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

from .agent import AgentSession


class SessionBusyError(RuntimeError):
    """Retained for backwards-compatible imports.

    Attaching a new browser joins the existing workspace session instead of
    failing, so this error is no longer raised by :meth:`SessionRegistry.attach`.
    """


def _same_handler(first: Any, second: Any) -> bool:
    """Compare bound methods by their owner, not by a fresh method object."""
    first_owner = getattr(first, "__self__", None)
    if first_owner is not None or getattr(second, "__self__", None) is not None:
        return first_owner is getattr(second, "__self__", None)
    return first is second


class SessionRegistry:
    """One registry per Jupyter server process."""

    def __init__(self) -> None:
        self._sessions: dict[str, AgentSession] = {}
        self._attachments: dict[str, list[Callable[[dict[str, Any]], Any]]] = {}
        self._lock = asyncio.Lock()

    def get(self, session_id: str) -> AgentSession | None:
        return self._sessions.get(session_id)

    def remember(self, session: AgentSession) -> None:
        session_id = session.session_id
        if isinstance(session_id, str) and session_id:
            self._sessions[session_id] = session

    def attach(
        self,
        session_id: str,
        sink: Callable[[dict[str, Any]], Any],
    ) -> AgentSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        # Every attached browser keeps receiving events. A refresh adds a new
        # sink before the old socket closes, so takeover-only ownership would
        # leave the previous tab's running cell permanently unsettled.
        sinks = self._attachments.setdefault(session_id, [])
        if not any(_same_handler(existing, sink) for existing in sinks):
            sinks.append(sink)
        session.add_emit_sink(sink)
        return session

    def detach(self, session_id: str, sink: Callable[[dict[str, Any]], Any]) -> None:
        """Drop one browser sink without closing its AI session."""
        sinks = self._attachments.get(session_id)
        if sinks is not None:
            remaining = [
                existing for existing in sinks if not _same_handler(existing, sink)
            ]
            if remaining:
                self._attachments[session_id] = remaining
            else:
                self._attachments.pop(session_id, None)
        session = self._sessions.get(session_id)
        if session is not None:
            session.remove_emit_sink(sink)

    def attached(self, session_id: str) -> bool:
        return bool(self._attachments.get(session_id))

    async def shutdown(self, session_id: str) -> None:
        """Explicitly cancel and close one workspace session."""
        session = self._sessions.pop(session_id, None)
        self._attachments.pop(session_id, None)
        if session is not None:
            await session.close()

    async def close(self) -> None:
        """Jupyter server shutdown: close every surviving AI session."""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._attachments.clear()
        for session in sessions:
            await session.close()
