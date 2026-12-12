# =============================================================================
# PH Agent Hub — Remote Workspace Approval Gate (Issue #694)
# =============================================================================
# This module is the hub half of the destructive-command governance:
#
#   * the helper is the policy authority and refuses a destructive command
#     with a structured ``approval_required`` error before executing it;
#   * the gate wraps the workspace MCP FunctionTools, catches that error,
#     persists a ``chat_run_approvals`` row and raises MAF's
#     ``UserInputRequiredException`` so the model loop ends with a visible
#     ``function_approval_request``;
#   * the runner turns that pause into the ``chat_approval_required`` SSE
#     event and a ``paused`` run;
#   * after the user approves, ``prepare_resume`` executes exactly the stored
#     command with the hub-minted token and builds the fabricated
#     function_call/function_result pair the model continues from.
#
# Every workspace command invocation (exec/run_start/write_file) is audited by
# this gate — exactly one row per invocation.  A command that pauses is audited
# only at its later terminal decision (approved/denied/cancelled/expired), so
# the "exactly one row" invariant holds.
# =============================================================================

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from agent_framework import Content, UserInputRequiredException
from agent_framework.exceptions import ToolExecutionException

from ..core.config import settings
from ..services import workspace_approvals, workspace_audit

logger = logging.getLogger(__name__)

#: MCP FunctionTools that need the gate.  Other workspace tools are read-only
#: or state-only.
GATED_REMOTE_TOOLS = frozenset({"exec", "run_start", "write_file"})
EXEC_TOOLS = frozenset({"exec", "run_start"})

_APPROVAL_STATE_KEY = "phub_approval_id"

_EXEC_HEADER_RE = re.compile(
    r"\[exit_code=(-?\d+) cwd=(.*?) duration_ms=(\d+)"
    r"(?: output_bytes=(\d+) truncated=(\w+))?\]"
)
_RUN_START_HEADER_RE = re.compile(
    r"\[started handle=(\S+) pid=(\d+) pgid=(\d+)\]"
)
_WRITE_HEADER_RE = re.compile(r"\[wrote (\d+) bytes to (.*?) mode=([0-7]+)\]")


# ---------------------------------------------------------------------------
# Per-run context (visible to tool tasks through a ContextVar)
# ---------------------------------------------------------------------------


@dataclass
class WorkspaceRunContext:
    run_id: str | None
    session_id: str
    user_id: str
    tenant_id: str
    is_temporary: bool
    user_message: str
    pending: dict[str, Any] | None = None
    pauses_allowed: bool = True
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_current_context: contextvars.ContextVar[WorkspaceRunContext | None] = (
    contextvars.ContextVar("workspace_run_context", default=None)
)


def set_run_context(
    *,
    run_id: str | None,
    session_id: str,
    user_id: str,
    tenant_id: str,
    is_temporary: bool,
    user_message: str,
) -> contextvars.Token:
    context = WorkspaceRunContext(
        run_id=run_id,
        session_id=str(session_id),
        user_id=str(user_id or ""),
        tenant_id=str(tenant_id or ""),
        is_temporary=bool(is_temporary),
        user_message=str(user_message or ""),
    )
    return _current_context.set(context)


def reset_run_context(token: contextvars.Token) -> None:
    try:
        _current_context.reset(token)
    except (ValueError, RuntimeError):
        # A reset in a different context is harmless for a finished run.
        pass


def current_context() -> WorkspaceRunContext | None:
    return _current_context.get()


def pop_pending() -> dict[str, Any] | None:
    """Take (and clear) the pending approval, if the gate created one."""

    context = current_context()
    if context is None or context.pending is None:
        return None
    pending = context.pending
    context.pending = None
    return pending


# ---------------------------------------------------------------------------
# Argument/result helpers
# ---------------------------------------------------------------------------


def redact_tool_arguments(tool_name: str, arguments: Any) -> Any:
    """Replace workspace environment VALUES with ``***`` in display payloads.

    The exact values remain only in the encrypted approval row.  Applied to
    emitted/persisted ``tool_start`` events so a secret placed in ``env`` never
    lands in a message row or the UI.
    """

    if not str(tool_name or "").startswith("workspace_"):
        return arguments
    if not isinstance(arguments, dict):
        return arguments
    env = arguments.get("env")
    if not isinstance(env, dict):
        return arguments
    redacted = dict(arguments)
    redacted["env"] = {str(key): "***" for key in env}
    return redacted


def _display_arguments(args: dict[str, Any]) -> dict[str, Any]:
    display = dict(args)
    env = display.get("env")
    if isinstance(env, dict):
        display["env"] = {str(key): "***" for key in env}
    return {key: value for key, value in display.items() if value is not None}


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts = []
        for item in result:
            if isinstance(item, Content):
                if item.type == "text":
                    parts.append(item.text or "")
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    return str(result)


def _parse_helper_error(exc: BaseException) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    text = str(exc)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    error = parsed.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if not isinstance(code, str):
        return None
    data = error.get("data")
    return code, error, data if isinstance(data, dict) else {}


def _connection_meta(mcp_tool: Any) -> dict[str, Any]:
    meta = getattr(mcp_tool, "_phub_workspace_meta", None)
    if isinstance(meta, dict) and meta.get("id"):
        return meta
    connection_id = getattr(mcp_tool, "_phub_workspace_connection_id", None)
    return {"id": connection_id, "name": getattr(mcp_tool, "name", None)}


def _remote_tool_name(function_tool: Any) -> str:
    properties = getattr(function_tool, "additional_properties", None) or {}
    remote = properties.get("_mcp_remote_name")
    if isinstance(remote, str) and remote:
        return remote
    name = str(getattr(function_tool, "name", "") or "")
    return name[len("workspace_"):] if name.startswith("workspace_") else name


def _header_metadata(remote_tool: str, text: str) -> dict[str, Any]:
    if remote_tool == "exec":
        match = _EXEC_HEADER_RE.search(text)
        if match:
            return {
                "exit_code": int(match.group(1)),
                "duration_ms": int(match.group(3)),
                "output_bytes": int(match.group(4)) if match.group(4) is not None else None,
                "truncated": (match.group(5) or "").lower() == "true",
            }
    elif remote_tool == "run_start":
        match = _RUN_START_HEADER_RE.search(text)
        if match:
            return {"handle": match.group(1)}
    elif remote_tool == "write_file":
        match = _WRITE_HEADER_RE.search(text)
        if match:
            return {
                "bytes_written": int(match.group(1)),
                "path": match.group(2),
                "mode": match.group(3),
            }
    return {}


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


def install_workspace_gate(mcp_tool: Any) -> int:
    """Wrap the gated workspace FunctionTools after ``connect()``.

    Returns the number of tools wrapped.  The output-cap wrapper is installed
    afterwards by the runner (gate inside, cap outside).
    """

    wrapped = 0
    connection = _connection_meta(mcp_tool)
    for function_tool in list(getattr(mcp_tool, "_functions", None) or []):
        remote_tool = _remote_tool_name(function_tool)
        if remote_tool not in GATED_REMOTE_TOOLS:
            continue
        if getattr(function_tool, "_phub_workspace_gate", False):
            continue
        original = getattr(function_tool, "func", None)
        if not callable(original):
            continue

        async def gated(
            *args: Any,
            _original: Any = original,
            _function_tool: Any = function_tool,
            _remote_tool: str = remote_tool,
            _connection: dict[str, Any] = connection,
            **kwargs: Any,
        ) -> Any:
            return await _invoke(
                original=_original,
                function_tool=_function_tool,
                connection=_connection,
                remote_tool=_remote_tool,
                args=args,
                kwargs=kwargs,
            )

        gated.__name__ = getattr(original, "__name__", "workspace_tool")
        gated.__doc__ = getattr(original, "__doc__", None)
        gated.__module__ = getattr(original, "__module__", __name__)
        gated.__qualname__ = getattr(original, "__qualname__", gated.__name__)
        function_tool.func = gated
        function_tool._phub_workspace_gate = True
        wrapped += 1

    if wrapped:
        logger.info(
            "Installed workspace approval gate on %d tool(s) for connection %s",
            wrapped,
            _connection_meta(mcp_tool).get("id"),
        )
    return wrapped


# ---------------------------------------------------------------------------
# Invocation
# ---------------------------------------------------------------------------


def _context_for_audit(context: WorkspaceRunContext | None, connection: dict[str, Any]) -> dict[str, Any]:
    """Connection identity for the audit payload."""

    return {
        "id": connection.get("id"),
        "name": connection.get("name"),
        "host": connection.get("host"),
        "root_path": connection.get("root_path"),
    }


async def _audit_failure(
    *,
    context: WorkspaceRunContext | None,
    connection: dict[str, Any],
    remote_tool: str,
    arguments: dict[str, Any],
    error_code: str,
    result: str = "failed",
    cancelled: bool = False,
) -> None:
    if context is None:
        return
    if remote_tool == "write_file":
        content = str(arguments.get("content") or "")
        await workspace_audit.record_write(
            actor_user_id=context.user_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=context.run_id,
            connection=_context_for_audit(context, connection),
            path=arguments.get("path") or None,
            bytes_written=len(content.encode("utf-8")),
            mode=arguments.get("mode") or None,
            sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            result=result,
            error_code=error_code,
        )
        return
    await workspace_audit.record_command(
        actor_user_id=context.user_id,
        tenant_id=context.tenant_id,
        session_id=context.session_id,
        run_id=context.run_id,
        connection=_context_for_audit(context, connection),
        tool_name=f"workspace_{remote_tool}",
        remote_tool=remote_tool,
        command=arguments.get("command"),
        cwd=arguments.get("cwd"),
        result=result,
        error_code=error_code,
        cancelled=cancelled,
    )


async def _create_pending(
    *,
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    function_tool: Any,
    remote_tool: str,
    arguments: dict[str, Any],
    error_data: dict[str, Any],
    request_id: str,
    tool_call_id: str,
) -> dict[str, Any]:
    findings = error_data.get("findings")
    policy = findings if isinstance(findings, list) else []
    command_hash = error_data.get("command_hash")
    if not isinstance(command_hash, str) or not re.match(r"^[0-9a-f]{64}$", command_hash):
        raise ValueError("approval_required without a valid command hash")
    env = arguments.get("env")
    env_keys = sorted(str(key) for key in env.keys()) if isinstance(env, dict) else []
    command = str(arguments.get("command") or "")
    cwd = arguments.get("cwd")
    exact_arguments = {
        "command": command,
        "cwd": str(cwd) if cwd else "",
        "env": {str(key): str(value) for key, value in env.items()}
        if isinstance(env, dict)
        else {},
        "timeout_seconds": int(arguments.get("timeout_seconds") or 0),
    }

    from ..db.base import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        approval = await workspace_approvals.create_pending(
            db,
            request_id=request_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=str(context.run_id),
            user_id=context.user_id,
            connection=connection,
            tool_name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
            remote_tool=remote_tool,
            tool_call_id=tool_call_id,
            arguments=exact_arguments,
            command=command,
            cwd=str(cwd) if cwd else None,
            command_hash=command_hash,
            policy=policy,
            env_keys=env_keys,
            context_excerpt=context.user_message[:4000],
        )
    return workspace_approvals.display_payload(approval)


async def _invoke(
    *,
    original: Any,
    function_tool: Any,
    connection: dict[str, Any],
    remote_tool: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    context = current_context()
    call_context = kwargs.get("ctx")
    arguments = dict(getattr(call_context, "arguments", None) or {})
    # Never let a model-supplied approval token reach the helper.
    arguments.pop("approval_token", None)
    kwargs.pop("approval_token", None)

    # The original MCP callable is invoked with the unmodified kwargs; the
    # validated arguments are already there and ctx is passed through.
    async def _call():
        return await original(*args, **kwargs)

    if remote_tool not in EXEC_TOOLS and remote_tool != "write_file":
        return await _call()

    started = time.monotonic()
    try:
        result = await _call()
    except asyncio.CancelledError:
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="cancelled",
            result="cancelled",
            cancelled=True,
        )
        raise
    except ToolExecutionException as exc:
        parsed = _parse_helper_error(exc)
        if parsed is not None and parsed[0] == "approval_required":
            logger.info(
                "Helper requires approval (session=%s run=%s tool=%s)",
                (context.session_id if context else "?"),
                (context.run_id if context else None),
                remote_tool,
            )
            if context is None or not context.run_id or context.is_temporary or not context.pauses_allowed:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_unavailable",
                    result="unavailable",
                )
                logger.warning(
                    "Refusing destructive workspace command without a pausable "
                    "run context (session=%s run=%s tool=%s)",
                    (context.session_id if context else "?"),
                    (context.run_id if context else None),
                    remote_tool,
                )
                return (
                    "Error: approval_unavailable - the workspace command was "
                    "refused because this run cannot pause for approval."
                )
            if not context.user_id:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_unavailable",
                    result="unavailable",
                )
                return (
                    "Error: approval_unavailable - the workspace command was "
                    "refused because the run has no audit actor."
                )

            request_id = str(uuid.uuid4())
            tool_call_id = "phub" + request_id.replace("-", "")
            try:
                async with context.lock:
                    if context.pending is not None:
                        await _audit_failure(
                            context=context,
                            connection=connection,
                            remote_tool=remote_tool,
                            arguments=arguments,
                            error_code="approval_batch_unsupported",
                            result="unavailable",
                        )
                        logger.warning(
                            "Refusing a second destructive workspace command in "
                            "one batch (session=%s run=%s)",
                            context.session_id,
                            context.run_id,
                        )
                        return (
                            "Error: approval_batch_unsupported - only one "
                            "approval-gated command may run per tool batch."
                        )
                    display = await _create_pending(
                        context=context,
                        connection=connection,
                        function_tool=function_tool,
                        remote_tool=remote_tool,
                        arguments=arguments,
                        error_data=parsed[2],
                        request_id=request_id,
                        tool_call_id=tool_call_id,
                    )
                    context.pending = {**display, "tool_call_id": tool_call_id}
            except ValueError:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_state_invalid",
                    result="failed",
                )
                logger.warning(
                    "Workspace approval request rejected (session=%s run=%s tool=%s)",
                    context.session_id,
                    context.run_id,
                    remote_tool,
                )
                return (
                    "Error: approval_state_invalid - the command was not executed "
                    "because its approval request was invalid."
                )
            except Exception:
                # The approval row is the durable proof the user can decide
                # on.  Never turn a persistence failure into a silent generic
                # "Function failed": audit it and tell the model explicitly.
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_state_error",
                    result="failed",
                )
                logger.exception(
                    "Failed to persist workspace approval request "
                    "(session=%s run=%s tool=%s)",
                    context.session_id,
                    context.run_id,
                    remote_tool,
                )
                return (
                    "Error: approval_state_error - the command was not executed "
                    "because its approval request could not be saved."
                )

            function_call = Content.from_function_call(
                call_id=tool_call_id,
                name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
                arguments=_display_arguments(arguments),
            )
            approval_content = Content.from_function_approval_request(
                id=request_id,
                function_call=function_call,
                additional_properties={_APPROVAL_STATE_KEY: request_id},
            )
            raise UserInputRequiredException(
                [approval_content],
                message="The command requires user approval before it can run.",
            ) from exc

        code = parsed[0] if parsed is not None else "tool_error"
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code=code,
            result="cancelled" if code == "cancelled" else "failed",
            cancelled=code == "cancelled",
        )
        raise
    except Exception as exc:  # noqa: BLE001 - audit then preserve the error
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code=type(exc).__name__,
            result="failed",
        )
        raise

    text = _result_text(result)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if remote_tool == "write_file":
        if context is not None:
            content = str(arguments.get("content") or "")
            await workspace_audit.record_write(
                actor_user_id=context.user_id,
                tenant_id=context.tenant_id,
                session_id=context.session_id,
                run_id=context.run_id,
                connection=_context_for_audit(context, connection),
                path=arguments.get("path") or None,
                bytes_written=len(content.encode("utf-8")),
                mode=arguments.get("mode") or None,
                sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                result="executed",
            )
        return result

    metadata = _header_metadata(remote_tool, text)
    if context is not None:
        await workspace_audit.record_command(
            actor_user_id=context.user_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=context.run_id,
            connection=_context_for_audit(context, connection),
            tool_name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
            remote_tool=remote_tool,
            command=arguments.get("command"),
            cwd=arguments.get("cwd"),
            result="started" if remote_tool == "run_start" else "executed",
            exit_code=metadata.get("exit_code"),
            duration_ms=metadata.get("duration_ms", elapsed_ms),
            output_bytes=metadata.get("output_bytes"),
            truncated=bool(metadata.get("truncated")),
        )
    return result


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


def _resume_instruction(grant: dict[str, Any], outcome: str) -> str:
    excerpt = (grant.get("context_excerpt") or "").strip()
    command = grant.get("command") or ""
    remote_tool = grant.get("remote_tool") or "exec"
    prefix = (
        f"Original user request (excerpt):\n{excerpt}\n\n"
        if excerpt
        else ""
    )
    if outcome == "executed":
        return (
            f"{prefix}The user approved the pending `{remote_tool}` command and it "
            f"has already been executed:\n\n{command}\n\n"
            "Use the tool result below to continue the task. Do not repeat the "
            "command; it already ran."
        )
    return (
        f"{prefix}The user approved the pending `{remote_tool}` command, but it "
        f"could not be executed:\n\n{command}\n\n"
        "Explain the failure to the user. Do not retry the command without a new "
        "approval."
    )


async def prepare_resume(
    grant: dict[str, Any],
    *,
    active_tool_callables: list,
    cap_chars: int,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Execute the approved command once and build the resume messages/events.

    Returns ``(messages, events)``.  Never raises for a command failure: the
    model receives the named error as a tool result so it can explain it.
    """

    from agent_framework import Message

    from ..db.base import AsyncSessionLocal

    connection = grant.get("connection") or {}
    connection_id = connection.get("id")
    remote_tool = grant.get("remote_tool") or "exec"
    tool_name = grant.get("tool_name") or f"workspace_{remote_tool}"
    tool_call_id = grant.get("tool_call_id") or "phubresume"
    arguments = dict(grant.get("arguments") or {})
    token = grant.get("token") or ""
    approved_by = grant.get("approved_by") or {}
    display_args = _display_arguments(arguments)

    mcp_tool = None
    for candidate in active_tool_callables or []:
        if getattr(candidate, "_phub_workspace_connection_id", None) == connection_id:
            mcp_tool = candidate
            break

    result_text = ""
    outcome = "failed"
    error_code: str | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    output_bytes: int | None = None
    truncated = False
    started = time.monotonic()

    if mcp_tool is None:
        error_code = "workspace_unavailable"
        result_text = (
            "Error: the workspace connection is no longer available; the "
            "approved command was not executed."
        )
    else:
        try:
            call_args = {**arguments, "approval_token": token}
            raw = await mcp_tool.call_tool(remote_tool, **call_args)
            result_text = _result_text(raw)
            elapsed = int((time.monotonic() - started) * 1000)
            metadata = _header_metadata(remote_tool, result_text)
            exit_code = metadata.get("exit_code")
            duration_ms = metadata.get("duration_ms", elapsed)
            output_bytes = metadata.get("output_bytes")
            truncated = bool(metadata.get("truncated"))
            outcome = "executed"
        except ToolExecutionException as exc:
            parsed = _parse_helper_error(exc)
            code = parsed[0] if parsed is not None else "tool_error"
            error_code = code
            text = str(exc)
            result_text = f"Error: the approved command was not executed ({code})."
            if text and text != result_text:
                result_text = f"{result_text}\n{text}"
        except Exception as exc:  # noqa: BLE001 - resume must continue
            error_code = type(exc).__name__
            result_text = (
                "Error: the approved command could not be executed "
                f"({error_code})."
            )
            logger.warning(
                "Approved workspace command failed on resume (request=%s)",
                grant.get("request_id"),
                exc_info=True,
            )

    # Cap what enters the model context; never cap the audit.
    try:
        from .runner import _normalise_tool_result

        result_text = _normalise_tool_result(result_text, max_chars=max(cap_chars, 1000))
    except Exception:  # pragma: no cover - defensive
        pass

    audit_result = outcome if outcome == "executed" else "failed"
    if audit_result == "executed" and remote_tool == "run_start":
        audit_result = "started"
    if audit_result not in ("executed", "started") and str(error_code or "").startswith(
        "approval_token_"
    ):
        audit_result = "token_rejected"

    async with AsyncSessionLocal() as db:
        await workspace_audit.record_command(
            actor_user_id=approved_by.get("user_id"),
            tenant_id=grant.get("tenant_id"),
            session_id=grant.get("session_id"),
            run_id=grant.get("resume_run_id"),
            connection=connection,
            tool_name=tool_name,
            remote_tool=remote_tool,
            command=grant.get("command"),
            cwd=grant.get("cwd"),
            result=audit_result,
            exit_code=exit_code,
            duration_ms=duration_ms,
            output_bytes=output_bytes,
            truncated=truncated,
            error_code=error_code,
            approved_by_user_id=approved_by.get("user_id"),
            approved_by_email=approved_by.get("email"),
            approved_by_name=approved_by.get("name"),
            approval_id=grant.get("request_id"),
            token_id=grant.get("token_id"),
        )
        if outcome == "executed":
            await workspace_approvals.mark_consumed(
                db, request_id=grant.get("request_id")
            )
        else:
            await workspace_approvals.mark_failed(
                db,
                request_id=grant.get("request_id"),
                error_code=error_code or "resume_failed",
            )

    instruction = _resume_instruction(
        grant, "executed" if outcome == "executed" else "failed"
    )
    messages = [
        Message("user", [instruction]),
        Message(
            "assistant",
            [
                Content.from_function_call(
                    call_id=tool_call_id,
                    name=tool_name,
                    arguments=display_args,
                )
            ],
        ),
        Message(
            "tool",
            [
                Content.from_function_result(
                    call_id=tool_call_id,
                    result=result_text,
                )
            ],
        ),
    ]
    events = [
        {
            "event": "tool_start",
            "data": json.dumps(
                {
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "arguments": display_args,
                }
            ),
        },
        {
            "event": "tool_result",
            "data": json.dumps(
                {
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "success": outcome == "executed",
                    "result_summary": (
                        "Command executed." if outcome == "executed" else "Command failed."
                    ),
                    "output": result_text,
                }
            ),
        },
    ]
    return messages, events
