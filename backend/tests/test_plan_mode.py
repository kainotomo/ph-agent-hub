# =============================================================================
# PH Agent Hub — Plan Mode Tests (Issue #762)
# =============================================================================
# Pure unit tests (no database) for the composer's Plan mode:
#
#   * PLAN_MODE_GUIDANCE reaches the system prompt only when the request asked
#     for plan mode;
#   * ``_restrict_workspace_tools_for_plan_mode`` prunes a workspace MCP
#     container down to its read helpers (and fails closed when the container
#     cannot be pruned);
#   * ``_resolve_session_config`` applies the read-only strip for a plan-mode
#     message without changing a normal run.
# =============================================================================

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _read_tool(name: str) -> MagicMock:
    """A plain (non-workspace) tool.  ``spec`` keeps it from auto-creating the
    optional workspace markers a plain ``MagicMock`` would answer to."""

    tool = MagicMock(spec=["name"])
    tool.name = name
    return tool


def _workspace_container(remote_names: list[str]) -> MagicMock:
    """Build a MagicMock workspace MCP container with the named helper tools."""

    container = MagicMock()
    container.name = "workspace_abcd1234"
    container._phub_workspace_connection_id = "conn-1"
    functions = []
    for remote in remote_names:
        fn = MagicMock()
        fn.name = f"workspace_{remote}"
        fn.additional_properties = {"_mcp_remote_name": remote}
        functions.append(fn)
    container._functions = functions
    return container


class TestPlanModeGuidanceInPrompt:
    """The ## Plan Mode block is injected only for a plan-mode message."""

    @pytest.mark.asyncio
    async def test_plan_mode_block_present(self):
        from src.agents.runner import _build_system_prompt

        db = MagicMock()
        db.execute = AsyncMock(
            return_value=MagicMock(
                scalar_one_or_none=MagicMock(return_value=None)
            )
        )
        prompt = await _build_system_prompt(
            db=db,
            session_data={"_plan_mode": True},
            user=None,
        )
        assert "## Plan Mode" in prompt
        assert "Do not do the work" in prompt

    @pytest.mark.asyncio
    async def test_plan_mode_block_absent_without_flag(self):
        from src.agents.runner import _build_system_prompt

        db = MagicMock()
        db.execute = AsyncMock(
            return_value=MagicMock(
                scalar_one_or_none=MagicMock(return_value=None)
            )
        )
        prompt = await _build_system_prompt(
            db=db,
            session_data={},
            user=None,
        )
        assert "## Plan Mode" not in prompt


class TestRestrictWorkspaceToolsForPlanMode:
    """``_restrict_workspace_tools_for_plan_mode`` keeps only read helpers."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _restrict_workspace_tools_for_plan_mode

        self.fn = _restrict_workspace_tools_for_plan_mode

    def test_keeps_only_read_helpers(self):
        container = _workspace_container(
            [
                "exec",
                "run_start",
                "run_output",
                "write_file",
                "edit_file",
                "delete_file",
                "state_reset",
                "run_cancel",
                "read_file",
                "search",
                "git_status",
                "git_diff",
                "apply_plan",
            ]
        )
        result = self.fn([container])

        assert result == [container]
        kept = sorted(fn.name for fn in container._functions)
        assert kept == [
            "workspace_git_diff",
            "workspace_git_status",
            "workspace_read_file",
            "workspace_run_output",
            "workspace_search",
        ]

    def test_shell_only_container_is_dropped(self):
        container = _workspace_container(["exec", "run_start", "write_file"])
        result = self.fn([container])
        assert result == []
        assert container._functions == []

    def test_container_without_function_list_fails_closed(self):
        container = MagicMock()
        container.name = "workspace_abcd1234"
        container._phub_workspace_connection_id = "conn-1"
        container._functions = None

        result = self.fn([container])
        assert result == []

    def test_non_workspace_tools_pass_through(self):
        plain = _read_tool("github")
        container = _workspace_container(["exec", "read_file"])

        result = self.fn([plain, container])
        assert result == [plain, container]
        assert [fn.name for fn in container._functions] == ["workspace_read_file"]


class TestPlanModeSessionConfig:
    """``_resolve_session_config`` applies the read-only strip in plan mode."""

    async def _resolve(self, session_data: dict, tools: list):
        from src.agents.runner import _resolve_session_config

        model = MagicMock()
        model.context_length = 100_000
        model.temperature = 0.7
        model.thinking_enabled = False
        model.reasoning_effort = None

        db = MagicMock()
        db.execute = AsyncMock(
            return_value=MagicMock(
                scalar_one_or_none=MagicMock(return_value=None)
            )
        )

        with (
            patch("src.agents.runner._resolve_model", AsyncMock(return_value=model)),
            patch("src.agents.runner._resolve_skill", AsyncMock(return_value=None)),
            patch(
                "src.agents.runner._build_system_prompt",
                AsyncMock(return_value="prompt"),
            ),
            patch(
                "src.agents.runner._resolve_tool_callables",
                AsyncMock(return_value=(tools, [])),
            ),
            patch(
                "src.agents.runner._resolve_config_template",
                AsyncMock(return_value=None),
            ),
            patch("src.agents.runner.get_chat_client"),
        ):
            return await _resolve_session_config(db, session_data, "tenant-1")

    @pytest.mark.asyncio
    async def test_plan_mode_strips_write_tools_and_prunes_workspace(self):
        delete_tool = _read_tool("delete_session")
        keep_tool = _read_tool("search_code")
        container = _workspace_container(["exec", "write_file", "read_file"])

        cfg = await self._resolve(
            {"id": "session-1", "auto_select_tools": False, "_plan_mode": True},
            [delete_tool, keep_tool, container],
        )

        names = [getattr(t, "name", None) for t in cfg.active_tool_callables]
        assert "delete_session" not in names
        assert "search_code" in names
        assert [fn.name for fn in container._functions] == ["workspace_read_file"]

    @pytest.mark.asyncio
    async def test_normal_run_keeps_write_tools_and_workspace_shell(self):
        delete_tool = _read_tool("delete_session")
        container = _workspace_container(["exec", "write_file", "read_file"])

        cfg = await self._resolve(
            {"id": "session-1", "auto_select_tools": False},
            [delete_tool, container],
        )

        names = [getattr(t, "name", None) for t in cfg.active_tool_callables]
        assert "delete_session" in names
        assert sorted(fn.name for fn in container._functions) == [
            "workspace_exec",
            "workspace_read_file",
            "workspace_write_file",
        ]
