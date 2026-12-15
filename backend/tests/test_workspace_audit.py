"""Unit tests for the remote-workspace audit writer (Issue #694)."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from src.services import workspace_audit

pytestmark = [pytest.mark.unit]


async def test_command_payload_has_no_env_or_output_body(monkeypatch):
    async def fake_write(**kwargs):
        return kwargs["payload"]

    monkeypatch.setattr(workspace_audit, "_write", fake_write)
    payload = await workspace_audit.record_command(
        actor_user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        connection={
            "id": "conn-1",
            "name": "Dev box",
            "host": "dev.example.com",
            "root_path": "/srv/app",
        },
        tool_name="workspace_exec",
        remote_tool="exec",
        command="rm -rf build",
        cwd="sub",
        result="executed",
        exit_code=0,
        duration_ms=12,
        cancelled=False,
        output_bytes=3,
        truncated=False,
        approved_by_user_id="user-1",
        approved_by_email="u@example.com",
        approved_by_name="User",
        approval_id="req-1",
        token_id="token-1",
    )
    encoded = json.dumps(payload)
    assert "SECRET" not in encoded
    assert "stdout" not in encoded
    assert payload["command"] == "rm -rf build"
    assert payload["connection"]["id"] == "conn-1"
    assert payload["approved_by"]["user_id"] == "user-1"
    assert payload["token_id"] == "token-1"
    assert payload["exit_code"] == 0
    assert payload["duration_ms"] == 12


async def test_long_command_is_capped_and_hashed(monkeypatch):
    async def fake_write(**kwargs):
        return kwargs["payload"]

    monkeypatch.setattr(workspace_audit, "_write", fake_write)
    monkeypatch.setattr(workspace_audit.settings, "WORKSPACE_AUDIT_COMMAND_MAX_CHARS", 10)
    payload = await workspace_audit.record_command(
        actor_user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        connection={"id": "conn-1"},
        tool_name="workspace_exec",
        remote_tool="exec",
        command="0123456789abcdef",
        cwd=None,
        result="executed",
    )
    assert payload["command"] == "0123456789"
    assert payload["command_truncated"] is True
    assert payload["command_sha256"]


async def test_write_payload_has_no_content(monkeypatch):
    async def fake_write(**kwargs):
        return kwargs["payload"]

    monkeypatch.setattr(workspace_audit, "_write", fake_write)
    payload = await workspace_audit.record_write(
        actor_user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        connection={"id": "conn-1"},
        path="a.txt",
        bytes_written=8,
        mode="0644",
        sha256="a" * 64,
        result="executed",
    )
    encoded = json.dumps(payload)
    assert "content" not in payload
    assert "a.txt" in encoded
    assert payload["sha256"] == "a" * 64


async def test_payload_records_access_level_and_workspace_path(monkeypatch):
    async def fake_write(**kwargs):
        return kwargs["payload"]

    monkeypatch.setattr(workspace_audit, "_write", fake_write)
    payload = await workspace_audit.record_command(
        actor_user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        connection={
            "id": "conn-1",
            "name": "Dev box",
            "host": "dev.example.com",
            "root_path": "/srv/app",
            "access": "workspace",
            "workspace_path": "projects/repo",
        },
        tool_name="workspace_exec",
        remote_tool="exec",
        command="make build",
        cwd=None,
        result="executed",
    )
    assert payload["connection"]["access"] == "workspace"
    assert payload["connection"]["workspace_path"] == "projects/repo"


async def test_payload_records_error_detail_only_when_set(monkeypatch):
    async def fake_write(**kwargs):
        return kwargs["payload"]

    monkeypatch.setattr(workspace_audit, "_write", fake_write)
    common = dict(
        actor_user_id="user-1",
        tenant_id="tenant-1",
        session_id="sess-1",
        run_id="run-1",
        connection={"id": "conn-1"},
        tool_name="workspace_exec",
        remote_tool="exec",
        command="make build",
        cwd=None,
        result="failed",
        error_code="approval_state_error",
    )
    plain = await workspace_audit.record_command(**common)
    assert "error_detail" not in plain

    detailed = await workspace_audit.record_command(
        **common, error_detail="RuntimeError: db down"
    )
    assert detailed["error_detail"] == "RuntimeError: db down"
    assert detailed["error_code"] == "approval_state_error"

    capped = await workspace_audit.record_command(**common, error_detail="x" * 900)
    assert len(capped["error_detail"]) == 300
