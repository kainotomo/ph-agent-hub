# =============================================================================
# PH Agent Hub — Sub-agent child providers (Issue #760)
# =============================================================================
# Covers the provider seam: the registry, the capability advertisement, the
# pre-flight capability refusal (never a half-started child), the A2A peer
# provider, the external-provider dispatch inside build_subagent_delegate and
# the persona config validation.
# =============================================================================

import json
from types import SimpleNamespace

import pytest

import src.tools.subagent as subagent_mod
from src.agents.structured_output import provider_supports_structured_output
from src.agents.subagent_bus import SubagentBus, register_bus, remove_bus
from src.agents.subagent_providers import (
    PROVIDER_A2A,
    PROVIDER_HUB,
    ChildRequest,
    ChildResult,
    ProviderCapabilities,
    capability_problem,
    capabilities_for,
    get_provider,
    normalise_provider,
    provider_names,
    register_provider,
    unregister_provider,
    unsupported_message,
)
from src.core.exceptions import ValidationError
from src.services.tool_service import _validate_subagent_config
from src.tools.subagent import build_subagent_delegate

pytestmark = [pytest.mark.unit]

SESSION_ID = "sess-760"

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


# ---------------------------------------------------------------------------
# 1. Registry and capabilities
# ---------------------------------------------------------------------------


def test_builtin_providers_are_registered():
    names = provider_names()
    assert PROVIDER_HUB in names
    assert PROVIDER_A2A in names
    assert get_provider("HUB") is not None
    assert get_provider("hub") is get_provider("hub ".strip())
    assert get_provider("nope") is None


def test_normalise_provider_defaults_to_the_hub_child():
    assert normalise_provider(None) == PROVIDER_HUB
    assert normalise_provider("") == PROVIDER_HUB
    assert normalise_provider("  A2A ") == PROVIDER_A2A
    # an unknown name is preserved so the capability check reports it
    assert normalise_provider("ghost") == "ghost"


def test_hub_provider_advertises_every_capability():
    caps = capabilities_for(PROVIDER_HUB)
    assert caps is not None
    assert caps.output_schema is True
    assert caps.depth_limit is True
    assert caps.tool_filter is True
    assert caps.inherits_parent_context is True
    assert caps.run_location == "hub-process"
    assert caps.to_dict()["permission_policy"] == "session-access"


def test_a2a_provider_advertises_what_it_cannot_enforce():
    caps = capabilities_for(PROVIDER_A2A)
    assert caps is not None
    assert caps.output_schema is False
    assert caps.depth_limit is False
    assert caps.tool_filter is False
    assert caps.inherits_parent_context is False
    assert caps.run_location == "remote-agent"
    assert caps.permission_policy == "remote-agent-policy"


def test_capability_problem_reports_the_first_missing_capability():
    assert capability_problem(None) == "provider"
    assert capability_problem(capabilities_for(PROVIDER_HUB), output_schema=True) is None
    assert (
        capability_problem(capabilities_for(PROVIDER_A2A), output_schema=True)
        == "output_schema"
    )
    assert capability_problem(capabilities_for(PROVIDER_A2A)) is None


def test_unsupported_message_names_the_provider_and_the_capability():
    text = unsupported_message(PROVIDER_A2A, "output_schema")
    assert "a2a" in text
    assert "output_schema" in text
    assert "before the child started" in text
    unknown = unsupported_message("ghost", "provider")
    assert "ghost" in unknown
    assert "does not support" in unknown


def test_structured_output_capability_comes_from_the_registry():
    assert provider_supports_structured_output(PROVIDER_HUB) is True
    assert provider_supports_structured_output(None) is True
    assert provider_supports_structured_output(PROVIDER_A2A) is False
    assert provider_supports_structured_output("ghost") is False


class _FakeProvider:
    """A minimal registered provider used by the dispatch tests."""

    def __init__(self, name="fake", *, output_schema=True, result=None, raises=None):
        self.name = name
        self.capabilities = ProviderCapabilities(
            output_schema=output_schema,
            run_location="fake-location",
            permission_policy="fake-policy",
        )
        self.result = result or ChildResult(
            text="fake answer", tokens_in=11, tokens_out=3
        )
        self.raises = raises
        self.requests: list[ChildRequest] = []

    async def run(self, request: ChildRequest) -> ChildResult:
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        return self.result

    async def close(self) -> None:
        return None


@pytest.fixture
def fake_provider():
    created: list[_FakeProvider] = []

    def _make(**kwargs):
        provider = _FakeProvider(**kwargs)
        register_provider(provider, replace=True)
        created.append(provider)
        return provider

    yield _make
    for provider in created:
        unregister_provider(provider.name)


def test_registry_rejects_a_duplicate_registration(fake_provider):
    fake_provider(name="dup")
    with pytest.raises(ValueError):
        register_provider(_FakeProvider(name="dup"))
    assert unregister_provider("dup") is True
    assert unregister_provider("dup") is False
    assert get_provider("dup") is None


# ---------------------------------------------------------------------------
# 2. Persona config validation (tool_service)
# ---------------------------------------------------------------------------


def test_provider_hub_is_accepted_in_the_persona_config():
    _validate_subagent_config(
        {"instructions": "x", "model_role": "@general", "provider": "hub"}
    )


def test_unknown_provider_is_rejected():
    with pytest.raises(ValidationError) as exc:
        _validate_subagent_config(
            {"instructions": "x", "model_role": "@general", "provider": "ghost"}
        )
    assert "ghost" in str(exc.value)


def test_provider_must_be_a_non_empty_string():
    for bad in ("", "   ", 5):
        with pytest.raises(ValidationError):
            _validate_subagent_config(
                {"instructions": "x", "model_role": "@general", "provider": bad}
            )


def test_a2a_provider_needs_a_server_and_a_skill():
    base = {"instructions": "x", "model_role": "@general", "provider": "a2a"}
    _validate_subagent_config(
        {**base, "a2a_server_id": "server-1", "skill_id": "skill-1"}
    )
    for missing in ("a2a_server_id", "skill_id"):
        cfg = {**base, "a2a_server_id": "server-1", "skill_id": "skill-1"}
        cfg.pop(missing)
        with pytest.raises(ValidationError) as exc:
            _validate_subagent_config(cfg)
        assert missing in str(exc.value)


def test_a2a_provider_cannot_ask_for_a_structured_answer():
    with pytest.raises(ValidationError) as exc:
        _validate_subagent_config(
            {
                "instructions": "x",
                "model_role": "@general",
                "provider": "a2a",
                "a2a_server_id": "server-1",
                "skill_id": "skill-1",
                "output_schema": ANSWER_SCHEMA,
            }
        )
    assert "does not support" in str(exc.value)


# ---------------------------------------------------------------------------
# 3. The A2A provider itself
# ---------------------------------------------------------------------------


async def test_a2a_provider_without_config_reports_provider_config():
    provider = get_provider(PROVIDER_A2A)
    result = await provider.run(
        ChildRequest(
            task="do it",
            config={},
            child=SimpleNamespace(persona_name="Remote", child_id="child-a"),
            session_id=SESSION_ID,
            tenant_id="tenant-1",
        )
    )
    assert result.reason == "provider_config"
    assert "a2a_server_id" in (result.error or "")


# ---------------------------------------------------------------------------
# 4. Delegate dispatch (build_subagent_delegate)
# ---------------------------------------------------------------------------


class _FakeSessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture
def delegate_env(monkeypatch):
    import src.db.base as db_base
    import src.services.audit_service as audit_mod

    monkeypatch.setattr(
        db_base, "AsyncSessionLocal", lambda *a, **k: _FakeSessionCtx()
    )

    # the external-run audit writer must never be reached by a fake provider
    async def _no_actor(db, user_id):
        return None

    monkeypatch.setattr(audit_mod, "resolve_audit_actor", _no_actor)
    bus = SubagentBus(SESSION_ID)
    register_bus(SESSION_ID, bus)
    yield bus
    remove_bus(SESSION_ID)


def _persona(name="Remote", row_id="row-760", config=None, provider="fake"):
    base = {"instructions": "You delegate.", "model_role": "@general"}
    if provider is not None:
        base["provider"] = provider
    if config:
        base.update(config)
    return SimpleNamespace(
        id=row_id,
        name=name,
        description=f"{name} persona.",
        config=base,
        approval_required=False,
    )


def _ctx(call_id="call-760"):
    return SimpleNamespace(metadata={"call_id": call_id})


async def test_delegate_runs_the_named_provider_and_bills_its_usage(
    delegate_env, fake_provider
):
    provider = fake_provider()
    tool = build_subagent_delegate(
        tool=_persona(),
        tenant_id="tenant-1",
        session_id=SESSION_ID,
        pool=[],
        session_data={"id": SESSION_ID},
    )

    answer = await tool.func(_ctx(), task="Ask the peer.")

    payload = provider.requests[0]
    assert payload.task == "Ask the peer."
    assert payload.session_id == SESSION_ID
    assert payload.child.provider == "fake"
    assert "fake answer" in answer
    assert "child_id" in answer  # the #758 trailer still names the child
    assert delegate_env.total_tokens() == 14

    events = delegate_env.drain_nowait()
    start = json.loads(
        next(e["data"] for e in events if e["event"] == "subagent_start")
    )
    assert start["provider"] == "fake"
    complete = json.loads(
        next(e["data"] for e in events if e["event"] == "subagent_complete")
    )
    assert complete["provider"] == "fake"
    assert complete["tokens_in"] == 11


async def test_provider_without_a_capability_is_refused_before_the_child_starts(
    delegate_env, fake_provider
):
    provider = fake_provider(output_schema=False)
    tool = build_subagent_delegate(
        tool=_persona(config={"output_schema": ANSWER_SCHEMA}),
        tenant_id="tenant-1",
        session_id=SESSION_ID,
        pool=[],
        session_data={"id": SESSION_ID},
    )

    text = await tool.func(_ctx(), task="Give me JSON.")

    payload = json.loads(text)
    assert payload["reason"] == "provider_unsupported"
    assert "does not support" in payload["error"]
    assert provider.requests == []
    events = delegate_env.drain_nowait()
    assert not any(e["event"] == "subagent_start" for e in events)
    error = json.loads(
        next(e["data"] for e in events if e["event"] == "subagent_error")
    )
    assert error["reason"] == "provider_unsupported"


async def test_unknown_provider_is_refused_before_the_child_starts(delegate_env):
    tool = build_subagent_delegate(
        tool=_persona(provider="ghost"),
        tenant_id="tenant-1",
        session_id=SESSION_ID,
        pool=[],
        session_data={"id": SESSION_ID},
    )

    payload = json.loads(await tool.func(_ctx(), task="Hello?"))

    assert payload["reason"] == "provider_unsupported"
    assert "ghost" in payload["error"]


async def test_provider_error_becomes_a_named_failure_payload(
    delegate_env, fake_provider
):
    fake_provider(result=ChildResult(error="peer said no", reason="provider_error"))
    tool = build_subagent_delegate(
        tool=_persona(),
        tenant_id="tenant-1",
        session_id=SESSION_ID,
        pool=[],
        session_data={"id": SESSION_ID},
    )

    payload = json.loads(await tool.func(_ctx(), task="Try it."))

    assert payload["reason"] == "provider_error"
    assert "peer said no" in payload["error"]
    assert payload["child_id"]
    assert "guidance" in payload


async def test_provider_that_raises_is_reported_not_propagated(
    delegate_env, fake_provider
):
    fake_provider(raises=RuntimeError("socket closed"))
    tool = build_subagent_delegate(
        tool=_persona(),
        tenant_id="tenant-1",
        session_id=SESSION_ID,
        pool=[],
        session_data={"id": SESSION_ID},
    )

    payload = json.loads(await tool.func(_ctx(), task="Try it."))

    assert payload["reason"] == "provider_error"
    assert "socket closed" in payload["error"]


async def test_hub_persona_still_uses_the_in_process_child(delegate_env, monkeypatch):
    called: list[str] = []

    async def _run_child(**kwargs):
        called.append(kwargs["task"])
        return "hub answer", {"tokens_in": 2, "tokens_out": 1}

    monkeypatch.setattr(subagent_mod, "_run_child", _run_child)
    tool = build_subagent_delegate(
        tool=_persona(provider=None),
        tenant_id="tenant-1",
        session_id=SESSION_ID,
        pool=[],
        session_data={"id": SESSION_ID},
    )

    answer = await tool.func(_ctx(), task="Use the hub child.")

    assert called == ["Use the hub child."]
    assert answer.startswith("hub answer")


# ---------------------------------------------------------------------------
# 5. Observability of the provider (events fold, audit row)
# ---------------------------------------------------------------------------


def _ev(event_name: str, **payload):
    return {"event": event_name, "data": json.dumps(payload)}


def test_event_fold_keeps_the_child_provider():
    from src.agents.subagent_events import accumulate_subagent_event, new_state

    state = new_state()
    assert accumulate_subagent_event(
        _ev(
            "subagent_start",
            parent_call_id="call-1",
            provider="a2a",
            name="Remote",
            tool_name="delegate_to_remote",
            prompt="do it",
        ),
        state,
    )
    payload = state["subagents"]["call-1"]
    assert payload["provider"] == "a2a"

    # a start event without the field keeps the hub default
    state2 = new_state()
    accumulate_subagent_event(
        _ev("subagent_start", parent_call_id="call-2", name="Hub"), state2
    )
    assert state2["subagents"]["call-2"]["provider"] == "hub"


async def test_external_run_audit_payload_names_the_provider(monkeypatch):
    import src.services.audit_service as audit_mod
    from src.agents import subagent_providers as providers_mod

    captured: dict = {}

    class _Ctx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc_info):
            return False

    async def _actor(db, user_id):
        return SimpleNamespace(id="user-1", tenant_id="tenant-1")

    async def _write(db, **kwargs):
        captured.update(kwargs)
        return object()

    import src.db.base as db_base

    monkeypatch.setattr(db_base, "AsyncSessionLocal", lambda *a, **k: _Ctx())
    monkeypatch.setattr(audit_mod, "resolve_audit_actor", _actor)
    monkeypatch.setattr(audit_mod, "write_audit_log", _write)

    request = ChildRequest(
        task="do it",
        config={},
        child=SimpleNamespace(
            persona_name="Remote", child_id="child-a"
        ),
        session_id=SESSION_ID,
        tenant_id="tenant-1",
        session_data={"user_id": "user-1"},
        parent_call_id="call-9",
    )
    await providers_mod._audit_external_run(
        request,
        provider=PROVIDER_A2A,
        target_id="server-1",
        payload={"skill_id": "s1", "duration_ms": 12, "ok": True},
    )

    assert captured["action"] == "subagent.external_run"
    assert captured["target_type"] == "subagent_provider"
    assert captured["target_id"] == "server-1"
    body = captured["payload"]
    assert body["provider"] == PROVIDER_A2A
    assert body["session_id"] == SESSION_ID
    assert body["parent_call_id"] == "call-9"
    assert body["persona"] == "Remote"
    assert body["child_id"] == "child-a"
    assert body["skill_id"] == "s1"
