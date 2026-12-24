# =============================================================================
# PH Agent Hub — Goal-Based Skill implies autopilot (Issue #772)
# =============================================================================
# Issue #448 made a goal-based skill imply an autopilot run.  The guard that
# implemented it was
#
#   if skill_id and not body.plan and not (body.autopilot is False and body.background is False):
#
# while ``MessageCreate.autopilot`` and ``.background`` are plain ``bool = False``
# fields that a client never sends as an explicit ``false``.  In Chat mode the
# condition was therefore always false: the automatic autopilot never started,
# the session ran one ordinary turn, and the injected goal prompt still told
# the model to call ``task_complete`` — a tool that only exists inside
# autopilot.
#
# These tests pin the fixed behaviour:
#
#   * ``_resolve_goal_based_skill`` is the single reader of the goal row and
#     returns ``None`` for every "nothing to run" case;
#   * a goal-based skill sent in Chat mode runs autopilot (streaming and
#     non-streaming) with the skill's goal and ``max_turns``;
#   * a plain skill, a plan-mode message and a temporary session stay ordinary
#     turns;
#   * the goal prompt advertises ``task_complete`` only for a real autopilot
#     run.
# =============================================================================

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio

from src.main import app


@pytest_asyncio.fixture
async def async_client(override_get_db) -> httpx.AsyncClient:
    """Create an async HTTP client wired to the FastAPI app."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


def _skill_row(**overrides):
    """A stand-in for a ``Skill`` ORM row."""
    row = MagicMock()
    row.id = "skill-1"
    row.tenant_id = "tenant-1"
    row.title = "Goal Skill"
    row.execution_type = "goal_based"
    row.goal = "Find the root cause"
    row.agent_config = None
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def _db_returning(row=None, *, raises: Exception | None = None):
    """A DB session stub whose single ``execute`` resolves to *row*."""
    db = MagicMock()
    if raises is not None:
        db.execute = AsyncMock(side_effect=raises)
        return db
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=row)
    db.execute = AsyncMock(return_value=result)
    return db


class TestResolveGoalBasedSkill:
    """``_resolve_goal_based_skill`` — the single reader of the goal row."""

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_goal_skill_returns_identity(self):
        from src.api.chat import _resolve_goal_based_skill

        resolved = await _resolve_goal_based_skill(
            _db_returning(_skill_row(agent_config={"max_turns": 7})), "skill-1"
        )
        assert resolved is not None
        assert resolved.title == "Goal Skill"
        assert resolved.goal == "Find the root cause"
        assert resolved.max_turns == 7

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_no_skill_id_skips_the_query(self):
        from src.api.chat import _resolve_goal_based_skill

        db = _db_returning(_skill_row())
        assert await _resolve_goal_based_skill(db, None) is None
        assert await _resolve_goal_based_skill(db, "") is None
        db.execute.assert_not_awaited()

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "row",
        [
            None,
            _skill_row(execution_type="prompt_based"),
            _skill_row(execution_type="workflow_based"),
            _skill_row(goal=None),
            _skill_row(goal="   "),
        ],
        ids=["missing", "prompt_based", "workflow_based", "no_goal", "blank_goal"],
    )
    async def test_nothing_to_run_is_none(self, row):
        from src.api.chat import _resolve_goal_based_skill

        assert await _resolve_goal_based_skill(_db_returning(row), "skill-1") is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_lookup_failure_is_none(self):
        from src.api.chat import _resolve_goal_based_skill

        db = _db_returning(raises=RuntimeError("db down"))
        assert await _resolve_goal_based_skill(db, "skill-1") is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"max_turns": 7}, 7),
            ({"max_turns": "9"}, 9),
            ({"max_turns": 0}, None),
            ({"max_turns": -2}, None),
            ({"max_turns": "many"}, None),
            ({"max_turns": True}, None),
            ({"max_turns": None}, None),
            ({}, None),
            (None, None),
        ],
    )
    async def test_max_turns_only_when_usable(self, config, expected):
        from src.api.chat import _resolve_goal_based_skill

        resolved = await _resolve_goal_based_skill(
            _db_returning(_skill_row(agent_config=config)), "skill-1"
        )
        assert resolved is not None
        assert resolved.max_turns == expected


class TestGoalSkillPromptTail:
    """The goal block advertises ``task_complete`` only for a real autopilot run."""

    @pytest.mark.unit
    def test_autopilot_run_gets_task_complete(self):
        from src.agents.runner import _goal_skill_tail

        text = _goal_skill_tail(plan_mode=False, autopilot=True)
        assert "Work autonomously toward this goal." in text
        assert "task_complete(summary=...)" in text

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("plan_mode", "autopilot"),
        [(False, False), (True, True), (True, False)],
        ids=["single_turn", "plan_over_autopilot", "plan_single_turn"],
    )
    def test_no_task_complete_outside_autopilot(self, plan_mode, autopilot):
        from src.agents.runner import _goal_skill_tail

        text = _goal_skill_tail(plan_mode=plan_mode, autopilot=autopilot)
        # Issue #794: the contract is that the tool is not ADVERTISED, not that
        # the word never appears — plan mode explicitly forbids calling it.
        assert "task_complete(summary=" not in text

    @pytest.mark.unit
    def test_plan_mode_tail_stops_the_work(self):
        from src.agents.runner import _goal_skill_tail

        assert "plan mode" in _goal_skill_tail(plan_mode=True, autopilot=True)


@pytest.mark.integration
class TestGoalBasedSkillSendRouting:
    """A goal-based skill runs autopilot from either composer mode (#772)."""

    async def _create_skill(
        self,
        db_session,
        test_user,
        *,
        execution_type: str = "goal_based",
        goal: str | None = "Find the root cause of the failing report",
        max_turns: int | None = 7,
    ):
        from src.db.orm.skills import Skill

        skill = Skill(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            title="Root cause hunt",
            execution_type=execution_type,
            visibility="user",
            enabled=True,
            goal=goal,
            agent_config={"max_turns": max_turns} if max_turns else None,
        )
        db_session.add(skill)
        await db_session.flush()
        return skill

    async def _create_session(self, db_session, test_user, test_model, skill):
        from src.db.orm.sessions import Session

        session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            title="Goal session",
            is_temporary=False,
            selected_model_id=test_model.id,
            selected_skill_id=skill.id,
        )
        db_session.add(session)
        await db_session.flush()
        return session

    @patch("src.agents.autopilot.run_autopilot", new_callable=AsyncMock)
    @patch("src.api.chat.run_agent", new_callable=AsyncMock)
    async def test_chat_mode_goal_skill_runs_autopilot(
        self,
        mock_run_agent,
        mock_run_autopilot,
        async_client,
        auth_headers,
        db_session,
        test_user,
        test_model,
    ):
        skill = await self._create_skill(db_session, test_user)
        session = await self._create_session(db_session, test_user, test_model, skill)
        mock_run_autopilot.return_value = ("Goal achieved", str(uuid.uuid4()))

        resp = await async_client.post(
            f"/api/chat/session/{session.id}/message",
            json={"content": "Go"},
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text
        mock_run_autopilot.assert_awaited_once()
        kwargs = mock_run_autopilot.await_args.kwargs
        assert kwargs["goal"] == skill.goal
        assert kwargs["max_turns"] == 7
        assert kwargs["session_data"]["_goal_autopilot"] is True
        mock_run_agent.assert_not_awaited()

    @patch("src.api.chat._handle_streaming_autopilot", new_callable=AsyncMock)
    async def test_streaming_goal_skill_uses_autopilot_handler(
        self,
        mock_autopilot,
        async_client,
        auth_headers,
        db_session,
        test_user,
        test_model,
    ):
        from fastapi import Response

        skill = await self._create_skill(db_session, test_user)
        session = await self._create_session(db_session, test_user, test_model, skill)
        mock_autopilot.return_value = Response(
            content=b"", media_type="text/event-stream"
        )

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        resp = await async_client.post(
            f"/api/chat/session/{session.id}/message",
            json={"content": "Go"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        mock_autopilot.assert_awaited_once()
        assert mock_autopilot.await_args.kwargs["goal_override"] == skill.goal
        assert mock_autopilot.await_args.kwargs["max_turns_override"] == 7

    @patch("src.api.chat._handle_streaming_message", new_callable=AsyncMock)
    @patch("src.api.chat._handle_streaming_autopilot", new_callable=AsyncMock)
    async def test_streaming_prompt_skill_stays_a_chat_turn(
        self,
        mock_autopilot,
        mock_message,
        async_client,
        auth_headers,
        db_session,
        test_user,
        test_model,
    ):
        from fastapi import Response

        skill = await self._create_skill(
            db_session, test_user, execution_type="prompt_based", goal=None
        )
        session = await self._create_session(db_session, test_user, test_model, skill)
        mock_message.return_value = Response(
            content=b"", media_type="text/event-stream"
        )

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        resp = await async_client.post(
            f"/api/chat/session/{session.id}/message",
            json={"content": "Hello"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        mock_message.assert_awaited_once()
        mock_autopilot.assert_not_awaited()
        assert mock_message.await_args.kwargs["body"].autopilot is False

    @patch("src.agents.autopilot.run_autopilot", new_callable=AsyncMock)
    @patch("src.api.chat.run_agent", new_callable=AsyncMock)
    async def test_prompt_skill_runs_a_normal_turn(
        self,
        mock_run_agent,
        mock_run_autopilot,
        async_client,
        auth_headers,
        db_session,
        test_user,
        test_model,
    ):
        skill = await self._create_skill(
            db_session, test_user, execution_type="prompt_based", goal=None
        )
        session = await self._create_session(db_session, test_user, test_model, skill)
        mock_run_agent.return_value = ("Hi", str(uuid.uuid4()))

        resp = await async_client.post(
            f"/api/chat/session/{session.id}/message",
            json={"content": "Hello"},
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text
        mock_run_agent.assert_awaited_once()
        mock_run_autopilot.assert_not_awaited()
        assert (
            mock_run_agent.await_args.kwargs["session_data"]["_goal_autopilot"] is False
        )

    @patch("src.agents.autopilot.run_autopilot", new_callable=AsyncMock)
    @patch("src.api.chat.run_agent", new_callable=AsyncMock)
    async def test_plan_mode_goal_skill_does_not_start_autopilot(
        self,
        mock_run_agent,
        mock_run_autopilot,
        async_client,
        auth_headers,
        db_session,
        test_user,
        test_model,
    ):
        skill = await self._create_skill(db_session, test_user)
        session = await self._create_session(db_session, test_user, test_model, skill)
        mock_run_agent.return_value = ("A plan", str(uuid.uuid4()))

        resp = await async_client.post(
            f"/api/chat/session/{session.id}/message",
            json={"content": "Plan it", "plan": True},
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text
        mock_run_agent.assert_awaited_once()
        mock_run_autopilot.assert_not_awaited()
        session_data = mock_run_agent.await_args.kwargs["session_data"]
        assert session_data["_plan_mode"] is True
        assert session_data["_goal_autopilot"] is False
