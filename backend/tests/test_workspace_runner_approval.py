"""Runner-level tests for the Issue #694 approval pause."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.agents import runner

pytestmark = [pytest.mark.unit]


def _cfg():
    return SimpleNamespace(
        model=SimpleNamespace(id="model-1", context_length=100000),
        model_client=None,
        system_prompt="",
        skill=None,
        active_tool_callables=[],
        execution_type="agent",
        agent_name="assistant",
        thinking_enabled=False,
        reasoning_effort=None,
        temperature=0.7,
        tenant_name="",
        cleanup_clients=[],
        run_budget=None,
        diagnostics=[],
    )


async def test_run_agent_stream_reports_paused(monkeypatch):
    monkeypatch.setattr(
        runner, "_resolve_session_config", AsyncMock(return_value=_cfg())
    )
    monkeypatch.setattr(
        runner, "_persist_user_message", AsyncMock(return_value="user-msg-1")
    )
    monkeypatch.setattr(
        runner,
        "_maybe_summarize_and_build_context",
        AsyncMock(return_value=("contextualized", None)),
    )
    monkeypatch.setattr(
        runner, "_persist_assistant_message", AsyncMock(return_value="assistant-msg-1")
    )

    pending = {
        "request_id": "req-1",
        "run_id": "run-1",
        "session_id": "sess-1",
        "tool_name": "workspace_exec",
        "remote_tool": "exec",
        "command": "rm -rf build",
        "cwd": None,
        "workspace": {"id": "conn-1", "name": "Dev box"},
        "policy": [{"rule": "rm", "match": "rm"}],
        "env_keys": [],
        "created_at": "2026-12-11T00:00:00Z",
        "expires_at": "2026-12-11T00:15:00Z",
        "tool_call_id": "phubreq1",
    }

    def fake_stream(**kwargs):
        async def gen():
            kwargs["token_counts"]["approval_pending"] = True
            yield {
                "event": "tool_start",
                "data": json.dumps(
                    {
                        "tool_call_id": "phubreq1",
                        "tool_name": "workspace_exec",
                        "arguments": {"command": "rm -rf build"},
                    }
                ),
            }
            yield {
                "event": "chat_approval_required",
                "data": json.dumps(
                    {**pending, "type": "function_approval_request"}
                ),
            }

        return gen()

    monkeypatch.setattr(runner, "_run_agent_stream", fake_stream)

    events = [
        event
        async for event in runner.run_agent_stream(
            session_data={
                "id": "sess-1",
                "tenant_id": "tenant-1",
                "is_temporary": False,
            },
            user_message="clean the build",
            db=MagicMock(),
            current_user=None,
            message_id="assistant-msg-1",
            run_id="run-1",
        )
    ]

    names = [event.get("event") for event in events]
    assert "chat_approval_required" in names
    terminal = next(event for event in events if event.get("event") == "run_terminal")
    payload = json.loads(terminal["data"])
    assert payload["outcome"] == "paused"
    assert payload["persisted"] is True
    assert payload["message_id"] == "assistant-msg-1"
