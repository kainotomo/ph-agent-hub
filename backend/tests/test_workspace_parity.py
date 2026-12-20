# =============================================================================
# PH Agent Hub — Workspace authority parity: root turn vs delegated child
# (Issue #778)
# =============================================================================
# Issue #778 reported a delegated child that was *more privileged* than its
# parent: an autopilot (non-pausable) root at `full` access was refused
# `approval_unavailable` while its child auto-approved the same destructive
# command.  The single authority table is `workspace_gate.unattended_grant`.
#
# This module pins the parity table for every session access level and for a
# pausable (chat) vs non-pausable (autopilot / workflow) run: the same gated
# `workspace_exec` driven from the root context and from a child context built
# from that same root must reach the same authority decision.
# =============================================================================

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from agent_framework import UserInputRequiredException
from agent_framework.exceptions import ToolExecutionException

from src.agents import workspace_gate

pytestmark = [pytest.mark.unit]

ACCESS_LEVELS = ("read_only", "ask", "workspace", "full")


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


def _approval_error():
    return ToolExecutionException(
        json.dumps(
            {
                "error": {
                    "code": "approval_required",
                    "message": "user approval is required",
                    "data": {
                        "policy_version": "destructive_shell/v1",
                        "findings": [{"rule": "rm", "match": "rm"}],
                        "command_hash": "a" * 64,
                        "env_keys": [],
                        "tool": "exec",
                    },
                }
            }
        )
    )


def _root_context(access, pauses_allowed):
    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="clean the build",
        access=access,
    )
    context = workspace_gate.current_context()
    if context is not None:
        context.pauses_allowed = pauses_allowed
    return token


async def _outcome(access, pauses_allowed, *, as_child):
    """Drive one gated `workspace_exec` and return what happened.

    Returns ``(kind, text_or_code, policy_rule)`` where *kind* is
    ``"paused"``, ``"executed"`` or ``"refused"``.
    """

    async def destructive(ctx=None, **kwargs):
        raise _approval_error()

    fn = _fn(remote="exec", func=destructive)
    container = _mcp_tool(fn)
    workspace_gate.install_workspace_gate(container)

    token = _root_context(access, pauses_allowed)
    child_token = None
    try:
        if as_child:
            child_token = workspace_gate.begin_child_run("inherit")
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
            AsyncMock(return_value=("RM-OK", "executed")),
        ) as execute, patch.object(
            workspace_gate.workspace_audit,
            "record_command",
            AsyncMock(return_value=True),
        ):
            try:
                result = await fn.func(ctx=_ctx({"command": "rm -f x"}))
            except UserInputRequiredException:
                return "paused", "", None, None
        if result == "RM-OK":
            # ``_create_pending`` builds the approval row's policy from its
            # ``grant`` / ``access`` arguments: whichever authority resolved
            # the pause is named there.
            policy_grant = policy_access = None
            if create_pending.await_args is not None:
                kwargs = create_pending.await_args.kwargs
                policy_grant = kwargs.get("grant")
                policy_access = kwargs.get("access")
            if policy_access:
                rule = "session_access"
            elif policy_grant:
                rule = "delegation_grant"
            else:
                rule = None
            assert execute.await_count == 1
            return "executed", result, rule, workspace_gate.current_context().grant
        code = None
        for candidate in (
            "session_read_only",
            "approval_unavailable",
            "approval_outside_grant",
        ):
            if isinstance(result, str) and candidate in result:
                code = candidate
                break
        return "refused", code, None, workspace_gate.current_context().grant
    finally:
        if child_token is not None:
            workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)


@pytest.mark.parametrize("access", ACCESS_LEVELS)
@pytest.mark.parametrize("pauses_allowed", [True, False])
async def test_root_and_child_reach_the_same_authority_decision(
    access, pauses_allowed
):
    """Issue #778 — the same session level gives the same unattended authority.

    * ``read_only`` → nobody runs the command (`session_read_only`);
    * ``workspace`` / ``full`` → both auto-approve and execute it exactly once,
      in a pausable (chat) and in a non-pausable (autopilot/workflow) run;
    * ``ask`` → nobody executes unattended: the root pauses for a human when it
      can and is refused when it cannot, and the child is always refused (a
      child stream can never pause).
    """

    root_kind, root_code, _root_rule, _root_grant = await _outcome(
        access, pauses_allowed, as_child=False
    )
    child_kind, child_code, _child_rule, child_grant = await _outcome(
        access, pauses_allowed, as_child=True
    )

    # The child's grant is the session's unattended authority (persona inherit).
    assert child_grant == workspace_gate.unattended_grant(access)

    unattended = workspace_gate.unattended_grant(access) != workspace_gate.GRANT_OFF

    if unattended:
        assert root_kind == "executed", (access, pauses_allowed, root_kind)
        assert child_kind == "executed", (access, pauses_allowed, child_kind)
        return

    # No unattended authority: neither side executed the command.
    assert root_kind in ("paused", "refused"), (access, pauses_allowed, root_kind)
    assert child_kind == "refused", (access, pauses_allowed, child_kind)
    if access == workspace_gate.SESSION_ACCESS_READ_ONLY:
        assert root_code == "session_read_only"
        assert child_code == "session_read_only"
        return
    # `ask`: the root pauses when it can, is refused when it cannot; the child
    # is refused either way.
    if pauses_allowed:
        assert root_kind == "paused"
    else:
        assert root_kind == "refused"
        assert root_code == "approval_unavailable"
    assert child_code == "approval_unavailable"


async def test_parent_auto_approves_in_a_non_pausable_run_the_778_repro():
    """Issue #778 reproduction: a Goal/autopilot root at `full` access used to
    be refused `approval_unavailable` while its child executed the command.
    The root now resolves the approval under `session_access`."""

    kind, _result, rule, _grant = await _outcome("full", False, as_child=False)
    assert kind == "executed"
    assert rule == "session_access"


async def test_child_policy_names_the_delegation_grant():
    kind, _result, rule, _grant = await _outcome("workspace", False, as_child=True)
    assert kind == "executed"
    assert rule == "delegation_grant"


def test_unattended_grant_table():
    """The one authority table both sides read (Issue #778)."""

    assert workspace_gate.unattended_grant("read_only") == "off"
    assert workspace_gate.unattended_grant("ask") == "off"
    assert workspace_gate.unattended_grant("workspace") == "full"
    assert workspace_gate.unattended_grant("full") == "full"
    # An unknown level is treated as `ask` (normalised) and therefore `off`.
    assert workspace_gate.unattended_grant("nonsense") == "off"


def test_narrower_grant_and_rank():
    """`narrower_grant` never widens and is order-independent."""

    assert workspace_gate.grant_rank("off") == 0
    assert workspace_gate.grant_rank("write") == 1
    assert workspace_gate.grant_rank("full") == 2
    assert workspace_gate.narrower_grant("full", "write") == "write"
    assert workspace_gate.narrower_grant("write", "full") == "write"
    assert workspace_gate.narrower_grant("full", "off") == "off"
    assert workspace_gate.narrower_grant("write", "write") == "write"
