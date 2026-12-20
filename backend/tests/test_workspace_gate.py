"""Unit tests for the remote-workspace approval gate (Issue #694)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_framework import Content, UserInputRequiredException
from agent_framework.exceptions import ToolExecutionException

from src.agents import workspace_gate

pytestmark = [pytest.mark.unit]


def _mcp_tool(*functions):
    return SimpleNamespace(
        name="workspace_conn-1",
        _phub_workspace_connection_id="conn-1",
        _phub_workspace_meta={
            "id": "conn-1",
            "name": "Dev box",
            "host": "dev.example.com",
            "root_path": "/srv/app",
        },
        _functions=list(functions),
    )


def _fn(remote="exec", func=None):
    return SimpleNamespace(
        name=f"workspace_{remote}",
        additional_properties={"_mcp_remote_name": remote},
        func=func,
    )


def _ctx(arguments):
    return SimpleNamespace(arguments=arguments)


def _approval_error(command="rm -rf x", hash_="a" * 64, findings=None):
    return ToolExecutionException(
        json.dumps(
            {
                "error": {
                    "code": "approval_required",
                    "message": "user approval is required",
                    "data": {
                        "policy_version": "destructive_shell/v1",
                        "findings": findings or [{"rule": "rm", "match": "rm"}],
                        "command_hash": hash_,
                        "env_keys": [],
                        "tool": "exec",
                    },
                }
            }
        )
    )


def test_redact_tool_arguments_replaces_env_values():
    args = {"command": "make", "env": {"SECRET": "hunter2"}}
    redacted = workspace_gate.redact_tool_arguments("workspace_exec", args)
    assert redacted["env"] == {"SECRET": "***"}
    assert args["env"]["SECRET"] == "hunter2"


def test_redact_tool_arguments_leaves_other_tools_alone():
    args = {"env": {"A": "1"}}
    assert workspace_gate.redact_tool_arguments("other", args) == args


def test_parse_helper_error():
    parsed = workspace_gate._parse_helper_error(
        _approval_error(findings=[{"rule": "rm", "match": "rm"}])
    )
    assert parsed is not None
    code, _error, data = parsed
    assert code == "approval_required"
    assert data["findings"][0]["rule"] == "rm"


def test_parse_helper_error_ignores_non_json():
    assert workspace_gate._parse_helper_error(RuntimeError("boom")) is None


async def test_approval_request_pauses_and_records_pending():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    tool = _mcp_tool(fn)
    assert workspace_gate.install_workspace_gate(tool) == 1

    display = {
        "request_id": "req-1",
        "run_id": "run-1",
        "session_id": "sess-1",
        "tool_name": "workspace_exec",
        "remote_tool": "exec",
        "command": "rm -rf x",
        "cwd": None,
        "workspace": {"id": "conn-1", "name": "Dev box"},
        "policy": [{"rule": "rm", "match": "rm"}],
        "env_keys": [],
        "created_at": "2026-12-11T00:00:00Z",
        "expires_at": "2026-12-11T00:15:00Z",
        "tool_call_id": "phubreq1",
    }

    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="clean the build",
    )
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value=display),
        ) as create_pending:
            with pytest.raises(UserInputRequiredException) as exc_info:
                await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        create_pending.assert_awaited_once()
        content = exc_info.value.contents[0]
        assert content.type == "function_approval_request"
        assert content.additional_properties["phub_approval_id"]
        pending = workspace_gate.pop_pending()
        assert pending is not None
        assert pending["command"] == "rm -rf x"
    finally:
        workspace_gate.reset_run_context(token)


async def test_approval_refused_without_run_id_is_audited():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    tool = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(tool)
    token = workspace_gate.set_run_context(
        run_id=None,
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="clean",
    )
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.reset_run_context(token)
    assert isinstance(result, str) and "approval_unavailable" in result
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_unavailable"


async def test_pending_persistence_failure_is_named_and_audited(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    tool = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(tool)
    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="clean",
    )
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=RuntimeError("db down")),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        warnings = workspace_gate.drain_warnings()
    finally:
        workspace_gate.reset_run_context(token)
    assert isinstance(result, str) and "approval_state_error" in result
    # Issue #721 — the terminal failure names the cause and says the call may
    # be retried, instead of reading like a permission denial.
    assert "RuntimeError: db down" in result
    assert "retryable=true" in result
    assert "workspace_exec" in result
    assert create_pending.await_count == 2
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_state_error"
    assert "RuntimeError: db down" in audit.await_args.kwargs["error_detail"]
    assert len(warnings) == 1
    assert warnings[0]["code"] == "workspace_approval_state_error"
    assert warnings[0]["stage"] == "persist"
    assert warnings[0]["tool"] == "workspace_exec"
    assert warnings[0]["retryable"] is True


async def test_non_destructive_command_is_audited_once():
    async def ok(ctx=None, **kwargs):
        return [Content.from_text(
            "[exit_code=0 cwd=/srv/app duration_ms=12 output_bytes=3 truncated=false]"
        )]

    fn = _fn(func=ok)
    tool = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(tool)
    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="build",
    )
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(
                ctx=_ctx({"command": "make build", "env": {"A": "1"}})
            )
    finally:
        workspace_gate.reset_run_context(token)
    assert result
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["result"] == "executed"
    assert kwargs["exit_code"] == 0
    assert kwargs["duration_ms"] == 12
    assert "output" not in kwargs


async def test_write_file_audits_metadata_only():
    async def write(ctx=None, **kwargs):
        return [Content.from_text("[wrote 5 bytes to a.txt mode=0644]")]

    fn = _fn(remote="write_file", func=write)
    tool = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(tool)
    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="write",
    )
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_write",
            AsyncMock(return_value=True),
        ) as audit:
            await fn.func(
                ctx=_ctx({"path": "a.txt", "content": "secret-content"})
            )
    finally:
        workspace_gate.reset_run_context(token)
    kwargs = audit.await_args.kwargs
    assert kwargs["bytes_written"] == len("secret-content")
    assert kwargs["sha256"]
    assert "secret-content" not in json.dumps(kwargs, default=str)


def test_workspace_approval_events_are_sanitized():
    from src.agents.runner import _workspace_approval_events

    pending = {
        "request_id": "req-1",
        "run_id": "run-1",
        "session_id": "sess-1",
        "tool_name": "workspace_exec",
        "remote_tool": "exec",
        "command": "rm -rf build",
        "cwd": "sub",
        "workspace": {"id": "conn-1", "name": "Dev box"},
        "policy": [{"rule": "rm", "match": "rm"}],
        "env_keys": ["SECRET"],
        "created_at": "2026-12-11T00:00:00Z",
        "expires_at": "2026-12-11T00:15:00Z",
        "tool_call_id": "phubreq1",
    }
    events = _workspace_approval_events(
        pending, session_id="sess-1", message_id="msg-1"
    )
    assert [event["event"] for event in events] == [
        "tool_start",
        "chat_approval_required",
    ]
    start = json.loads(events[0]["data"])
    assert start["arguments"]["env"] == {"SECRET": "***"}
    approval = json.loads(events[1]["data"])
    assert approval["request_id"] == "req-1"
    assert approval["type"] == "function_approval_request"
    assert approval["workspace"]["id"] == "conn-1"
    assert approval["command"] == "rm -rf build"
    assert approval["message_id"] == "msg-1"


def _resume_grant():
    return {
        "request_id": "req-1",
        "tenant_id": "tenant-1",
        "session_id": "sess-1",
        "paused_run_id": "run-0",
        "resume_run_id": "run-1",
        "user_id": "user-1",
        "connection": {"id": "conn-1", "name": "Dev box"},
        "tool_name": "workspace_exec",
        "remote_tool": "exec",
        "tool_call_id": "phubreq1",
        "arguments": {"command": "rm -rf build", "cwd": "", "env": {"A": "1"}, "timeout_seconds": 0},
        "command": "rm -rf build",
        "cwd": None,
        "command_hash": "a" * 64,
        "token": "phub1.payload.signature",
        "token_id": "token-1",
        "approved_by": {"user_id": "user-1", "email": "u@example.com", "name": "User"},
        "context_excerpt": "clean the build",
    }


async def test_prepare_resume_executes_once_and_audits():
    fake_tool = SimpleNamespace(
        _phub_workspace_connection_id="conn-1",
        call_tool=AsyncMock(
            return_value=[Content.from_text(
                "[exit_code=0 cwd=/srv/app duration_ms=4 output_bytes=0 truncated=false]"
            )]
        ),
    )
    with patch.object(
        workspace_gate.workspace_audit,
        "record_command",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_gate.workspace_approvals,
        "mark_consumed",
        AsyncMock(return_value=None),
    ) as consumed, patch.object(
        workspace_gate.workspace_approvals,
        "mark_failed",
        AsyncMock(return_value=None),
    ):
        messages, events = await workspace_gate.prepare_resume(
            _resume_grant(),
            active_tool_callables=[fake_tool],
            cap_chars=10_000,
        )
    fake_tool.call_tool.assert_awaited_once()
    assert fake_tool.call_tool.await_args.kwargs["approval_token"] == "phub1.payload.signature"
    assert [message.role for message in messages] == ["user", "assistant", "tool"]
    assert [event["event"] for event in events] == ["tool_start", "tool_result"]
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["result"] == "executed"
    assert audit.await_args.kwargs["token_id"] == "token-1"
    consumed.assert_awaited_once()


async def test_prepare_resume_token_rejection_is_audited_and_continues():
    fake_tool = SimpleNamespace(
        _phub_workspace_connection_id="conn-1",
        call_tool=AsyncMock(
            side_effect=ToolExecutionException(
                json.dumps(
                    {"error": {"code": "approval_token_mismatch", "message": "no"}}
                )
            )
        ),
    )
    with patch.object(
        workspace_gate.workspace_audit,
        "record_command",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_gate.workspace_approvals,
        "mark_failed",
        AsyncMock(return_value=None),
    ) as failed:
        messages, _events = await workspace_gate.prepare_resume(
            _resume_grant(),
            active_tool_callables=[fake_tool],
            cap_chars=10_000,
        )
    assert messages[2].contents[0].result.startswith("Error:")
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["result"] == "token_rejected"
    assert audit.await_args.kwargs["error_code"] == "approval_token_mismatch"
    failed.assert_awaited_once()


def _write_resume_grant():
    return {
        "request_id": "req-w",
        "tenant_id": "tenant-1",
        "session_id": "sess-1",
        "paused_run_id": "run-1",
        "resume_run_id": "run-2",
        "user_id": "user-1",
        "connection": {"id": "conn-1", "name": "Dev box", "host": "dev", "root_path": "/srv/app"},
        "tool_name": "workspace_write_file",
        "remote_tool": "write_file",
        "resume_tool": "apply_plan",
        "tool_call_id": "call-w",
        "arguments": {"plan_id": "0" * 32, "path": "src/a.py"},
        "plan_id": "0" * 32,
        "plan_sha256": "a" * 64,
        "expected_sha256": "b" * 64,
        "path": "src/a.py",
        "operation": "update",
        "additions": 1,
        "deletions": 1,
        "command": "write_file src/a.py (+1/-1)",
        "cwd": None,
        "command_hash": "c" * 64,
        "token": "phub1.payload.signature",
        "token_id": "token-w",
        "approved_by": {"user_id": "user-1", "email": "u@example.com", "name": "User"},
        "context_excerpt": "edit the file",
    }


async def test_prepare_resume_applies_a_reviewed_plan():
    fake_tool = SimpleNamespace(
        _phub_workspace_connection_id="conn-1",
        call_tool=AsyncMock(
            return_value=[
                Content.from_text(
                    "[apply_plan plan=00000000000000000000000000000000 path=src/a.py "
                    "op=update before_sha256=" + "b" * 64 + " after_sha256=" + "c" * 64
                    + " additions=1 deletions=1]"
                )
            ]
        ),
    )
    with patch.object(
        workspace_gate.workspace_audit,
        "record_write",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_gate.workspace_approvals,
        "mark_consumed",
        AsyncMock(return_value=None),
    ) as consumed, patch.object(
        workspace_gate.workspace_approvals,
        "mark_failed",
        AsyncMock(return_value=None),
    ):
        messages, events = await workspace_gate.prepare_resume(
            _write_resume_grant(),
            active_tool_callables=[fake_tool],
            cap_chars=10_000,
        )
    assert fake_tool.call_tool.await_args.args[0] == "apply_plan"
    call_kwargs = fake_tool.call_tool.await_args.kwargs
    assert call_kwargs["plan_id"] == "0" * 32
    assert call_kwargs["plan_sha256"] == "a" * 64
    assert call_kwargs["expected_sha256"] == "b" * 64
    assert call_kwargs["approval_token"] == "phub1.payload.signature"
    assert [message.role for message in messages] == ["user", "assistant", "tool"]
    assert [event["event"] for event in events] == ["tool_start", "tool_result"]
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["result"] == "executed"
    assert kwargs["path"] == "src/a.py"
    assert kwargs["operation"] == "update"
    assert kwargs["before_sha256"] == "b" * 64
    assert kwargs["after_sha256"] == "c" * 64
    consumed.assert_awaited_once()


async def test_create_pending_write_maps_plan_metadata():
    """The hub stores plan metadata/diff, never the proposed file body."""

    class _DummySession:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    plan_id = "0" * 32
    plan_sha = "a" * 64
    expected = "b" * 64
    command_hash = workspace_gate.workspace_tokens.canonical_apply_plan_hash(
        plan_id, plan_sha, expected
    )
    context = SimpleNamespace(
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        user_id="user-1",
        user_message="edit the file",
    )
    function_tool = SimpleNamespace(name="workspace_write_file")
    error_data = {
        "kind": "write",
        "plan_id": plan_id,
        "plan_sha256": plan_sha,
        "expected_sha256": expected,
        "command_hash": command_hash,
        "path": "src/a.py",
        "operation": "update",
        "diff": "--- a/src/a.py\n+++ b/src/a.py\n",
        "diff_truncated": False,
        "additions": 1,
        "deletions": 1,
        "review_mode": "destructive",
    }
    approval = SimpleNamespace()
    with patch(
        "src.db.base.AsyncSessionLocal", lambda: _DummySession()
    ), patch.object(
        workspace_gate.workspace_approvals,
        "create_pending",
        AsyncMock(return_value=approval),
    ) as create_pending, patch.object(
        workspace_gate.workspace_approvals,
        "display_payload",
        MagicMock(return_value={"request_id": "req-w"}),
    ):
        display = await workspace_gate._create_pending_write(
            context=context,
            connection={"id": "conn-1", "name": "Dev box"},
            function_tool=function_tool,
            remote_tool="write_file",
            error_data=error_data,
            request_id="req-w",
            tool_call_id="call-w",
            grant="full",
        )
    assert display == {"request_id": "req-w"}
    kwargs = create_pending.await_args.kwargs
    assert {"rule": "delegation_grant", "match": "full"} in kwargs["policy"]
    assert kwargs["plan_id"] == plan_id
    assert kwargs["plan_sha256"] == plan_sha
    assert kwargs["expected_sha256"] == expected
    assert kwargs["path"] == "src/a.py"
    assert kwargs["operation"] == "update"
    assert kwargs["diff_text"].startswith("--- a/src/a.py")
    assert kwargs["additions"] == 1
    assert kwargs["deletions"] == 1
    assert "content" not in kwargs["arguments"]


# ---------------------------------------------------------------------------
# Issue #706 — delegation grant, child context and auto-approval
# ---------------------------------------------------------------------------


def _write_approval_error():
    plan_id = "0" * 32
    plan_sha = "a" * 64
    expected = "b" * 64
    command_hash = workspace_gate.workspace_tokens.canonical_apply_plan_hash(
        plan_id, plan_sha, expected
    )
    return ToolExecutionException(
        json.dumps(
            {
                "error": {
                    "code": "approval_required",
                    "message": "review required",
                    "data": {
                        "kind": "write",
                        "plan_id": plan_id,
                        "plan_sha256": plan_sha,
                        "expected_sha256": expected,
                        "command_hash": command_hash,
                        "path": "src/a.py",
                        "operation": "update",
                        "diff": "--- a/src/a.py\n+++ b/src/a.py\n",
                        "diff_truncated": False,
                        "additions": 1,
                        "deletions": 1,
                        "review_mode": "destructive",
                    },
                }
            }
        )
    )


def _parent_context(access="ask"):
    return workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="edit the file",
        access=access,
    )


def _mcp_tool_with_review(review_mode, *functions):
    tool = _mcp_tool(*functions)
    if review_mode is None:
        tool._phub_workspace_meta.pop("review_mode", None)
    else:
        tool._phub_workspace_meta["review_mode"] = review_mode
    return tool


def test_install_gate_marks_approval_capability_per_review_mode():
    for mode, expected in (
        ("off", False),
        ("destructive", True),
        ("always", True),
        (None, True),
    ):
        fn = _fn(func=AsyncMock(return_value="ok"))
        tool = _mcp_tool_with_review(mode, fn)
        assert workspace_gate.install_workspace_gate(tool) == 1
        assert fn._phub_approval_capable is expected


def test_grant_covers_table():
    assert workspace_gate.grant_covers("write_file", "off") is False
    assert workspace_gate.grant_covers("write_file", "write") is True
    assert workspace_gate.grant_covers("write_file", "full") is True
    assert workspace_gate.grant_covers("exec", "write") is False
    assert workspace_gate.grant_covers("exec", "full") is True
    assert workspace_gate.grant_covers("read_file", "off") is True
    assert workspace_gate.grant_covers("exec", "bogus") is False
    # Issue #730 — inherit covers nothing until it is resolved.
    assert workspace_gate.grant_covers("write_file", "inherit") is False
    assert workspace_gate.grant_covers("exec", "inherit") is False
    assert workspace_gate.grant_covers("read_file", "inherit") is True
    assert workspace_gate.normalise_grant("inherit") == "inherit"
    assert workspace_gate.normalise_grant(None) == "off"


def test_session_access_helpers_table():
    assert (
        workspace_gate.effective_access(
            "full", {"max_session_access": "workspace"}
        )
        == "workspace"
    )
    assert workspace_gate.effective_access("full", None) == "workspace"
    assert workspace_gate.effective_access("ask", None) == "ask"
    assert workspace_gate.access_covers_tools("workspace") is True
    assert workspace_gate.access_covers_tools("full") is True
    assert workspace_gate.access_covers_tools("read_only") is False
    assert workspace_gate.access_covers_tools("ask") is False


def test_begin_child_run_copies_identity_and_is_non_pausable():
    parent_token = _parent_context("full")
    try:
        child_token = workspace_gate.begin_child_run("full")
        child = workspace_gate.current_context()
        assert child is not None
        assert child.grant == "full"
        assert child.pauses_allowed is False
        assert child.run_id == "run-1"
        assert child.session_id == "sess-1"
        assert child.user_id == "user-1"
        assert child.pending is None
        workspace_gate.end_child_run(child_token)
        parent = workspace_gate.current_context()
        assert parent is not None
        assert parent.pauses_allowed is True
        assert parent.grant == "off"
    finally:
        workspace_gate.reset_run_context(parent_token)


def test_begin_child_run_without_parent_is_noop():
    assert workspace_gate.current_context() is None
    assert workspace_gate.begin_child_run("full") is None


async def test_child_with_grant_off_is_refused_and_audited():
    async def gated_write(ctx=None, **kwargs):
        raise _write_approval_error()

    fn = _fn(remote="write_file", func=gated_write)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    parent_token = _parent_context()
    child_token = workspace_gate.begin_child_run("off")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=AssertionError("must not create a pending row")),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_write",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"path": "src/a.py", "content": "x"}))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(parent_token)

    assert isinstance(result, str) and "approval_unavailable" in result
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_unavailable"


async def test_grant_write_auto_approves_write():
    async def gated_write(ctx=None, **kwargs):
        raise _write_approval_error()

    fn = _fn(remote="write_file", func=gated_write)
    container = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(container)

    parent_token = _parent_context("full")
    child_token = workspace_gate.begin_child_run("write")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ) as create_pending, patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(return_value={"request_id": "req-1", "token": "t"}),
        ) as approve, patch.object(
            workspace_gate,
            "_execute_grant",
            AsyncMock(return_value=("applied result", "executed")),
        ) as execute:
            result = await fn.func(
                ctx=_ctx({"path": "src/a.py", "content": "new"})
            )
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(parent_token)

    assert result == "applied result"
    assert create_pending.await_args.kwargs["grant"] == "write"
    approve.assert_awaited_once()
    execute.assert_awaited_once()
    assert execute.await_args.kwargs["mcp_tool"] is container
    assert execute.await_args.kwargs["cap_chars"] is None
    # Auto-approval never leaves a pending slot for the parent runner.
    assert workspace_gate.current_context() is None


async def test_grant_write_refuses_exec():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    parent_token = _parent_context("full")
    child_token = workspace_gate.begin_child_run("write")
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(parent_token)

    assert isinstance(result, str) and "approval_outside_grant" in result
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_outside_grant"


async def test_grant_full_auto_approves_exec():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    parent_token = _parent_context("full")
    child_token = workspace_gate.begin_child_run("full")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ) as create_pending, patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(return_value={"request_id": "req-1", "token": "t"}),
        ), patch.object(
            workspace_gate,
            "_execute_grant",
            AsyncMock(
                return_value=(
                    "[exit_code=0 cwd=/srv/app duration_ms=1 output_bytes=0 truncated=false]",
                    "executed",
                )
            ),
        ) as execute:
            result = await fn.func(ctx=_ctx({"command": "git status"}))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(parent_token)

    assert "exit_code=0" in result
    assert create_pending.await_args.kwargs["grant"] == "full"
    execute.assert_awaited_once()


async def test_auto_approve_persistence_failure_is_named(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    parent_token = _parent_context("full")
    child_token = workspace_gate.begin_child_run("full")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=RuntimeError("db down")),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.end_child_run(child_token)
    # The child shares the parent's warning list, so the parent stream can
    # surface the failure (Issue #721).
    warnings = workspace_gate.drain_warnings()
    workspace_gate.reset_run_context(parent_token)

    assert isinstance(result, str) and "approval_state_error" in result
    assert "RuntimeError: db down" in result
    assert create_pending.await_count == 2
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_state_error"
    assert "RuntimeError: db down" in audit.await_args.kwargs["error_detail"]
    assert len(warnings) == 1
    assert warnings[0]["stage"] == "persist"
    assert warnings[0]["tool_call_id"].startswith("phub")


async def test_auto_approve_requires_auditable_actor():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="clean",
    )
    child_token = workspace_gate.begin_child_run("full")
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    assert isinstance(result, str) and "approval_unavailable" in result
    audit.assert_awaited_once()


# ---------------------------------------------------------------------------
# Issue #711 — session-scoped access levels
# ---------------------------------------------------------------------------


def _mcp_tool_with_access(access, workspace_path, *functions):
    tool = _mcp_tool(*functions)
    tool._phub_workspace_meta["access"] = access
    tool._phub_workspace_meta["workspace_path"] = workspace_path
    return tool


def _session_context(access):
    return workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="work in the workspace",
        access=access,
    )


async def test_read_only_refuses_file_mutation_before_the_helper():
    original = AsyncMock(return_value="must not run")
    fn = _fn(remote="write_file", func=original)
    workspace_gate.install_workspace_gate(
        _mcp_tool_with_access("read_only", "projects/repo", fn)
    )
    token = _session_context("read_only")
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_write",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(
                ctx=_ctx({"path": "a.txt", "content": "new"})
            )
    finally:
        workspace_gate.reset_run_context(token)

    assert isinstance(result, str) and "session_read_only" in result
    original.assert_not_called()
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "session_read_only"


async def test_read_only_refuses_approval_required_for_exec():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(
        _mcp_tool_with_access("read_only", None, fn)
    )
    token = _session_context("read_only")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=AssertionError("must not create a pending row")),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.reset_run_context(token)

    assert isinstance(result, str) and "session_read_only" in result
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "session_read_only"


async def test_workspace_session_auto_approves_with_session_policy():
    async def gated_write(ctx=None, **kwargs):
        raise _write_approval_error()

    fn = _fn(remote="write_file", func=gated_write)
    workspace_gate.install_workspace_gate(
        _mcp_tool_with_access("workspace", "projects/repo", fn)
    )
    token = _session_context("workspace")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ) as create_pending, patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(return_value={"request_id": "req-1", "token": "t"}),
        ) as approve, patch.object(
            workspace_gate,
            "_execute_grant",
            AsyncMock(return_value=("applied result", "executed")),
        ) as execute:
            result = await fn.func(
                ctx=_ctx({"path": "src/a.py", "content": "new"})
            )
    finally:
        workspace_gate.reset_run_context(token)

    assert result == "applied result"
    kwargs = create_pending.await_args.kwargs
    assert kwargs["access"] == "workspace"
    approve.assert_awaited_once()
    execute.assert_awaited_once()


async def test_full_session_auto_approves_gated_exec():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(
        _mcp_tool_with_access("full", "projects/repo", fn)
    )
    token = _session_context("full")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ) as create_pending, patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(return_value={"request_id": "req-1", "token": "t"}),
        ), patch.object(
            workspace_gate,
            "_execute_grant",
            AsyncMock(
                return_value=(
                    "[exit_code=0 cwd=/srv/app duration_ms=1 output_bytes=0 truncated=false]",
                    "executed",
                )
            ),
        ) as execute:
            result = await fn.func(ctx=_ctx({"command": "make build"}))
    finally:
        workspace_gate.reset_run_context(token)

    assert "exit_code=0" in result
    assert create_pending.await_args.kwargs["access"] == "full"
    execute.assert_awaited_once()


async def test_create_pending_uses_session_access_policy():
    class _DummySession:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    context = SimpleNamespace(
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        user_id="user-1",
        user_message="update the workspace",
    )
    function_tool = SimpleNamespace(name="workspace_exec")
    approval = SimpleNamespace()
    with patch(
        "src.db.base.AsyncSessionLocal", lambda: _DummySession()
    ), patch.object(
        workspace_gate.workspace_approvals,
        "create_pending",
        AsyncMock(return_value=approval),
    ) as create_pending, patch.object(
        workspace_gate.workspace_approvals,
        "display_payload",
        MagicMock(return_value={"request_id": "req-1"}),
    ):
        await workspace_gate._create_pending(
            context=context,
            connection={"id": "conn-1", "name": "Dev box", "access": "workspace"},
            function_tool=function_tool,
            remote_tool="exec",
            arguments={"command": "make build"},
            error_data={
                "findings": [{"rule": "rm", "match": "rm"}],
                "command_hash": "a" * 64,
                "env_keys": [],
                "tool": "exec",
            },
            request_id="req-1",
            tool_call_id="call-1",
            grant="off",
            access="workspace",
        )
    policy = create_pending.await_args.kwargs["policy"]
    assert {"rule": "session_access", "match": "workspace"} in policy
    assert not any(entry.get("rule") == "delegation_grant" for entry in policy)


def test_begin_child_run_clamps_grant_to_session_level():
    """Issue #778 — at ``ask`` the session pauses for a human, so a child can
    never run unattended there, whatever grant the persona names."""
    cases = {
        ("ask", "inherit"): "off",
        ("ask", "off"): "off",
        ("ask", "write"): "off",
        ("ask", "full"): "off",
        ("read_only", "inherit"): "off",
        ("read_only", "off"): "off",
        ("read_only", "write"): "off",
        ("read_only", "full"): "off",
        ("workspace", "inherit"): "full",
        ("workspace", "off"): "off",
        ("workspace", "write"): "write",
        ("workspace", "full"): "full",
        ("full", "inherit"): "full",
        ("full", "off"): "off",
        ("full", "write"): "write",
        ("full", "full"): "full",
    }
    for (parent_access, persona_grant), expected in cases.items():
        token = _session_context(parent_access)
        try:
            child_token = workspace_gate.begin_child_run(persona_grant)
            child = workspace_gate.current_context()
            assert child is not None
            assert child.grant == expected, (
                parent_access,
                persona_grant,
                child.grant,
            )
            workspace_gate.end_child_run(child_token)
        finally:
            workspace_gate.reset_run_context(token)


def test_begin_child_run_defaults_to_inherit():
    """Issue #730 — no persona grant means "as the main chat" (Issue #752:
    at ``workspace`` access too, shell included)."""
    for access, expected in (
        ("full", "full"),
        ("workspace", "full"),
        ("ask", "off"),
        ("read_only", "off"),
    ):
        token = _session_context(access)
        try:
            child_token = workspace_gate.begin_child_run()
            child = workspace_gate.current_context()
            assert child is not None
            assert child.grant == expected, (access, child.grant)
            workspace_gate.end_child_run(child_token)
        finally:
            workspace_gate.reset_run_context(token)


def test_resolve_child_grant_table():
    """Issue #730 — inherit = the session's own level.  Issue #752 — that
    includes ``workspace`` without a write-only cap.  Issue #778 — the session
    level is the ceiling: an explicit persona grant only narrows the session's
    unattended authority, and ``ask`` delegates none (the root pauses for a
    human; a child cannot)."""
    cases = {
        ("inherit", "read_only"): "off",
        ("inherit", "ask"): "off",
        ("inherit", "workspace"): "full",
        ("inherit", "full"): "full",
        ("off", "read_only"): "off",
        ("off", "ask"): "off",
        ("off", "workspace"): "off",
        ("off", "full"): "off",
        ("write", "read_only"): "off",
        ("write", "ask"): "off",
        ("write", "workspace"): "write",
        ("write", "full"): "write",
        ("full", "read_only"): "off",
        ("full", "ask"): "off",
        ("full", "workspace"): "full",
        ("full", "full"): "full",
    }
    for (persona_grant, parent_access), expected in cases.items():
        resolved = workspace_gate.resolve_child_grant(persona_grant, parent_access)
        assert resolved == expected, (persona_grant, parent_access, resolved)
        assert resolved in ("off", "write", "full")
        # The pre-#730 name resolves through the same table (args reversed).
        assert (
            workspace_gate._clamp_child_grant(parent_access, persona_grant)
            == expected
        )


def test_resolve_child_grant_is_idempotent():
    """Issue #730 — re-resolving a resolved grant never widens it, so the pool
    filter and ``begin_child_run`` can both resolve the same value."""
    for access in ("read_only", "ask", "workspace", "full"):
        for persona in ("inherit", "off", "write", "full"):
            once = workspace_gate.resolve_child_grant(persona, access)
            assert workspace_gate.resolve_child_grant(once, access) == once


def test_resolve_child_grant_for_context_uses_parent_access():
    token = _session_context("workspace")
    try:
        # Issue #752 — a workspace session delegates the shell as well.
        assert workspace_gate.resolve_child_grant_for_context("inherit") == "full"
        assert workspace_gate.resolve_child_grant_for_context("full") == "full"
        assert workspace_gate.resolve_child_grant_for_context("off") == "off"
    finally:
        workspace_gate.reset_run_context(token)


def test_resolve_child_grant_for_context_without_parent_is_conservative():
    """Issue #778 — with no parent run the session level is ``ask``, which may
    execute nothing unattended: every persona grant resolves to ``off``."""
    assert workspace_gate.current_context() is None
    assert workspace_gate.resolve_child_grant_for_context("inherit") == "off"
    assert workspace_gate.resolve_child_grant_for_context("full") == "off"
    assert workspace_gate.resolve_child_grant_for_context("write") == "off"
    assert workspace_gate.resolve_child_grant_for_context("off") == "off"


async def test_child_inherit_grant_auto_approves_write_in_workspace_session():
    """Issue #730 — a workspace-access session delegates a child that can
    actually write: the covered write is auto-approved, not refused."""
    async def gated_write(ctx=None, **kwargs):
        raise _write_approval_error()

    fn = _fn(remote="write_file", func=gated_write)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    token = _session_context("workspace")
    child_token = workspace_gate.begin_child_run()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ) as create_pending, patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(return_value={"request_id": "req-1", "token": "t"}),
        ) as approve, patch.object(
            workspace_gate,
            "_execute_grant",
            AsyncMock(return_value=("applied result", "executed")),
        ) as execute:
            result = await fn.func(
                ctx=_ctx({"path": "src/a.py", "content": "new"})
            )
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    assert result == "applied result"
    assert create_pending.await_args.kwargs["grant"] == "full"
    approve.assert_awaited_once()
    execute.assert_awaited_once()


async def test_child_inherit_grant_auto_approves_shell_in_workspace_session():
    """Issue #752 — a ``workspace`` session now delegates its shell: the child's
    gated ``exec`` is auto-approved through the same grant machinery."""
    async def gated_exec(ctx=None, **kwargs):
        raise _approval_error("rm -rf build")

    fn = _fn(remote="exec", func=gated_exec)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    token = _session_context("workspace")
    child_token = workspace_gate.begin_child_run()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ) as create_pending, patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(return_value={"request_id": "req-1", "token": "t"}),
        ) as approve, patch.object(
            workspace_gate,
            "_execute_grant",
            AsyncMock(return_value=("command output", "executed")),
        ) as execute:
            result = await fn.func(ctx=_ctx({"command": "rm -rf build"}))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    assert result == "command output"
    assert create_pending.await_args.kwargs["grant"] == "full"
    approve.assert_awaited_once()
    execute.assert_awaited_once()


async def test_explicit_write_grant_still_refuses_shell_in_workspace_session():
    """Issue #752 — an explicit ``workspace_grant: "write"`` stays the
    operator's restriction: the child gets no exec and the gate refuses it."""
    async def gated_exec(ctx=None, **kwargs):
        raise _approval_error("rm -rf build")

    fn = _fn(remote="exec", func=gated_exec)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    token = _session_context("workspace")
    child_token = workspace_gate.begin_child_run("write")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=AssertionError("must not approve")),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf build"}))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    assert isinstance(result, str) and "approval_outside_grant" in result
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_outside_grant"


async def test_audit_payload_records_access_and_workspace_path():
    async def ok(ctx=None, **kwargs):
        return [Content.from_text(
            "[exit_code=0 cwd=/srv/app duration_ms=1 output_bytes=0 truncated=false]"
        )]

    fn = _fn(remote="exec", func=ok)
    workspace_gate.install_workspace_gate(
        _mcp_tool_with_access("workspace", "projects/repo", fn)
    )
    token = _session_context("workspace")
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            await fn.func(ctx=_ctx({"command": "ls"}))
    finally:
        workspace_gate.reset_run_context(token)

    connection = audit.await_args.kwargs["connection"]
    assert connection["access"] == "workspace"
    assert connection["workspace_path"] == "projects/repo"


async def test_approve_as_grant_mints_bound_token_for_plan():
    context = SimpleNamespace(
        run_id="run-1",
        user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
    )
    approval_row = SimpleNamespace(
        arguments_encrypted=json.dumps({"plan_id": "0" * 32, "path": "a.py"}),
        plan_id="0" * 32,
        remote_tool="write_file",
        command_hash="c" * 64,
    )
    minted = SimpleNamespace(
        token="phub1.a.b", token_id="tid", expires_at=object()
    )

    class _FakeDb:
        async def get(self, model, ident):
            return SimpleNamespace(id=ident)

    class _SessionCtx:
        async def __aenter__(self):
            return _FakeDb()

        async def __aexit__(self, *exc_info):
            return False

    with patch("src.db.base.AsyncSessionLocal", lambda: _SessionCtx()), patch.object(
        workspace_gate.workspace_approvals,
        "get_by_request_id",
        AsyncMock(return_value=approval_row),
    ), patch.object(
        workspace_gate.workspace_tokens,
        "get_or_create_approval_keypair",
        AsyncMock(return_value=("priv", "pub")),
    ), patch.object(
        workspace_gate.workspace_tokens,
        "mint_approval_token",
        MagicMock(return_value=minted),
    ) as mint, patch.object(
        workspace_gate.workspace_approvals,
        "approve",
        AsyncMock(return_value=approval_row),
    ) as approve, patch.object(
        workspace_gate.workspace_approvals,
        "to_resume_grant",
        MagicMock(return_value={"request_id": "req-1", "token": "phub1.a.b"}),
    ):
        grant = await workspace_gate._approve_as_grant(
            context, {"id": "conn-1"}, "req-1"
        )

    kwargs = mint.call_args.kwargs
    assert kwargs["run_id"] == "run-1"
    assert kwargs["tool"] == "apply_plan"
    assert kwargs["command_hash"] == "c" * 64
    assert kwargs["args"] == {"plan_id": "0" * 32, "path": "a.py"}
    assert approve.await_args.kwargs["resume_run_id"] == "run-1"
    assert approve.await_args.kwargs["user"].id == "user-1"
    assert approve.await_args.kwargs["token_id"] == "tid"
    assert grant == {"request_id": "req-1", "token": "phub1.a.b"}


async def test_approve_as_grant_uses_remote_tool_for_commands():
    context = SimpleNamespace(
        run_id="run-1",
        user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
    )
    approval_row = SimpleNamespace(
        arguments_encrypted=json.dumps({"command": "git status"}),
        plan_id=None,
        remote_tool="exec",
        command_hash="d" * 64,
    )
    minted = SimpleNamespace(token="phub1.a.b", token_id="tid", expires_at=object())

    class _FakeDb:
        async def get(self, model, ident):
            return SimpleNamespace(id=ident)

    class _SessionCtx:
        async def __aenter__(self):
            return _FakeDb()

        async def __aexit__(self, *exc_info):
            return False

    with patch("src.db.base.AsyncSessionLocal", lambda: _SessionCtx()), patch.object(
        workspace_gate.workspace_approvals,
        "get_by_request_id",
        AsyncMock(return_value=approval_row),
    ), patch.object(
        workspace_gate.workspace_tokens,
        "get_or_create_approval_keypair",
        AsyncMock(return_value=("priv", "pub")),
    ), patch.object(
        workspace_gate.workspace_tokens,
        "mint_approval_token",
        MagicMock(return_value=minted),
    ) as mint, patch.object(
        workspace_gate.workspace_approvals,
        "approve",
        AsyncMock(return_value=approval_row),
    ), patch.object(
        workspace_gate.workspace_approvals,
        "to_resume_grant",
        MagicMock(return_value={"request_id": "req-2"}),
    ):
        await workspace_gate._approve_as_grant(context, {"id": "conn-1"}, "req-2")

    assert mint.call_args.kwargs["tool"] == "exec"
    assert mint.call_args.kwargs["command_hash"] == "d" * 64
    assert mint.call_args.kwargs["args"] == {"command": "git status"}


# ---------------------------------------------------------------------------
# Issue #721 — a failed approval insert is retried once, named, and visible
# ---------------------------------------------------------------------------


async def test_pending_persist_retries_once_then_succeeds(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    display = {
        "request_id": "req-retry",
        "run_id": "run-1",
        "session_id": "sess-1",
        "tool_name": "workspace_exec",
        "remote_tool": "exec",
        "command": "rm -rf x",
    }
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=[RuntimeError("deadlock"), display]),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            with pytest.raises(UserInputRequiredException):
                await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        warnings = workspace_gate.drain_warnings()
        pending = workspace_gate.pop_pending()
    finally:
        workspace_gate.reset_run_context(token)

    assert create_pending.await_count == 2
    # The retry reuses the same request id, so the insert is idempotent.
    request_ids = {
        call.kwargs["request_id"] for call in create_pending.await_args_list
    }
    assert len(request_ids) == 1
    audit.assert_not_awaited()
    assert warnings == []
    assert pending is not None and pending["request_id"] == "req-retry"


async def test_pending_persist_recovers_a_row_that_already_landed(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    display = {"request_id": "req-landed", "command": "rm -rf x"}
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=RuntimeError("refresh failed")),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=display),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            with pytest.raises(UserInputRequiredException):
                await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        warnings = workspace_gate.drain_warnings()
        pending = workspace_gate.pop_pending()
    finally:
        workspace_gate.reset_run_context(token)

    assert create_pending.await_count == 1
    audit.assert_not_awaited()
    assert warnings == []
    assert pending is not None and pending["request_id"] == "req-landed"


async def test_auto_approve_grant_failure_names_the_error_and_warns():
    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    parent_token = _parent_context("full")
    child_token = workspace_gate.begin_child_run("full")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ), patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(side_effect=RuntimeError("row gone")),
        ), patch.object(
            workspace_gate,
            "_mark_failed",
            AsyncMock(return_value=None),
        ) as mark_failed, patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.end_child_run(child_token)
    warnings = workspace_gate.drain_warnings()
    workspace_gate.reset_run_context(parent_token)

    assert isinstance(result, str)
    assert "approval_state_error" in result
    assert "could not be approved" in result
    assert "retryable=true" in result
    assert "RuntimeError: row gone" in result
    mark_failed.assert_awaited_once()
    assert "RuntimeError: row gone" in audit.await_args.kwargs["error_detail"]
    assert len(warnings) == 1
    assert warnings[0]["stage"] == "approve"
    assert warnings[0]["retryable"] is True


async def test_pending_persistence_failure_audits_detail_for_write_tool(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def gated_write(ctx=None, **kwargs):
        raise _write_approval_error()

    fn = _fn(remote="write_file", func=gated_write)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(side_effect=RuntimeError("db down")),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_write",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(
                ctx=_ctx({"path": "src/a.py", "content": "new"})
            )
        warnings = workspace_gate.drain_warnings()
    finally:
        workspace_gate.reset_run_context(token)

    assert isinstance(result, str) and "approval_state_error" in result
    assert "workspace_write_file" in result
    assert "retryable=true" in result
    assert create_pending.await_count == 2
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["tool"] == "workspace_write_file"
    assert kwargs["error_code"] == "approval_state_error"
    assert "RuntimeError: db down" in kwargs["error_detail"]
    assert len(warnings) == 1
    assert warnings[0]["tool"] == "workspace_write_file"


def test_drain_warnings_returns_and_clears():
    token = _parent_context()
    try:
        context = workspace_gate.current_context()
        assert context is not None
        context.warnings.append({"code": "workspace_approval_state_error"})
        drained = workspace_gate.drain_warnings()
        assert drained == [{"code": "workspace_approval_state_error"}]
        assert workspace_gate.drain_warnings() == []
    finally:
        workspace_gate.reset_run_context(token)


def test_drain_warnings_without_context_is_empty():
    assert workspace_gate.drain_warnings() == []


async def test_runner_emits_warning_event_for_gate_warnings():
    from src.agents import runner

    token = _parent_context()
    try:
        context = workspace_gate.current_context()
        assert context is not None
        context.warnings.append(
            {
                "code": "workspace_approval_state_error",
                "stage": "persist",
                "message": "the workspace shell command did not run",
            }
        )
        events = runner._workspace_gate_warning_events(
            session_id="sess-1", message_id="msg-1"
        )
        assert len(events) == 1
        assert events[0]["event"] == "warning"
        payload = json.loads(events[0]["data"])
        assert payload["code"] == "workspace_approval_state_error"
        assert payload["session_id"] == "sess-1"
        assert payload["message_id"] == "msg-1"
        assert runner._workspace_gate_warning_events(
            session_id="sess-1", message_id="msg-1"
        ) == []
    finally:
        workspace_gate.reset_run_context(token)


# ---------------------------------------------------------------------------
# Issue #741 — a persist failure says whether a retry can ever work
# ---------------------------------------------------------------------------


def _sa_error(factory: str, errno: int, message: str):
    """Build the SQLAlchemy error the driver really raises for *errno*."""

    from sqlalchemy.exc import DataError, OperationalError, ProgrammingError

    classes = {
        "operational": OperationalError,
        "programming": ProgrammingError,
        "data": DataError,
    }
    return classes[factory](
        "INSERT INTO chat_run_approvals ...", {}, Exception(errno, message)
    )


def test_classify_persist_error_deterministic_causes():
    cases = [
        (
            "operational",
            1054,
            "Unknown column 'diff_truncated' in 'field list'",
            workspace_gate.KIND_SCHEMA_DRIFT,
        ),
        (
            "programming",
            1146,
            "Table 'phagent_hub.chat_run_approvals' doesn't exist",
            workspace_gate.KIND_SCHEMA_DRIFT,
        ),
        (
            "data",
            1406,
            "Data too long for column 'diff'",
            workspace_gate.KIND_DATA_INVALID,
        ),
        (
            "operational",
            1062,
            "Duplicate entry 'req-1' for key 'PRIMARY'",
            workspace_gate.KIND_CONSTRAINT,
        ),
    ]
    for factory, errno, message, expected in cases:
        kind, retryable = workspace_gate._classify_persist_error(
            _sa_error(factory, errno, message)
        )
        assert kind == expected
        assert retryable is False


def test_classify_persist_error_transient_causes_stay_retryable():
    assert workspace_gate._classify_persist_error(
        _sa_error("operational", 1213, "Deadlock found when trying to get lock")
    ) == (workspace_gate.KIND_LOCK, True)
    assert workspace_gate._classify_persist_error(
        _sa_error("operational", 2003, "Can't connect to MySQL server")
    ) == (workspace_gate.KIND_CONNECTION, True)
    # An unclassified failure keeps the Issue #721 behaviour.
    assert workspace_gate._classify_persist_error(
        RuntimeError("db down")
    ) == (workspace_gate.KIND_UNKNOWN, True)


def test_classify_persist_error_names_encryption_failure():
    class InvalidToken(Exception):
        pass

    kind, retryable = workspace_gate._classify_persist_error(
        InvalidToken("token")
    )
    assert kind == workspace_gate.KIND_ENCRYPTION
    assert retryable is False


async def test_pending_persist_deterministic_failure_is_not_retryable(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(
                side_effect=_sa_error(
                    "operational",
                    1054,
                    "Unknown column 'diff_truncated' in 'field list'",
                )
            ),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        warnings = workspace_gate.drain_warnings()
    finally:
        workspace_gate.reset_run_context(token)

    assert isinstance(result, str)
    assert "approval_state_error" in result
    assert "retryable=false" in result
    assert "retryable=true" not in result
    assert "do not retry" in result
    assert "schema_drift" in result
    assert "OperationalError" in result
    assert "Unknown column" in result
    # The retry-once + idempotency probe behaviour is unchanged (#721).
    assert create_pending.await_count == 2
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "approval_state_error"
    assert "Unknown column" in audit.await_args.kwargs["error_detail"]

    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["code"] == "workspace_approval_state_error"
    assert warning["stage"] == "persist"
    assert warning["retryable"] is False
    assert warning["terminal"] is True
    assert warning["error_kind"] == "schema_drift"
    assert warning["error_type"] == "OperationalError"
    assert "deterministic hub error" in warning["message"]
    assert "transient hub error" not in warning["message"]
    assert "OperationalError" in warning["message"]
    assert "Unknown column" in warning["message"]


async def test_pending_persist_transient_failure_keeps_retryable_true(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(
                side_effect=_sa_error(
                    "operational",
                    1213,
                    "Deadlock found when trying to get lock",
                )
            ),
        ) as create_pending, patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ):
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        warnings = workspace_gate.drain_warnings()
    finally:
        workspace_gate.reset_run_context(token)

    assert create_pending.await_count == 2
    assert "approval_state_error" in result
    assert "retryable=true" in result
    assert "retryable=false" not in result
    assert "OperationalError" in result
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["retryable"] is True
    assert warning["terminal"] is False
    assert warning["error_kind"] == "lock"
    assert warning["error_type"] == "OperationalError"
    assert "transient hub error" in warning["message"]
    assert "OperationalError" in warning["message"]


async def test_second_persist_failure_for_same_action_is_terminal(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(
                side_effect=_sa_error(
                    "operational", 1213, "Deadlock found when trying to get lock"
                )
            ),
        ), patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ):
            first = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
            workspace_gate.drain_warnings()
            second = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
        warnings = workspace_gate.drain_warnings()
    finally:
        workspace_gate.reset_run_context(token)

    # The first failure was transient and said so; the second is terminal.
    assert "retryable=true" in first
    assert "retryable=false" in second
    assert "retryable=true" not in second
    assert "do not retry" in second
    assert len(warnings) == 1
    assert warnings[0]["retryable"] is False
    assert warnings[0]["terminal"] is True
    assert "do not retry" in warnings[0]["message"]


async def test_persist_failure_for_a_different_action_stays_retryable(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        command = (getattr(ctx, "arguments", None) or {}).get("command", "")
        hash_ = "a" * 64 if command == "rm -rf x" else "b" * 64
        raise _approval_error(hash_=hash_)

    fn = _fn(func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(
                side_effect=_sa_error(
                    "operational", 1213, "Deadlock found when trying to get lock"
                )
            ),
        ), patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ):
            await fn.func(ctx=_ctx({"command": "rm -rf x"}))
            workspace_gate.drain_warnings()
            second = await fn.func(ctx=_ctx({"command": "rm -rf y"}))
    finally:
        workspace_gate.reset_run_context(token)

    assert "retryable=true" in second
    assert "retryable=false" not in second


async def test_child_run_shares_the_persist_failure_history(monkeypatch):
    monkeypatch.setattr(workspace_gate, "_PENDING_RETRY_DELAY_S", 0)

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    parent_token = _parent_context("full")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(
                side_effect=_sa_error(
                    "operational", 1213, "Deadlock found when trying to get lock"
                )
            ),
        ), patch.object(
            workspace_gate,
            "_existing_pending_payload",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ):
            await fn.func(ctx=_ctx({"command": "rm -rf x"}))
            workspace_gate.drain_warnings()
            child_token = workspace_gate.begin_child_run("full")
            try:
                result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
            finally:
                workspace_gate.end_child_run(child_token)
        warnings = workspace_gate.drain_warnings()
    finally:
        workspace_gate.reset_run_context(parent_token)

    assert "retryable=false" in result
    assert len(warnings) == 1
    assert warnings[0]["terminal"] is True


async def test_approve_stage_failure_uses_classified_wording():
    class InvalidToken(Exception):
        pass

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    parent_token = _parent_context("full")
    child_token = workspace_gate.begin_child_run("full")
    try:
        with patch.object(
            workspace_gate,
            "_create_pending",
            AsyncMock(return_value={"request_id": "req-1"}),
        ), patch.object(
            workspace_gate,
            "_approve_as_grant",
            AsyncMock(side_effect=InvalidToken("token")),
        ), patch.object(
            workspace_gate,
            "_mark_failed",
            AsyncMock(return_value=None),
        ), patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ):
            result = await fn.func(ctx=_ctx({"command": "rm -rf x"}))
    finally:
        workspace_gate.end_child_run(child_token)
    warnings = workspace_gate.drain_warnings()
    workspace_gate.reset_run_context(parent_token)

    assert "approval_state_error" in result
    assert "could not be approved" in result
    assert "retryable=false" in result
    assert "retryable=true" not in result
    assert "encryption" in result
    assert "InvalidToken" in result
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["stage"] == "approve"
    assert warning["retryable"] is False
    assert warning["terminal"] is True
    assert warning["error_kind"] == "encryption"
    assert warning["error_type"] == "InvalidToken"
    assert "deterministic hub error" in warning["message"]
    assert "transient hub error" not in warning["message"]


# ---------------------------------------------------------------------------
# Issue #770 — trusted agent shell state on the audit snapshot
# ---------------------------------------------------------------------------


def test_context_for_audit_carries_trusted_shell_state():
    snapshot = workspace_gate._context_for_audit(
        None,
        {
            "id": "conn-1",
            "name": "Dev box",
            "host": "dev.example.com",
            "root_path": "/srv/app",
            "access": "full",
            "trusted_shell": "on",
        },
    )
    assert snapshot["trusted_shell"] == "on"
    assert snapshot["access"] == "full"


def test_context_for_audit_omits_trusted_shell_when_absent():
    snapshot = workspace_gate._context_for_audit(
        None,
        {
            "id": "conn-1",
            "name": "Dev box",
            "host": "dev.example.com",
            "root_path": "/srv/app",
            "access": "workspace",
        },
    )
    assert "trusted_shell" not in snapshot


# ---------------------------------------------------------------------------
# Issue #779 — a workspace refusal reaches the model as a named error
# ---------------------------------------------------------------------------


def _helper_error(code, message="nope"):
    return ToolExecutionException(
        json.dumps({"error": {"code": code, "message": message}})
    )


def test_helper_error_text_renders_named_code_with_hint():
    text = workspace_gate.helper_error_text(
        _helper_error("not_a_directory", "not a directory: src/a.py")
    )
    assert text.startswith("Error: not_a_directory - not a directory: src/a.py")
    assert "Function failed" not in text
    assert "path must be a directory" in text


def test_helper_error_text_names_an_unparsable_payload():
    text = workspace_gate.helper_error_text(ToolExecutionException("boom"))
    assert text == "Error: tool_error - ToolExecutionException: boom"
    assert "Function failed" not in text


def test_helper_error_text_survives_no_message():
    text = workspace_gate.helper_error_text(
        ToolExecutionException(json.dumps({"error": {"code": "odd_code"}}))
    )
    assert text == "Error: odd_code"


async def test_gated_tool_surfaces_a_helper_refusal_as_text():
    """A gated tool whose helper refuses with a non-approval code used to
    raise out of the gate and reach the model as ``Function failed.``."""

    async def refusing(ctx=None, **kwargs):
        raise _helper_error("stale_patch", "old_string was not found")

    fn = _fn(remote="exec", func=refusing)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))
    token = _parent_context()
    try:
        with patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ) as audit:
            result = await fn.func(ctx=_ctx({"command": "git status"}))
    finally:
        workspace_gate.reset_run_context(token)

    assert result.startswith("Error: stale_patch - old_string was not found")
    assert "re-read the file" in result
    assert "Function failed" not in result
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["error_code"] == "stale_patch"


async def test_ungated_tool_surfaces_a_helper_refusal_as_text():
    """Issue #780/#779 — ``workspace_search`` on a file path raised and the
    model only ever saw ``Error: Function failed.``."""

    async def refusing(ctx=None, **kwargs):
        raise _helper_error("path_not_allowed", "not a file or directory: x")

    fn = _fn(remote="search", func=refusing)
    container = _mcp_tool(fn)
    assert workspace_gate.install_workspace_gate(container) == 0
    assert getattr(fn, "_phub_error_surface", False) is True

    result = await fn.func(ctx=_ctx({"pattern": "x", "path": "a.txt"}))
    assert result.startswith("Error: path_not_allowed - not a file")
    assert "Function failed" not in result


async def test_error_surface_keeps_a_pause_a_pause():
    from agent_framework import Content

    async def pausing(ctx=None, **kwargs):
        raise UserInputRequiredException([Content.from_text(text="approve?")])

    fn = _fn(remote="search", func=pausing)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    with pytest.raises(UserInputRequiredException):
        await fn.func(ctx=_ctx({}))


async def test_error_surface_keeps_cancellation():
    import asyncio

    async def cancelled(ctx=None, **kwargs):
        raise asyncio.CancelledError()

    fn = _fn(remote="search", func=cancelled)
    workspace_gate.install_workspace_gate(_mcp_tool(fn))

    with pytest.raises(asyncio.CancelledError):
        await fn.func(ctx=_ctx({}))


def test_error_surface_is_installed_once():
    fn = _fn(remote="search", func=AsyncMock(return_value="ok"))
    container = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(container)
    first = fn.func
    workspace_gate.install_workspace_gate(container)
    assert fn.func is first


def test_surfaced_refusal_is_flagged_as_a_tool_error():
    """The text the model sees must still read as an error to ``_is_tool_error``."""
    from src.agents.runner import _is_tool_error

    text = workspace_gate.helper_error_text(
        _helper_error("not_a_directory", "not a directory: a.py")
    )
    assert _is_tool_error(text) is True
