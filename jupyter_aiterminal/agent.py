from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from jupyter_core.paths import jupyter_config_dir, jupyter_data_dir

from .dsh_acp_events import DshAcpEventProjector
from .dsh_acp_session import DshAcpSession, DshAcpSessionError
from .dsh_storage import runtime_storage_home
from .pi_client import PiProcessError
from .settings import AgentConfigError, load_dsh_settings

Emit = Callable[[dict[str, Any]], Awaitable[None]]


def _same_emit_handler(first: Any, second: Any) -> bool:
    """Compare emit callables by their bound owner, not by a fresh method."""
    if first is None or second is None:
        return first is second
    first_owner = getattr(first, "__self__", None)
    if first_owner is not None or getattr(second, "__self__", None) is not None:
        return first_owner is getattr(second, "__self__", None)
    return first is second


# Legacy tool names for backward compatibility with existing tests/references
ALLOWED_TOOLS = ["Read", "Write", "Edit", "Bash", "Glob", "Grep"]
SYSTEM_PROMPT_APPEND = (
    "After a tool finishes, do not summarize, restate, reformat, or "
    "explain the tool output unless the user explicitly asked for a "
    "summary, explanation, or analysis. If they pasted a command or "
    "asked you to run something, execute it and stop. Do not add "
    "tables, recaps, or conclusions after Bash output."
)
CLI_PATH_PREFIX = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    str(Path.home() / ".local" / "bin"),
)
STRIP_INHERITED_ENV = ("ANTHROPIC_AUTH_TOKEN",)
NOT_CONNECTED_MESSAGE = "Not connected. Call connect() first."


# Legacy names kept importable for old tests. Production connect never uses them.
ClaudeAgentOptions = None  # type: ignore[assignment]
ClaudeSDKClient = None  # type: ignore[assignment]
HookMatcher = None  # type: ignore[assignment]


def _is_not_connected_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "CLIConnectionError":
        return str(exc).strip() == NOT_CONNECTED_MESSAGE
    if isinstance(exc, PiProcessError) or type(exc).__name__ == "PiProcessError":
        msg = str(exc).strip()
        return msg == NOT_CONNECTED_MESSAGE or "not running" in msg
    return False


_TERMINAL_REASON_FALLBACKS = {
    "completed": "completed",
    "cancelled": "cancelled",
    "failed": "failed",
}


def _terminal_reason(finished: dict[str, Any]) -> str:
    """Read the projector's stable terminal reason, falling back to status."""
    reason = finished.get("reason")
    if isinstance(reason, str) and reason:
        return reason
    status = finished.get("status")
    if isinstance(status, str):
        return _TERMINAL_REASON_FALLBACKS.get(status, "failed")
    return "failed"


class _NullTransportStartup:
    """Bootstrap view when there is no shared host runtime."""

    transport = None
    owns_bootstrap = True


@asynccontextmanager
async def _transport_startup(runtime: Any | None) -> Any:
    """Hold the shared host's bootstrap transaction, or a null one.

    A runtime that exposes ``transport_startup`` serializes the check for a
    shared transport, the first session's ``start``, and its adoption. Runtimes
    without that seam keep the previous per-instance behavior.
    """
    startup = getattr(runtime, "transport_startup", None)
    if not callable(startup):
        yield _NullTransportStartup()
        return
    async with startup() as view:
        yield view


def normalize_session_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        return None


def _apply_server_event(
    blocks: list[dict[str, Any]], event: dict[str, Any]
) -> list[dict[str, Any]]:
    event_type = event.get("type")
    if event_type == "text":
        msg_id = event.get("messageId")
        text = str(event.get("text", ""))
        if msg_id:
            for b in blocks:
                if b.get("kind") == "text" and b.get("messageId") == msg_id:
                    b["text"] = text
                    return blocks
        blocks.append(
            {
                "kind": "text",
                "id": f"text-{msg_id or uuid.uuid4().hex[:8]}",
                "text": text,
                "messageId": msg_id,
            }
        )
        return blocks
    if event_type == "tool_start":
        blocks.append(
            {
                "kind": "tool",
                "id": event.get("id"),
                "name": event.get("name", ""),
                "input": event.get("input", {}),
                "output": "",
                "status": "running",
                "startedAt": event.get("startedAt"),
            }
        )
        return blocks
    if event_type == "tool_end":
        tool_id = event.get("id")
        for b in blocks:
            if b.get("kind") == "tool" and b.get("id") == tool_id:
                b["output"] = str(event.get("output", ""))
                b["status"] = "error" if event.get("isError") else "done"
                if "durationMs" in event:
                    b["durationMs"] = event["durationMs"]
                if "lineCount" in event:
                    b["lineCount"] = event["lineCount"]
                if "byteCount" in event:
                    b["byteCount"] = event["byteCount"]
                break
        return blocks
    return blocks


class AgentSession:
    """Legacy WebSocket session facade over one DSH ACP session.

    Construction and ``start`` never install or spawn Pi/Claude; the only
    runtime is the reviewed :class:`~jupyter_aiterminal.dsh_acp_session.DshAcpSession`.
    The old Pi/Claude helper functions below stay importable for compatibility,
    but production never calls them.
    """

    def __init__(
        self,
        cwd: str,
        emit: Emit,
        resume_session_id: str | None = None,
        runtime: Any | None = None,
        workspace_file: str | None = None,
        is_detached: Callable[[], bool] | None = None,
        on_session_id_ready: Callable[[AgentSession], None] | None = None,
    ):
        self.cwd = cwd
        self.emit = emit
        self._emit_sinks: list[Emit] = []
        self._runtime = runtime
        self.workspace_file = workspace_file
        self._is_detached = is_detached
        self._on_session_id_ready = on_session_id_ready
        self.session_id: str | None = None
        self.runtime_id: str | None = None
        self.model = ""
        self.storage_root = dsh_storage_root()
        self._resume_requested = resume_session_id is not None
        self._resume_session_id = resume_session_id
        self._acp: DshAcpSession | None = None
        self._config: Any | None = None
        self._token = ""
        self._start_lock = asyncio.Lock()
        self._emit_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._running = False
        self._active_turn_id: str | None = None
        self.active_cell_id: str | None = None
        self.turn_events: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []
        self._last_turn_error = False
        # Last model the user asked for. Re-applied before a prompt if the
        # runtime's reported selection drifted (for example after a resume or
        # a runtime generation change), so a switch can never be silently
        # ignored by the next answer.
        self._selected_model: str | None = None
        # Last sanitized metadata advertised by a live session. A failed turn
        # discards the ACP session but keeps the durable session id, so the
        # selector must survive that gap: remember the model catalog and
        # commands here so an offline switch can be recorded and reported, then
        # re-applied when the next turn resumes the session.
        self._model_options: list[dict[str, str]] = []
        self._model_current: str | None = None
        self._commands: list[str] = []
        self._projector: DshAcpEventProjector | None = None
        self._legacy_text: dict[str, str] = {}
        self._legacy_thought: dict[str, str] = {}
        self._tool_names: dict[str, str] = {}
        # Pending approval scopes keyed by the ACP request id, so a future
        # handler can route a decision without reconstructing runtime identity.
        self._permission_scopes: dict[str, dict[str, str]] = {}

    @property
    def is_running(self) -> bool:
        return self._running

    def add_emit_sink(self, sink: Emit | None) -> None:
        """Deliver this session's events to one more attached browser."""
        if sink is None:
            return
        if self.emit is None:
            self.emit = sink
            return
        for existing in [self.emit, *self._emit_sinks]:
            if _same_emit_handler(existing, sink):
                return
        self._emit_sinks.append(sink)

    def remove_emit_sink(self, sink: Emit | None) -> None:
        """Stop delivering to a browser socket that closed or detached."""
        if sink is None:
            return
        self._emit_sinks = [
            existing
            for existing in self._emit_sinks
            if not _same_emit_handler(existing, sink)
        ]
        if _same_emit_handler(self.emit, sink):
            self.emit = self._emit_sinks.pop(0) if self._emit_sinks else None

    def is_detached(self) -> bool:
        if self._is_detached:
            return bool(self._is_detached())
        return False

    async def start(self) -> None:
        await self._ensure_session()

    async def _ensure_session(self) -> DshAcpSession | None:
        # The lock serialises concurrent starts so only one ACP session is
        # created; every failure below emits an error and leaves ``_acp`` unset
        # so a later call can retry (e.g. after fixing Settings).
        async with self._start_lock:
            if self._acp is not None:
                return self._acp
            if self._closed:
                return None
            try:
                config = load_dsh_settings()
            except AgentConfigError as exc:
                await self._emit_event(
                    {"type": "error", "code": "config", "message": str(exc)}
                )
                return None
            except Exception:  # noqa: BLE001 - never echo raw settings payloads
                await self._emit_event(
                    {
                        "type": "error",
                        "code": "config",
                        "message": (
                            "AI Terminal provider settings could not be loaded."
                        ),
                    }
                )
                return None

            self._config = config
            self.model = config.model
            self._token = config.token
            root = self.storage_root
            try:
                root.mkdir(parents=True, exist_ok=True, mode=0o700)
                # Refuse a symlinked storage root before chmod follows it.
                if root.is_symlink():
                    raise OSError(
                        "agent storage directory must not be a symbolic link"
                    )
                os.chmod(root, 0o700)
            except OSError as exc:
                await self._emit_event(
                    {
                        "type": "error",
                        "code": "runtime",
                        "message": f"Agent storage directory is not usable: {exc}",
                    }
                )
                return None

            acp: DshAcpSession | None = None
            try:
                runtime_home = runtime_storage_home(root, self._resume_session_id)
                select_runtime = getattr(self._runtime, "for_storage", None)
                if callable(select_runtime):
                    self._runtime = select_runtime(str(runtime_home))
                # The host bootstrap lock covers the whole transaction: seeing
                # whether a shared transport exists, starting the first session
                # (which spawns the only child), and adopting that transport.
                # Two concurrent first starts therefore cannot each spawn one.
                async with _transport_startup(self._runtime) as startup:
                    shared_transport = startup.transport
                    owns_transport = startup.owns_bootstrap
                    acp = DshAcpSession(
                        config=config,
                        cwd=self.cwd,
                        storage_root=root,
                        emit=self._on_acp_event,
                        on_notification=self._handle_notification,
                        resume_session_id=self._resume_session_id,
                        transport=shared_transport,
                        owns_transport=owns_transport,
                        runtime_home=runtime_home,
                    )
                    await acp.start()
                    if (
                        self._runtime is not None
                        and owns_transport
                        and acp._transport is not None
                    ):
                        # The first session already completed this transport's
                        # ACP ``initialize`` handshake, so the shared runtime
                        # adopts it instead of starting or initializing a
                        # second time. Its budget snapshot is recorded once; a
                        # later session on the same runtime shares the first
                        # snapshot and must not replace it with its own desired
                        # settings.
                        adopted = self._runtime.adopt_initialized_transport(
                            acp._transport,
                            snapshot=config.budget,
                            preflight_proven=acp.config_preflight_proven,
                        )
                        if adopted is not acp._transport:
                            # Never release ownership of a child this runtime
                            # did not install: that would leave a second
                            # process alive with no owner.
                            raise DshAcpSessionError(
                                "shared runtime did not adopt this session's "
                                "initialized transport"
                            )
                        acp._owns_transport = False
            except AgentConfigError as exc:
                # A dump-config row preflight failure is a configuration
                # problem, not a generic runtime spawn failure; keep that
                # classification and never echo a credential.
                if acp is not None:
                    await self._close_quietly(acp)
                await self._emit_event(
                    {
                        "type": "error",
                        "code": "config",
                        "message": self._safe_message(exc),
                    }
                )
                return None
            except DshAcpSessionError as exc:
                if acp is not None:
                    await self._close_quietly(acp)
                message = self._safe_message(exc)
                if self._resume_requested:
                    resume_error: dict[str, Any] = {
                        "type": "error",
                        "code": "resume",
                        "message": (
                            "Saved Agent context is unavailable; start a "
                            f"new context. ({message})"
                        ),
                    }
                    if self._resume_session_id:
                        # Keep the durable identity visible so a client never
                        # mistakes this failure for a fresh, silently replaced
                        # session.
                        resume_error["sessionId"] = self._resume_session_id
                    await self._emit_event(resume_error)
                else:
                    await self._emit_event(
                        {"type": "error", "code": "runtime", "message": message}
                    )
                return None
            except Exception as exc:  # noqa: BLE001 - surface safely
                if acp is not None:
                    await self._close_quietly(acp)
                await self._emit_event(
                    {
                        "type": "error",
                        "code": "runtime",
                        "message": self._safe_message(exc),
                    }
                )
                return None

            if self._closed:
                await self._close_quietly(acp)
                return None

            self._acp = acp
            self.session_id = acp.session_id
            self.runtime_id = acp.runtime_id
            if self._on_session_id_ready:
                try:
                    self._on_session_id_ready(self)
                except Exception:
                    pass
            await self._emit_event(
                {
                    "type": "ready",
                    "sessionId": self.session_id,
                    "contextState": "resumed" if self._resume_requested else "new",
                    "model": self.model,
                    "cwd": self.cwd,
                    "running": self._running,
                    "activeTurnId": self._active_turn_id,
                    "activeCellId": self.active_cell_id,
                }
            )
            for event in self._configuration_events():
                await self._emit_event(event)
            for event in self._metadata_events():
                await self._emit_event(event)
            return acp

    async def reemit_handshake(self, target_emit: Emit | None = None) -> None:
        """Re-emit handshake events to a newly attached websocket."""
        emit = target_emit or self.emit
        if not self.session_id or not self.runtime_id:
            return
        try:
            await emit(
                {
                    "type": "ready",
                    "sessionId": self.session_id,
                    "contextState": "resumed",
                    "model": self.model,
                    "cwd": self.cwd,
                    "running": self._running,
                    "activeTurnId": self._active_turn_id,
                    "activeCellId": self.active_cell_id,
                }
            )
            await emit(
                {
                    "type": "dsh/v1/connection",
                    "runtimeId": self.runtime_id,
                    "phase": "connected",
                }
            )
            await emit(
                {
                    "type": "dsh/v1/session",
                    "sessionId": self.session_id,
                    "runtimeId": self.runtime_id,
                    "phase": "resumed",
                }
            )
            await emit(
                {
                    "type": "dsh/v1/capabilities",
                    "runtimeId": self.runtime_id,
                    "capabilities": {
                        "cancel": {"status": "available"},
                        "approval": {
                            "status": "unavailable",
                            "reason": "approval is handled automatically by the runtime host",
                        },
                    },
                }
            )
            for event in self._configuration_events():
                await emit(event)
            for event in self._metadata_events():
                await emit(event)
        except Exception:
            pass

    @staticmethod
    def _read_model_options(
        config_options: Any,
    ) -> tuple[list[dict[str, str]], str | None] | None:
        """Extract the sanitized model catalog from ACP config options.

        Returns ``None`` when no model option is advertised, so callers can
        distinguish "the runtime stopped exposing a model selector" from "the
        selector is present but currently has no choices".
        """
        found = False
        models: list[dict[str, str]] = []
        current: str | None = None
        for option in (
            config_options if isinstance(config_options, list) else []
        ):
            if not isinstance(option, dict) or option.get("id") != "model":
                continue
            found = True
            value = option.get("currentValue")
            current = value if isinstance(value, str) else None
            raw_options = option.get("options")
            if not isinstance(raw_options, list):
                continue
            for entry in raw_options:
                if not isinstance(entry, dict):
                    continue
                model_id = entry.get("value")
                if not isinstance(model_id, str) or not model_id:
                    continue
                name = entry.get("name")
                models.append(
                    {
                        "id": model_id,
                        "name": name if isinstance(name, str) and name else model_id,
                    }
                )
        return (models, current) if found else None

    @staticmethod
    def _read_commands(available: Any) -> list[str]:
        return [
            command["name"]
            for command in (available if isinstance(available, list) else [])
            if isinstance(command, dict)
            and isinstance(command.get("name"), str)
            and command.get("name")
        ]

    def _metadata_events(self) -> list[dict[str, Any]]:
        """Session-scoped metadata: selectable models and slash commands.

        The runtime exposes the model selector through the standard ACP
        ``configOptions`` payload. Only sanitized id/name pairs travel to the
        frontend; the opaque routing value is the ``value`` field.

        A failed turn closes the live ACP session but preserves the durable
        session. In that gap the last advertised catalog is served from the
        cache so the selector stays usable; a model the user picked while
        offline is reported as the current one and is applied on the next
        resume.
        """
        acp = self._acp
        if acp is not None:
            parsed = self._read_model_options(
                getattr(acp, "config_options", None)
            )
            if parsed is None:
                self._model_options = []
                self._model_current = None
            else:
                self._model_options, self._model_current = parsed
            self._commands = self._read_commands(
                getattr(acp, "available_commands", None)
            )
        models = list(self._model_options)
        current = self._model_current
        commands = list(self._commands)
        if self._selected_model is not None:
            # The last explicit selection is the user's intent even while the
            # runtime still reports the previous default (for example after a
            # resume) or while no runtime is attached.
            current = self._selected_model
        if acp is None and not models and not commands:
            return []
        return [
            {"type": "models", "models": models, "current": current},
            {"type": "commands", "commands": commands},
        ]

    async def request_metadata(self) -> None:
        for event in self._metadata_events():
            await self._emit_event(event)

    async def set_model(self, value: str) -> None:
        """Switch this session's model through ACP ``set_config_option``.

        When a failed turn has discarded the live ACP session, the selection is
        still recorded and published so it can be applied when the next prompt
        resumes the durable session. Losing the runtime must not make the
        selector permanently fall back to the old model.
        """
        if not value or not value.strip():
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": (
                        "The model selection was empty; the model was not "
                        "changed."
                    ),
                }
            )
            return
        acp = self._acp
        if acp is None:
            self._selected_model = value
            await self.request_metadata()
            return
        try:
            await acp.set_config_option("model", value)
        except Exception:  # noqa: BLE001 - fixed message, never echo internals
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": "The model could not be switched for this session.",
                }
            )
            return
        self._selected_model = value
        await self.request_metadata()

    @staticmethod
    def _current_model(acp: DshAcpSession) -> str | None:
        options = getattr(acp, "config_options", None)
        for option in options if isinstance(options, list) else []:
            if option.get("id") != "model":
                continue
            current = option.get("currentValue")
            return current if isinstance(current, str) else None
        return None

    async def _apply_selected_model(self, acp: DshAcpSession) -> bool:
        """Re-apply the user's last selection when the runtime drifted.

        A resumed or restarted runtime may report a different current model
        than the one the user selected in this browser session. Re-applying
        before the prompt makes the next answer use the selected model instead
        of silently falling back to the runtime default.
        """
        selected = self._selected_model
        if not selected:
            return True
        if self._current_model(acp) == selected:
            return True
        try:
            await acp.set_config_option("model", selected)
        except Exception:  # noqa: BLE001 - fixed message, never echo internals
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": (
                        "The selected model could not be applied; the turn was "
                        "not started."
                    ),
                }
            )
            return False
        return True

    def _configuration_events(self) -> list[dict[str, Any]]:
        """Build the effective-configuration refresh for the shared runtime.

        The desired snapshot is re-read from settings every time so a saved
        change is reported as ``pending-next-runtime`` without hot-reconfiguring,
        restarting, or replacing the running runtime. A desired-settings read
        failure is surfaced on a dedicated non-fatal ``configuration-error``
        channel so it does not terminate an already-active turn, and the message
        is a fixed, actionable string that never echoes the exception or token.
        """
        runtime = self._runtime
        if runtime is None:
            return []
        events: list[dict[str, Any]] = []
        desired: Any = None
        try:
            desired = load_dsh_settings().budget
        except Exception:  # noqa: BLE001 - never echo a raw settings payload
            # A refresh failure is never fatal to a running turn, and it is not
            # the same channel as a startup ``config`` error (which the frontend
            # treats as fatal). Use a fixed message so no exception detail or
            # credential can leak.
            events.append(
                {
                    "type": "configuration-error",
                    "message": (
                        "AI Terminal provider settings could not be refreshed; "
                        "the current turn keeps running. Save the fix, then "
                        "start a new runtime to apply it."
                    ),
                }
            )
        try:
            report = runtime.configuration_report(desired=desired)
        except Exception:  # noqa: BLE001 - fall back to active-only report
            try:
                report = runtime.configuration_report()
            except Exception:  # noqa: BLE001 - configuration is best-effort
                return events
        events.insert(0, {"type": "configuration", "report": report})
        return events

    # -- ACP event adapters --------------------------------------------------

    def _on_acp_event(self, event: dict[str, Any]) -> None:
        """Sync ACP emit callback: track permissions and schedule websocket emit."""
        event_type = event.get("type")
        if event_type == "dsh/v1/session":
            runtime_id = event.get("runtimeId")
            previous_runtime = self.runtime_id
            if (
                isinstance(runtime_id, str)
                and runtime_id
                and previous_runtime is not None
                and runtime_id != previous_runtime
            ):
                # Same websocket, new runtime generation (e.g. resuming after a
                # failed turn). The client only retires the old runtime on a
                # connection event and rejects a session handshake from a
                # different runtime, so this must be emitted first or every
                # later event for the new generation is dropped.
                self._schedule_emit(
                    {
                        "type": "dsh/v1/connection",
                        "runtimeId": runtime_id,
                        "phase": "reconnecting",
                    }
                )
        if event_type == "dsh/v1/interaction.requested":
            request_id = event.get("requestId")
            if isinstance(request_id, str) and request_id:
                self._permission_scopes[request_id] = {
                    "sessionId": str(event.get("sessionId", "")),
                    "runtimeId": str(event.get("runtimeId", "")),
                }
        elif event_type in {
            "dsh/v1/interaction.resolved",
            "dsh/v1/interaction.cancelled",
        }:
            request_id = event.get("requestId")
            if isinstance(request_id, str):
                self._permission_scopes.pop(request_id, None)
        self._schedule_emit(event)

    def _schedule_emit(self, event: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        task = loop.create_task(self._emit_event(event))
        self._emit_tasks.add(task)
        task.add_done_callback(self._on_emit_task_done)

    async def _handle_notification(self, message: dict[str, Any]) -> None:
        if not isinstance(message, dict):
            return
        # Metadata updates are legal outside a run and may arrive after the
        # runtime applies a selection. Push the refreshed selector state to the
        # frontend even when no projector/run is active.
        params = message.get("params")
        update = params.get("update") if isinstance(params, dict) else None
        kind = update.get("sessionUpdate") if isinstance(update, dict) else None
        if kind in {"config_option_update", "available_commands_update"}:
            for event in self._metadata_events():
                await self._emit_event(event)
        projector = self._projector
        if projector is None:
            return
        for event in projector.project_notification(
            message.get("method"), message.get("params")
        ):
            await self._emit_product_event(event)

    async def _emit_product_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type in {"dsh/v1/text.snapshot", "dsh/v1/text.delta"}:
            message_id = str(event.get("messageId", ""))
            if event_type.endswith("snapshot"):
                text = str(event.get("text", ""))
            else:
                text = self._legacy_text.get(message_id, "") + str(
                    event.get("delta", "")
                )
            self._legacy_text[message_id] = text
            await self._emit_event(event)
            await self._emit_event(
                {"type": "text", "text": text, "messageId": message_id}
            )
            return
        if event_type in {"dsh/v1/thought.snapshot", "dsh/v1/thought.delta"}:
            message_id = str(event.get("messageId", ""))
            if event_type.endswith("snapshot"):
                text = str(event.get("text", ""))
            else:
                text = self._legacy_thought.get(message_id, "") + str(
                    event.get("delta", "")
                )
            self._legacy_thought[message_id] = text
            await self._emit_event(event)
            await self._emit_event(
                {
                    "type": "thinking",
                    "id": message_id,
                    "state": "started",
                    "text": text,
                    "messageId": message_id,
                }
            )
            return
        if event_type == "dsh/v1/usage":
            await self._emit_event(event)
            await self._emit_event(
                {
                    "type": "usage",
                    "used": event.get("used"),
                    "size": event.get("size"),
                }
            )
            return
        if event_type == "dsh/v1/config":
            await self._emit_event(event)
            parsed = self._read_model_options(event.get("configOptions"))
            if parsed is None:
                self._model_options = []
                self._model_current = None
            else:
                self._model_options, self._model_current = parsed
            current = (
                self._selected_model
                if self._selected_model is not None
                else self._model_current
            )
            await self._emit_event(
                {
                    "type": "models",
                    "models": list(self._model_options),
                    "current": current,
                }
            )
            return
        if event_type == "dsh/v1/commands":
            await self._emit_event(event)
            self._commands = self._read_commands(event.get("commands"))
            await self._emit_event(
                {"type": "commands", "commands": list(self._commands)}
            )
            return
        if event_type == "dsh/v1/activity":
            activity_id = str(event.get("activityId", ""))
            tool_name = event.get("toolName")
            if isinstance(tool_name, str) and tool_name:
                self._tool_names[activity_id] = tool_name
            await self._emit_event(event)
            phase = event.get("phase")
            if phase == "started":
                # The product event intentionally carries no raw payload; the
                # projector keeps the bounded tool input for this projection so
                # the execution record can show the actual command.
                projected_input = (
                    self._projector.tool_input(activity_id)
                    if self._projector is not None
                    else None
                )
                await self._emit_event(
                    {
                        "type": "tool_start",
                        "id": activity_id,
                        "name": self._tool_names.get(activity_id, ""),
                        "input": projected_input if projected_input is not None else {},
                        "startedAt": round(time.time() * 1000),
                    }
                )
            elif phase == "finished":
                # The product event only carries a 400-character summary; the
                # execution record needs the real result or long logs are cut
                # off mid-line. Fall back to the summary for older projectors.
                output = (
                    self._projector.tool_output(activity_id)
                    if self._projector is not None
                    else None
                )
                if output is None:
                    output = str(event.get("outputSummary") or "")
                await self._emit_event(
                    {
                        "type": "tool_end",
                        "id": activity_id,
                        "name": self._tool_names.get(activity_id, ""),
                        "output": output,
                        "isError": event.get("status") == "error",
                        "lineCount": _line_count(output),
                        "byteCount": len(output.encode("utf-8")),
                    }
                )
            return
        await self._emit_event(event)

    # -- prompt and cancel ---------------------------------------------------

    async def query(
        self,
        text: str,
        turn_id: str | None = None,
        cell_id: str | None = None,
    ) -> None:
        prompt = text.strip()
        if not prompt:
            return
        if self._running:
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": "The agent is already running a turn.",
                }
            )
            return

        had_session = self._acp is not None
        acp = await self._ensure_session()
        if acp is None:
            return
        if had_session:
            # Refresh the effective configuration for an already-running
            # session without restarting or replacing the shared runtime.
            for event in self._configuration_events():
                await self._emit_event(event)
        # Never let a prompt run on a stale model after the user selected one.
        if not await self._apply_selected_model(acp):
            return
        # Commands can be advertised after `session/new`; refresh the selector
        # metadata on every prompt so the Compact button becomes available even
        # when the notification precedes the first turn.
        for event in self._metadata_events():
            await self._emit_event(event)
        session_id = acp.session_id
        runtime_id = acp.runtime_id
        if not session_id or not runtime_id:
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": "Agent runtime did not report a session identity.",
                }
            )
            return

        self._running = True
        self._active_turn_id = turn_id
        self.active_cell_id = cell_id
        self.turn_events = []
        self.blocks = []
        self._last_turn_error = False
        run_id = turn_id or f"turn-{uuid.uuid4().hex}"
        projector = DshAcpEventProjector(session_id, runtime_id, run_id)
        self._projector = projector
        self._legacy_text = {}
        self._legacy_thought = {}
        self._tool_names = {}
        # Persisted with a detached turn so a reopened document can render the
        # real terminal reason instead of inferring one from status.
        terminal_reason = "failed"
        try:
            await self._emit_event({"type": "accepted", "sessionId": session_id})
            for event in projector.begin():
                await self._emit_product_event(event)
            result = await acp.prompt(prompt, run_id)
            terminal = projector.finish(result)
            for event in terminal:
                await self._emit_product_event(event)
            finished = terminal[0] if terminal else {}
            status = finished.get("status", "failed")
            terminal_reason = _terminal_reason(finished)
            self._last_turn_error = status != "completed"
            await self._emit_event(
                {
                    "type": "result",
                    "text": "",
                    "isError": self._last_turn_error,
                    "reason": terminal_reason,
                    "sessionId": session_id,
                }
            )
        except asyncio.CancelledError:
            terminal_reason = "cancelled"
            self._last_turn_error = True
            for event in projector.finish_error(None):
                await self._emit_product_event(event)
            raise
        except DshAcpSessionError as exc:
            terminal_reason = "failed"
            self._last_turn_error = True
            for event in projector.finish_error(exc):
                await self._emit_product_event(event)
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": self._safe_message(exc),
                }
            )
            await self._discard_session(acp)
        except Exception as exc:  # noqa: BLE001 - surface safely
            terminal_reason = "failed"
            self._last_turn_error = True
            for event in projector.finish_error(exc):
                await self._emit_product_event(event)
            await self._emit_event(
                {
                    "type": "error",
                    "code": "runtime",
                    "message": self._safe_message(exc),
                }
            )
            await self._discard_session(acp)
        finally:
            self._running = False
            # While a browser is attached it owns the file and saves the
            # terminal events itself. Writing the same document here changes
            # the file behind JupyterLab's contents hash, which makes the
            # browser's next save prompt "changed on disk". Only a detached
            # session writes; ``save_detached_turn`` still refuses to replace a
            # newer/different turn id and merges terminal evidence.
            if self.workspace_file and self.is_detached():
                try:
                    from .detached_document import save_detached_turn

                    save_detached_turn(
                        self.workspace_file,
                        cell_id=self.active_cell_id,
                        turn_id=self._active_turn_id,
                        blocks=self.blocks,
                        status="error" if self._last_turn_error else "done",
                        reason=terminal_reason,
                    )
                except Exception:
                    pass
            self._active_turn_id = None
            self.active_cell_id = None
            self._projector = None
            self._legacy_text = {}
            self._legacy_thought = {}
            self._tool_names = {}

    async def interrupt(self) -> None:
        """Stop the running turn and always leave the browser with a settlement."""
        acp = self._acp
        if acp is None:
            # Nothing is attached to cancel here, but the browser may still show
            # a running cell. Settle it instead of returning silently.
            await self._settle_interrupt()
            return
        try:
            cancelled = bool(await acp.cancel())
        except Exception as exc:  # noqa: BLE001 - transport errors must reach user
            message = self._safe_message(exc)
            if "not running" in message:
                await self._settle_interrupt()
                return
            await self._emit_event(
                {"type": "error", "code": "runtime", "message": message}
            )
            return
        if not cancelled:
            await self._settle_interrupt()

    async def _settle_interrupt(self) -> None:
        """Close a turn the runtime no longer owns so the UI can clear its cell.

        A relayed ``session/cancel`` has no acknowledgement of its own. When the
        ACP session has no prompt in flight there is nothing to cancel and no
        runtime event will follow, so the browser would keep rendering a running
        cell forever. This synthetic event only settles the view; it never
        claims the runtime stopped something it did not own.
        """
        await self._emit_event({"type": "interrupt_settled"})
        self._running = False
        self._active_turn_id = None
        self.active_cell_id = None

    async def resolve_permission(
        self,
        request_id: str,
        decision: str,
        scope: dict[str, str] | None = None,
    ) -> bool:
        """Route a pending approval to the ACP session. Never approves by default."""
        acp = self._acp
        if acp is None:
            raise DshAcpSessionError("ACP session is not running")
        resolved_scope = scope or self._permission_scopes.get(request_id)
        if resolved_scope is None:
            raise DshAcpSessionError(
                f"no pending permission request {request_id!r}"
            )
        return await acp.resolve_permission(request_id, decision, resolved_scope)

    async def close(self) -> None:
        self._closed = True
        acp = self._acp
        self._acp = None
        if acp is not None:
            await acp.close()
        for task in list(self._emit_tasks):
            task.cancel()
        self._emit_tasks.clear()

    # -- helpers -------------------------------------------------------------

    def _safe_message(self, exc: BaseException) -> str:
        message = str(exc).strip() or type(exc).__name__
        if self._token:
            message = message.replace(self._token, "[redacted]")
        return message

    async def _close_quietly(self, acp: DshAcpSession) -> None:
        try:
            await acp.close()
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass

    async def _discard_session(self, acp: DshAcpSession) -> None:
        if self._acp is acp:
            self._acp = None
        session_id = acp.session_id
        if session_id:
            # Preserve the durable identity across a failed turn. The next
            # turn must resume this session on a fresh runtime; silently
            # opening a new session would be rejected by the browser (which
            # refuses session/runtime changes) and would orphan approvals.
            self._resume_session_id = session_id
            self._resume_requested = True
        await self._close_quietly(acp)
        if not session_id:
            # Nothing durable survived this runtime: say so explicitly instead
            # of letting the next turn open a new session unannounced.
            await self._emit_event(
                {
                    "type": "error",
                    "code": "resume",
                    "message": (
                        "Agent context could not be preserved; start a new "
                        "context before continuing."
                    ),
                }
            )

    def _on_emit_task_done(self, task: asyncio.Task[None]) -> None:
        self._emit_tasks.discard(task)
        if not task.cancelled():
            task.exception()  # consume so a dead websocket never leaks a warning

    async def _emit_event(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type", ""))
        if (
            self._active_turn_id
            and event_type != "ready"
            and not event_type.startswith("dsh/")
        ):
            event = {**event, "turnId": self._active_turn_id}
            if self.active_cell_id and "cellId" not in event:
                event["cellId"] = self.active_cell_id
        if self._running:
            self.turn_events.append(event)
            self.blocks = _apply_server_event(self.blocks, event)
        # Every attached browser receives the event. Sockets that closed are
        # detached by the handler; their emit returns early on a dead socket.
        for sink in [self.emit, *self._emit_sinks]:
            if sink is None:
                continue
            try:
                outcome = sink(event)
                if outcome is not None and inspect.isawaitable(outcome):
                    await outcome
            except Exception:
                continue


def dsh_storage_root() -> Path:
    """Server-owned private ACP storage root; clients cannot choose it."""
    override = os.environ.get("JUPYTER_DATA_DIR")
    if override:
        base = Path(override).expanduser()
    else:
        base = Path(jupyter_data_dir())
    if not base.is_absolute():
        base = Path(os.path.abspath(base))
    return base / "aiterminal" / "dsh"


def claude_home_dir() -> str:
    override = os.environ.get("AITERMINAL_CLAUDE_HOME")
    if override:
        return override
    return str(Path(jupyter_config_dir()) / "jupyter-aiterminal" / "claude-home")


def resolve_cli_path() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    for directory in CLI_PATH_PREFIX:
        candidate = os.path.join(directory, "claude")
        if os.path.isfile(candidate):
            return candidate
    return None


def sdk_environment(config: dict[str, str]) -> dict[str, str]:
    env = {**os.environ, **config}
    for key in STRIP_INHERITED_ENV:
        env.pop(key, None)
    env["IS_SANDBOX"] = "1"
    env["CLAUDE_CODE_DISABLE_TERMINAL_TITLE"] = "1"
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    home = claude_home_dir()
    os.makedirs(home, exist_ok=True)
    env["CLAUDE_CONFIG_DIR"] = home
    path_parts = [part for part in env.get("PATH", "").split(":") if part]
    for extra in reversed(CLI_PATH_PREFIX):
        if extra not in path_parts:
            path_parts.insert(0, extra)
    env["PATH"] = ":".join(path_parts)
    return env


def sdk_client_kwargs(
    config: dict[str, str],
    cwd: str,
    pre_tool_use,
    stderr_lines: list[str] | None = None,
    *,
    session_id: str | None = None,
    resume: str | None = None,
) -> dict[str, Any]:
    """Legacy unused helper. Production connect does not build Claude options."""
    kwargs: dict[str, Any] = {
        "allowed_tools": ALLOWED_TOOLS,
        "system_prompt": {
            "type": "preset",
            "preset": "claude_code",
            "append": SYSTEM_PROMPT_APPEND,
        },
        "permission_mode": "bypassPermissions",
        "cwd": cwd,
        "model": config["ANTHROPIC_MODEL"],
        "env": sdk_environment(config),
        # Ignore ~/.claude/settings.json so Jupyter Settings are the only source.
        "setting_sources": [],
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [pre_tool_use]}
            ]
        },
    }
    if resume:
        kwargs["resume"] = resume
    elif session_id:
        kwargs["session_id"] = session_id
    cli_path = resolve_cli_path()
    if cli_path:
        kwargs["cli_path"] = cli_path
    if stderr_lines is not None:
        kwargs["stderr"] = stderr_lines.append
    return kwargs


def format_sdk_error(
    exc: BaseException, extra_stderr: list[str] | None = None
) -> str:
    parts = [str(exc).strip()]
    for attr in ("stderr", "stdout"):
        value = getattr(exc, attr, None)
        if value:
            text = str(value).strip()
            if text and text not in parts:
                parts.append(text)
    if extra_stderr:
        joined = "\n".join(line.strip() for line in extra_stderr if line.strip())
        if joined and joined not in parts:
            parts.append(joined)
    cause = exc.__cause__ or exc.__context__
    if cause:
        nested = format_sdk_error(cause)
        if nested and nested not in parts:
            parts.append(nested)
    return "\n".join(part for part in parts if part) or type(exc).__name__


def _build_options(**kwargs):
    env = kwargs.get("env") or {}
    optional = (
        "extra_args",
        "setting_sources",
        "system_prompt",
        "cli_path",
        "hooks",
        "stderr",
        "env",
    )
    while True:
        try:
            return ClaudeAgentOptions(**kwargs)
        except TypeError:
            dropped = False
            for key in optional:
                if key not in kwargs:
                    continue
                if key == "env":
                    for env_key in (
                        "ANTHROPIC_BASE_URL",
                        "ANTHROPIC_API_KEY",
                        "ANTHROPIC_MODEL",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL",
                        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                        "CLAUDE_CODE_SUBAGENT_MODEL",
                        "CLAUDE_CONFIG_DIR",
                        "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
                        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                        "IS_SANDBOX",
                        "PATH",
                    ):
                        value = env.get(env_key)
                        if value:
                            os.environ[env_key] = str(value)
                kwargs.pop(key)
                dropped = True
                break
            if not dropped:
                raise


async def _run_install(argv: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await proc.communicate()
    text = output.decode("utf-8", errors="replace")
    if proc.returncode:
        raise RuntimeError(text or f"install failed with code {proc.returncode}")
    return text


def events_from_message(
    message: Any,
    turn_id: str | None = None,
    tool_started_at: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    name = type(message).__name__
    content = getattr(message, "content", None)
    message_id = (
        getattr(message, "message_id", None)
        or getattr(message, "uuid", None)
        or f"{name}:{id(message):x}"
    )
    starts = tool_started_at if tool_started_at is not None else {}
    if isinstance(content, str) and content.strip():
        events.append(
            {
                "type": "text",
                "text": content,
                "messageId": str(message_id),
            }
        )
    for index, block in enumerate(content if isinstance(content, list) else []):
        events.extend(
            _events_from_block(
                block,
                message_id=str(message_id),
                block_index=index,
                tool_started_at=starts,
            )
        )
    result_text = getattr(message, "result", None)
    if name == "ResultMessage" or result_text is not None:
        is_error = bool(getattr(message, "is_error", False))
        text = result_text if isinstance(result_text, str) else ""
        events.append(
            {
                "type": "result",
                "text": text,
                "isError": is_error,
                "durationMs": _optional_int(message, "duration_ms"),
                "apiDurationMs": _optional_int(message, "duration_api_ms"),
                "numTurns": _optional_int(message, "num_turns"),
                "costUsd": _optional_number(message, "total_cost_usd"),
                "usage": _optional_mapping(message, "usage"),
                "errors": _optional_string_list(message, "errors"),
                "permissionDenials": _optional_list(
                    message, "permission_denials"
                ),
                **(
                    {"sessionId": session_id}
                    if (
                        session_id := normalize_session_id(
                            getattr(message, "session_id", None)
                        )
                    )
                    else {}
                ),
            }
        )
    if turn_id:
        return [{**event, "turnId": turn_id} for event in events]
    return events


def _events_from_block(
    block: Any,
    *,
    message_id: str,
    block_index: int,
    tool_started_at: dict[str, float],
) -> list[dict[str, Any]]:
    text = getattr(block, "text", None)
    thinking = getattr(block, "thinking", None)
    block_name = getattr(block, "name", None)
    tool_input = getattr(block, "input", None)
    tool_use_id = getattr(block, "id", None) or getattr(block, "tool_use_id", None)
    if block_name and tool_input is not None:
        tool_id = str(tool_use_id or f"{message_id}:{block_index}")
        tool_started_at[tool_id] = time.perf_counter()
        return [
            {
                "type": "tool_start",
                "id": tool_id,
                "name": str(block_name),
                "input": tool_input,
                "startedAt": round(time.time() * 1000),
            }
        ]
    content = getattr(block, "content", None)
    if tool_use_id and content is not None and block_name is None:
        output = content if isinstance(content, str) else json.dumps(content)
        tool_id = str(tool_use_id)
        started = tool_started_at.pop(tool_id, None)
        return [
            {
                "type": "tool_end",
                "id": tool_id,
                "name": str(getattr(block, "name", "") or ""),
                "output": output,
                "isError": bool(getattr(block, "is_error", False)),
                "lineCount": _line_count(output),
                "byteCount": len(output.encode("utf-8")),
                **(
                    {}
                    if started is None
                    else {"durationMs": round((time.perf_counter() - started) * 1000)}
                ),
            }
        ]
    if isinstance(text, str) and text:
        return [{"type": "text", "text": text, "messageId": message_id}]
    if isinstance(thinking, str):
        return [
            {
                "type": "thinking",
                "id": f"{message_id}:{block_index}",
                "state": "finished",
            }
        ]
    return []


def _optional_int(message: Any, attribute: str) -> int | None:
    value = getattr(message, attribute, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _optional_number(message: Any, attribute: str) -> float | None:
    value = getattr(message, attribute, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _optional_mapping(message: Any, attribute: str) -> dict[str, Any] | None:
    value = getattr(message, attribute, None)
    return value if isinstance(value, dict) else None


def _optional_string_list(message: Any, attribute: str) -> list[str] | None:
    value = getattr(message, attribute, None)
    if not isinstance(value, list):
        return None
    return [item for item in value if isinstance(item, str)]


def _optional_list(message: Any, attribute: str) -> list[Any] | None:
    value = getattr(message, attribute, None)
    return value if isinstance(value, list) else None


def _line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (1 if not text.endswith("\n") else 0)
