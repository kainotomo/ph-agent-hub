# =============================================================================
# PH Agent Hub — Sub-agent child providers (Issue #760)
# =============================================================================
# A delegated child is an in-process MAF ``Agent`` built on a model role by
# default: that is the ``hub`` provider.  This module turns that seam into a
# registry, so a persona can name a backend other than the hub's own child:
#
#   hub   — the in-process MAF child (``tools/subagent.py::_run_child``)
#   a2a   — a remote A2A agent skill (reuses the existing A2A client stack)
#
# Every provider advertises its ``capabilities``.  The caller validates the
# request against them *before* a child is created, so an unsupported
# combination is a named ``provider_unsupported`` refusal, never a
# half-started run (the DeepSeek Harness provider seam contract).
#
# Isolation: the hub provider runs inside the parent's helper / Landlock root;
# an external provider runs **outside** that confinement (a remote peer, or a
# CLI on the workspace host in a later phase).  ``run_location`` and
# ``permission_policy`` say so explicitly.
# =============================================================================

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

logger = logging.getLogger(__name__)

#: Provider name of the hub's own in-process MAF child.
PROVIDER_HUB = "hub"
#: Provider name of the remote A2A peer provider.
PROVIDER_A2A = "a2a"

#: The provider a persona runs on when its config names none.
DEFAULT_PROVIDER = PROVIDER_HUB


def normalise_provider(value: Any) -> str:
    """Return the provider name a persona asks for (default the hub child).

    An unknown or malformed value is returned as-is (lower-cased) so the
    capability check reports it as an unsupported provider instead of silently
    falling back to the hub provider.
    """
    text = str(value or "").strip().lower()
    return text or DEFAULT_PROVIDER


@dataclass(frozen=True)
class ProviderCapabilities:
    """What a child provider can enforce (advertised before the child runs).

    ``depth_limit`` is ``True`` when the hub counts the provider's delegation
    hops (``maxDepth`` belongs to the hub's tree budget) and ``False`` when the
    provider manages its own recursion budget (DeepSeek Harness:
    ``maxDepth: provider-managed``).
    """

    #: Can the provider constrain the child's answer to a JSON Schema?
    output_schema: bool = False
    #: Does the hub's maxDepth budget apply to what this provider spawns?
    depth_limit: bool = True
    #: Can the hub hand the provider a filtered tool list?
    tool_filter: bool = True
    #: Does the child see the parent conversation (fork)?
    inherits_parent_context: bool = True
    #: Where the child actually runs (documented, never guessed).
    run_location: str = "hub-process"
    #: What stands in for a human approval prompt, if anything.
    permission_policy: str = "session-access"

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_schema": self.output_schema,
            "depth_limit": self.depth_limit,
            "tool_filter": self.tool_filter,
            "inherits_parent_context": self.inherits_parent_context,
            "run_location": self.run_location,
            "permission_policy": self.permission_policy,
        }


@dataclass
class ChildRequest:
    """Everything a provider needs to run one delegated child."""

    task: str
    config: dict
    child: Any
    session_id: str
    tenant_id: str
    session_data: dict | None = None
    parent_call_id: str = ""
    grant: str = "off"
    bus: Any = None
    parent_temperature: float = 0.7
    child_pool: list = field(default_factory=list)
    omitted: list = field(default_factory=list)
    approval_withheld: list = field(default_factory=list)


@dataclass
class ChildResult:
    """What a provider returns for one child run."""

    text: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    steps: int = 0
    duration_ms: int = 0
    error: str | None = None
    reason: str | None = None
    external_id: str | None = None


class SubagentProvider(Protocol):
    """The contract every child provider implements."""

    name: str
    capabilities: ProviderCapabilities

    async def run(self, request: ChildRequest) -> ChildResult:  # pragma: no cover
        ...

    async def close(self) -> None:  # pragma: no cover
        ...


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, SubagentProvider] = {}


def register_provider(provider: SubagentProvider, *, replace: bool = False) -> None:
    """Register *provider* under its ``name``."""
    name = str(getattr(provider, "name", "") or "").strip().lower()
    if not name:
        raise ValueError("provider.name must be a non-empty string")
    if name in _REGISTRY and not replace:
        raise ValueError(f"provider '{name}' is already registered")
    _REGISTRY[name] = provider


def unregister_provider(name: str) -> bool:
    """Remove a provider (used by tests); returns whether one was removed."""
    return _REGISTRY.pop(str(name or "").strip().lower(), None) is not None


def get_provider(name: Any) -> SubagentProvider | None:
    """Return the provider registered under *name*, or ``None``."""
    return _REGISTRY.get(str(name or "").strip().lower())


def provider_names() -> tuple[str, ...]:
    """The names of every registered provider."""
    return tuple(sorted(_REGISTRY))


def capabilities_for(name: Any) -> ProviderCapabilities | None:
    """Capabilities of *name*, or ``None`` when the provider is unknown."""
    provider = get_provider(name)
    return getattr(provider, "capabilities", None) if provider is not None else None


# ---------------------------------------------------------------------------
# Capability validation — always before the child starts
# ---------------------------------------------------------------------------


def capability_problem(
    capabilities: ProviderCapabilities | None, *, output_schema: bool = False
) -> str | None:
    """Return the first capability the request needs but the provider lacks.

    ``None`` means the request is supported.  Only one capability is checked
    today (structured answers); a later one adds a branch here, so every
    caller reports the same named reason.
    """
    if capabilities is None:
        return "provider"
    if output_schema and not capabilities.output_schema:
        return "output_schema"
    return None


_CAPABILITY_TEXT = {
    "output_schema": "a structured answer (output_schema)",
    "provider": "the requested child provider",
}


def unsupported_message(provider_name: str, problem: str) -> str:
    """The human/model-readable refusal for a capability mismatch."""
    wanted = _CAPABILITY_TEXT.get(problem, problem)
    return (
        f"Subagent provider '{provider_name}' does not support {wanted}, so "
        "the delegation was refused before the child started."
    )


# ---------------------------------------------------------------------------
# The hub provider (in-process MAF child)
# ---------------------------------------------------------------------------


class HubProvider:
    """The hub's own in-process child — its ``run`` is the ``_run_child`` body.

    The persona path calls :func:`~..tools.subagent._run_child` directly for
    this provider (it streams its own ``subagent_*`` events); this class only
    carries the capability advertisement and a ``run`` that forwards to that
    same function, so a caller may treat every provider uniformly.
    """

    name = PROVIDER_HUB
    capabilities = ProviderCapabilities(
        output_schema=True,
        depth_limit=True,
        tool_filter=True,
        inherits_parent_context=True,
        run_location="hub-process",
        permission_policy="session-access",
    )

    async def run(self, request: ChildRequest) -> ChildResult:  # pragma: no cover
        from ..tools import subagent as subagent_mod

        text, usage = await subagent_mod._run_child(
            tool=request.config.get("_tool_row"),
            delegate_name=str(request.config.get("_delegate_name") or ""),
            config=request.config,
            task=request.task,
            child_pool=request.child_pool,
            omitted=request.omitted,
            session_id=request.session_id,
            tenant_id=request.tenant_id,
            session_data=request.session_data,
            parent_call_id=request.parent_call_id,
            bus=request.bus,
            parent_temperature=request.parent_temperature,
            grant=request.grant,
            approval_withheld=request.approval_withheld,
            child=request.child,
        )
        return ChildResult(
            text=text,
            tokens_in=int((usage or {}).get("tokens_in") or 0),
            tokens_out=int((usage or {}).get("tokens_out") or 0),
        )

    async def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# The A2A provider (a remote agent skill — Phase 2 of Issue #760)
# ---------------------------------------------------------------------------


class A2aProvider:
    """Run a delegated child as a call to a remote A2A agent skill.

    The remote agent brings its own tools, model and policies, so it sits
    **outside** the hub's confinement: the persona's `workspace_grant` does not
    apply (``tool_filter``/``inherits_parent_context`` are both ``False``), the
    hub's depth budget does not count its recursion (``depth_limit`` is
    ``False`` — provider-managed), and a structured answer cannot be enforced
    (``output_schema`` is ``False``, so a persona that asks for both is refused
    before any work starts).

    Permission policy is the remote peer's own: the operator opts in by naming
    this provider on the persona, and the run is audited as
    ``subagent.external_run``.
    """

    name = PROVIDER_A2A
    capabilities = ProviderCapabilities(
        output_schema=False,
        depth_limit=False,
        tool_filter=False,
        inherits_parent_context=False,
        run_location="remote-agent",
        permission_policy="remote-agent-policy",
    )

    async def run(self, request: ChildRequest) -> ChildResult:  # pragma: no cover
        import time

        started = time.monotonic()
        config = request.config or {}
        server_id = str(config.get("a2a_server_id") or "").strip()
        skill_id = str(config.get("skill_id") or "").strip()
        skill_name = str(
            config.get("skill_name")
            or getattr(request.child, "persona_name", "")
            or "a2a"
        )
        if not server_id or not skill_id:
            return ChildResult(
                error=(
                    "The a2a child provider needs 'a2a_server_id' and "
                    "'skill_id' in the persona config."
                ),
                reason="provider_config",
            )

        from ..core.config import settings
        from ..core.exceptions import ServiceUnavailableError
        from ..core.encryption import decrypt
        from ..db.base import AsyncSessionLocal
        from ..db.orm.a2a_servers import A2aServer
        from ..services.a2a_client import send_message_resilient

        async with AsyncSessionLocal() as db:
            server = await db.get(A2aServer, server_id)
            if server is None or not getattr(server, "enabled", False):
                return ChildResult(
                    error=(
                        f"A2A server '{server_id}' is missing or disabled, so "
                        "the delegated child could not run."
                    ),
                    reason="provider_config",
                )
            try:
                text = await self._send(
                    server=server,
                    skill_id=skill_id,
                    skill_name=skill_name,
                    task=request.task,
                    session_id=request.session_id,
                    tenant_id=request.tenant_id,
                    db=db,
                    settings=settings,
                    decrypt=decrypt,
                    send_message_resilient=send_message_resilient,
                    service_unavailable=ServiceUnavailableError,
                )
            except Exception as exc:  # noqa: BLE001 - reported to the parent
                logger.warning(
                    "A2A child provider failed server=%s skill=%s: %s",
                    server_id,
                    skill_id,
                    exc,
                    exc_info=True,
                )
                return ChildResult(
                    error=f"A2A child provider failed: {exc}",
                    reason="provider_error",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

        duration_ms = int((time.monotonic() - started) * 1000)
        await _audit_external_run(
            request,
            provider=PROVIDER_A2A,
            target_id=server_id,
            payload={
                "skill_id": skill_id,
                "duration_ms": duration_ms,
                "ok": bool(text),
            },
        )
        return ChildResult(text=text or "", duration_ms=duration_ms)

    async def _send(
        self,
        *,
        server: Any,
        skill_id: str,
        skill_name: str,
        task: str,
        session_id: str,
        tenant_id: str,
        db: Any,
        settings: Any,
        decrypt: Any,
        send_message_resilient: Any,
        service_unavailable: Any,
    ) -> str:
        import json
        import uuid

        import httpx

        from a2a.client import ClientConfig, ClientFactory
        from a2a.types import (
            Message as A2AMessage,
            Part,
            Role,
            SendMessageConfiguration,
            SendMessageRequest,
        )

        headers: dict[str, str] = {}
        if getattr(server, "headers", None):
            try:
                headers = json.loads(decrypt(server.headers))
            except Exception:
                logger.warning("A2A headers could not be decrypted for %s", server.id)
        if getattr(server, "auth_token", None):
            try:
                token = decrypt(server.auth_token)
            except Exception:
                token = None
            if token and getattr(server, "auth_scheme", "") in ("bearer", "api_key"):
                headers.setdefault("Authorization", f"Bearer {token}")

        connect = server.timeout_connect_seconds
        if connect is None:
            connect = settings.A2A_DEFAULT_TIMEOUT_CONNECT_SECONDS
        read = server.timeout_read_seconds
        if read is None:
            read = settings.A2A_DEFAULT_TIMEOUT_READ_SECONDS
        httpx_client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect, read=read),
            headers=headers,
        )
        try:
            config = ClientConfig(
                streaming=False,
                polling=True,
                httpx_client=httpx_client,
                supported_protocol_bindings=[server.protocol_binding],
            )
            factory = ClientFactory(config)
            client = await factory.create_from_url(
                url=server.url.rstrip("/"),
                relative_card_path=server.agent_card_path,
                resolver_http_kwargs={"headers": headers},
            )
            part = Part()
            part.text = task
            msg = A2AMessage()
            msg.message_id = str(uuid.uuid4())
            msg.role = Role.ROLE_USER
            msg.parts.append(part)
            request = SendMessageRequest()
            request.message.CopyFrom(msg)
            cached_card = getattr(server, "agent_card_cache", None) or {}
            output_modes = cached_card.get("defaultOutputModes") or []
            if output_modes:
                block = SendMessageConfiguration()
                block.accepted_output_modes.extend(output_modes)
                request.configuration.CopyFrom(block)
            parts, _log = await send_message_resilient(
                server=server,
                a2a_client=client,
                send_message_request=request,
                skill_id=skill_id,
                skill_name=skill_name,
                session_id=session_id,
                tenant_id=tenant_id,
                db=db,
            )
            return "\n".join(parts or [])
        finally:
            try:
                await httpx_client.aclose()
            except Exception:
                logger.debug("A2A httpx client close failed", exc_info=True)

    async def close(self) -> None:
        return None


async def _audit_external_run(
    request: ChildRequest, *, provider: str, target_id: str, payload: dict
) -> None:
    """Write the audit row for an out-of-process child run (Issue #760).

    Best effort: an audit failure never changes the tool result, exactly like
    the workspace audit writer.  The action is ``subagent.external_run`` so the
    admin can see which external children ran, for which session and by whom.
    """
    try:
        from ..agents import workspace_gate
        from ..db.base import AsyncSessionLocal
        from ..services import audit_service

        ctx = workspace_gate.current_context()
        actor_user_id = (
            getattr(ctx, "user_id", None)
            if ctx is not None
            else None
        ) or (request.session_data or {}).get("user_id") or ""
        if not actor_user_id:
            return
        async with AsyncSessionLocal() as db:
            actor = await audit_service.resolve_audit_actor(db, actor_user_id)
            if actor is None:
                return
            await audit_service.write_audit_log(
                db,
                actor=actor,
                action="subagent.external_run",
                target_type="subagent_provider",
                target_id=target_id,
                payload={
                    "provider": provider,
                    "session_id": request.session_id,
                    "run_id": getattr(ctx, "run_id", None) if ctx is not None else None,
                    "parent_call_id": request.parent_call_id,
                    "persona": getattr(request.child, "persona_name", ""),
                    "child_id": getattr(request.child, "child_id", ""),
                    **payload,
                },
                tenant_id=request.tenant_id or actor.tenant_id,
            )
    except Exception:  # noqa: BLE001 - audit must never fail the run
        logger.warning("subagent.external_run audit write failed", exc_info=True)


# ---------------------------------------------------------------------------
# Built-in registration
# ---------------------------------------------------------------------------

register_provider(HubProvider())
register_provider(A2aProvider())
