import asyncio
from unittest.mock import Mock

import pytest

from jupyter_aiterminal.session_registry import SessionBusyError, SessionRegistry


class _FakeSession:
    """Minimal AgentSession surface the registry drives."""

    def __init__(self, session_id: str = "session-1") -> None:
        self.session_id = session_id
        self.emit = None
        self.sinks: list = []
        self.closed = False

    def add_emit_sink(self, sink):
        if sink is None:
            return
        if self.emit is None:
            self.emit = sink
            return
        if sink not in self.sinks and sink is not self.emit:
            self.sinks.append(sink)

    def remove_emit_sink(self, sink):
        if sink in self.sinks:
            self.sinks.remove(sink)
        if sink is self.emit:
            self.emit = self.sinks.pop(0) if self.sinks else None

    async def emit_event(self, event):
        for sink in [self.emit, *self.sinks]:
            if sink is not None:
                sink(event)

    async def close(self):
        self.closed = True


def test_attach_keeps_every_browser_attached():
    registry = SessionRegistry()
    session = _FakeSession()
    registry.remember(session)
    first = Mock()
    second = Mock()

    attached = registry.attach("session-1", first)
    assert attached is session
    assert registry.attached("session-1") is True

    # A refreshed/reopened browser joins the session instead of displacing the
    # previous sink, which would leave that tab silently stuck.
    attached = registry.attach("session-1", second)
    assert attached is session
    assert registry.attached("session-1") is True

    asyncio.run(session.emit_event({"type": "ready"}))
    first.assert_called_once_with({"type": "ready"})
    second.assert_called_once_with({"type": "ready"})


def test_attach_unknown_session_raises_key_error():
    registry = SessionRegistry()
    with pytest.raises(KeyError):
        registry.attach("missing", Mock())


def test_session_busy_error_is_still_importable():
    assert issubclass(SessionBusyError, RuntimeError)


def test_detach_drops_only_matching_sink():
    registry = SessionRegistry()
    session = _FakeSession()
    registry.remember(session)

    class Handler:
        def __init__(self):
            self.events = []

        def emit(self, event):
            self.events.append(event)

    owner = Handler()
    other = Handler()
    extra = Handler()
    registry.attach("session-1", owner.emit)
    registry.attach("session-1", extra.emit)

    # A different handler must not detach other browsers.
    registry.detach("session-1", other.emit)
    assert registry.attached("session-1") is True

    registry.detach("session-1", owner.emit)
    assert registry.attached("session-1") is True

    registry.detach("session-1", extra.emit)
    assert registry.attached("session-1") is False


def test_shutdown_closes_session_and_clears_attachment():
    registry = SessionRegistry()
    session = _FakeSession()
    registry.remember(session)
    registry.attach("session-1", Mock())

    asyncio.run(registry.shutdown("session-1"))

    assert session.closed is True
    assert registry.get("session-1") is None
    assert registry.attached("session-1") is False
