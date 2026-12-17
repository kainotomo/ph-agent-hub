# =============================================================================
# PH Agent Hub — Tool Service (CRUD)
# =============================================================================

from sqlalchemy import select, or_, delete
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.exceptions import NotFoundError, ValidationError
from ..core.config import settings
from ..agents.workflows.roles import MODEL_ROLES, is_role_reference
from ..db.orm.groups import ToolGroup, UserGroupMember
from ..db.orm.tools import Tool
from ..db.orm.skills import SkillAllowedTool
from ..db.orm.sessions import SessionActiveTool
from ..db.orm.user_tool_preferences import UserToolPreference

#: Issue #757 — sanity bound for a subagent persona's ``max_depth``.  The
#: effective ceiling is always ``min(persona, SUBAGENT_MAX_DEPTH)``.
_SUBAGENT_MAX_DEPTH_LIMIT = 10

VALID_TOOL_TYPES = {
    "erpnext", "membrane", "custom", "datetime", "web_search",
    "fetch_url", "weather", "calculator", "wikipedia", "rss_feed",
    "currency_exchange", "market_overview", "etf_data", "stock_data",
    "stock_screener", "portfolio", "sec_filings", "pdf_extractor",
    "code_interpreter", "sql_query", "document_generation", "browser",
    "rag_search", "github", "calendar", "image_generation",
    "slack", "email", "mcp", "tasks", "a2a", "subagent",
    "file_list", "memory",
}

TOOL_TYPE_TO_CATEGORY = {
    "currency_exchange": "financial",
    "market_overview": "financial",
    "etf_data": "financial",
    "stock_data": "financial",
    "stock_screener": "financial",
    "portfolio": "financial",
    "sec_filings": "financial",
    "pdf_extractor": "web",
    "web_search": "web",
    "fetch_url": "web",
    "rss_feed": "web",
    "wikipedia": "web",
    "erpnext": "enterprise",
    "membrane": "enterprise",
    "calculator": "utility",
    "datetime": "utility",
    "weather": "utility",
    "custom": "custom",
    "code_interpreter": "utility",
    "sql_query": "enterprise",
    "document_generation": "utility",
    "browser": "web",
    "rag_search": "web",
    "github": "devops",
    "calendar": "productivity",
    "tasks": "productivity",
    "image_generation": "creative",
    "slack": "communication",
    "email": "communication",
    "mcp": "mcp",
    "a2a": "communication",
    "subagent": "agents",
    "file_list": "system",
    "memory": "system",
}


def derive_tool_category(tool_type: str) -> str:
    """Map tool type to category. Unknown types fall back to general."""
    return TOOL_TYPE_TO_CATEGORY.get(tool_type, "general")


def is_workspace_tool(tool) -> bool:
    """Return True for the managed Tool row of a remote workspace connection.

    Workspace tools carry ``type="mcp"`` and ``config={"connection_id": ...}``.
    They are created/deleted by the workspace service and are never activated
    manually, so the generic tool UIs must ignore or refuse them (Issue #692).
    """

    if getattr(tool, "type", None) != "mcp":
        return False
    config = getattr(tool, "config", None)
    return isinstance(config, dict) and bool(config.get("connection_id"))


async def list_tools(
    db: AsyncSession,
    tenant_id: str | None = None,
    user_id: str | None = None,
    *,
    search: str | None = None,
    type: str | None = None,
    category: str | None = None,
    enabled: bool | None = None,
    is_public: bool | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    page: int | None = None,
    page_size: int = 25,
) -> tuple[list[Tool], int]:
    """Return tools with optional filtering, sorting, and pagination.

    When user_id is provided, only returns tools where:
    - is_public=True, OR
    - the tool is assigned to a group the user belongs to
    """
    stmt = select(Tool)
    if tenant_id is not None:
        stmt = stmt.where(Tool.tenant_id == tenant_id)

    if user_id is not None:
        # Subquery: tool IDs assigned to groups the user belongs to
        user_group_subq = (
            select(ToolGroup.tool_id)
            .join(UserGroupMember, UserGroupMember.group_id == ToolGroup.group_id)
            .where(UserGroupMember.user_id == user_id)
        )
        stmt = stmt.where(
            or_(
                Tool.is_public == True,  # noqa: E712
                Tool.id.in_(user_group_subq),
            )
        )

    if type is not None:
        stmt = stmt.where(Tool.type == type)
    if category is not None:
        stmt = stmt.where(Tool.category == category)
    if enabled is not None:
        stmt = stmt.where(Tool.enabled == enabled)
    if is_public is not None:
        stmt = stmt.where(Tool.is_public == is_public)

    from ..core.pagination import apply_search, apply_sorting, paginate
    stmt = apply_search(
        stmt, search,
        [Tool.name, Tool.type],
    )
    stmt = apply_sorting(
        stmt, sort_by, sort_dir,
        column_map={
            "name": Tool.name,
            "type": Tool.type,
            "category": Tool.category,
            "enabled": Tool.enabled,
            "created_at": Tool.created_at,
        },
        default_sort=Tool.created_at,
    )

    return await paginate(db, stmt, page=page, page_size=page_size)


def _validate_subagent_config(config: dict | None) -> None:
    """Validate the ``config`` payload of a ``subagent`` tool row.

    A subagent persona must declare the child's system prompt and the
    model role it runs on.  ``tool_deny`` is deliberately *not* validated
    against tool names: the child's tool set is the parent session's
    resolved pool minus this list, so denying an absent tool is a no-op.

    Raises:
        ValidationError: If the config is missing or malformed.
    """
    if not isinstance(config, dict):
        raise ValidationError(
            "Subagent tools require a config object with 'instructions' "
            "and 'model_role'."
        )

    instructions = config.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise ValidationError(
            "Subagent config requires a non-empty 'instructions' string."
        )

    model_role = config.get("model_role")
    if not isinstance(model_role, str) or not model_role:
        raise ValidationError(
            "Subagent config requires a non-empty 'model_role' string."
        )
    if not is_role_reference(model_role) or model_role not in MODEL_ROLES:
        raise ValidationError(
            f"Subagent 'model_role' must be one of the declared model roles "
            f"({', '.join(sorted(MODEL_ROLES))}); got '{model_role}'."
        )

    tool_deny = config.get("tool_deny")
    if tool_deny is not None:
        if not isinstance(tool_deny, list) or not all(
            isinstance(item, str) and item for item in tool_deny
        ):
            raise ValidationError(
                "Subagent 'tool_deny' must be a list of non-empty strings."
            )

    temperature = config.get("temperature")
    if temperature is not None:
        if (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not 0 <= float(temperature) <= 2
        ):
            raise ValidationError(
                "Subagent 'temperature' must be a number between 0 and 2."
            )

    timeout_s = config.get("timeout_s")
    if timeout_s is not None:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, int)
            or timeout_s <= 0
        ):
            raise ValidationError(
                "Subagent 'timeout_s' must be a positive integer."
            )

    workspace_grant = config.get("workspace_grant")
    if workspace_grant is not None:
        # Issue #730 — ``inherit`` (the default when the key is absent) runs
        # the child at the session's own access level, capped by it.
        if workspace_grant not in ("inherit", "off", "write", "full"):
            raise ValidationError(
                "Subagent 'workspace_grant' must be one of: "
                "inherit, off, write, full."
            )

    max_steps = config.get("max_steps")
    if max_steps is not None:
        ceiling = int(getattr(settings, "AGENT_MAX_STEPS_CEILING", 500))
        if (
            isinstance(max_steps, bool)
            or not isinstance(max_steps, int)
            or not 1 <= max_steps <= ceiling
        ):
            raise ValidationError(
                f"Subagent 'max_steps' must be an integer between 1 and {ceiling}."
            )

    max_depth = config.get("max_depth")
    if max_depth is not None:
        # Issue #757 — a persona's own depth ceiling; the global
        # SUBAGENT_MAX_DEPTH stays the hard ceiling at run time.
        if (
            isinstance(max_depth, bool)
            or not isinstance(max_depth, int)
            or not 1 <= max_depth <= _SUBAGENT_MAX_DEPTH_LIMIT
        ):
            raise ValidationError(
                "Subagent 'max_depth' must be an integer between 1 and "
                f"{_SUBAGENT_MAX_DEPTH_LIMIT}."
            )

    output_schema = config.get("output_schema")
    if output_schema is not None:
        # Issue #759 — a persona may require a structured (JSON) answer; the
        # schema must describe an object with at least one property, because
        # the child delivers its answer as the ``structured_output`` tool's
        # arguments.
        from ..agents.structured_output import schema_problems

        problem = schema_problems(output_schema)
        if problem is not None:
            raise ValidationError(f"Subagent 'output_schema' {problem}.")

    provider = config.get("provider")
    if provider is not None:
        # Issue #760 — a persona may run its child on a registered provider
        # other than the hub's own in-process child.  It must name one the hub
        # knows, declare the config that provider needs, and not ask for a
        # capability the provider does not advertise.
        from ..agents.subagent_providers import (
            PROVIDER_A2A,
            capability_problem,
            capabilities_for,
            normalise_provider,
            provider_names,
            unsupported_message,
        )

        if not isinstance(provider, str) or not provider.strip():
            raise ValidationError(
                "Subagent 'provider' must be a non-empty provider name "
                f"({', '.join(provider_names())})."
            )
        provider_name = normalise_provider(provider)
        if capabilities_for(provider_name) is None:
            raise ValidationError(
                f"Unknown subagent provider '{provider}'. Available: "
                f"{', '.join(provider_names())}."
            )
        if provider_name == PROVIDER_A2A:
            for key in ("a2a_server_id", "skill_id"):
                value = config.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise ValidationError(
                        f"Subagent provider 'a2a' requires a non-empty "
                        f"'{key}' string."
                    )
        problem = capability_problem(
            capabilities_for(provider_name),
            output_schema=output_schema is not None,
        )
        if problem is not None:
            raise ValidationError(unsupported_message(provider_name, problem))

    history_mode = config.get("history_mode")
    if history_mode is not None:
        # Issue #756 — ``none`` (default) is today's empty-conversation child;
        # ``prefix`` seeds it with the parent conversation before this turn.
        if history_mode not in ("none", "prefix"):
            raise ValidationError(
                "Subagent 'history_mode' must be one of: none, prefix."
            )

    include_session_context = config.get("include_session_context")
    if include_session_context is not None and not isinstance(
        include_session_context, bool
    ):
        raise ValidationError(
            "Subagent 'include_session_context' must be a boolean."
        )


async def get_tool_by_id(db: AsyncSession, tool_id: str) -> Tool | None:
    """Look up a tool by primary key."""
    result = await db.execute(select(Tool).where(Tool.id == tool_id))
    return result.scalar_one_or_none()


async def create_tool(
    db: AsyncSession,
    tenant_id: str,
    name: str,
    type: str,
    config: dict | None = None,
    code: str | None = None,
    description: str | None = None,
    enabled: bool = True,
    is_public: bool | None = None,
    approval_required: bool = False,
) -> Tool:
    """Create a new tool. Raises ValidationError if type is invalid.

    ``is_public`` defaults to True for subagent personas (Issue #635) and to
    False for every other tool type.  An explicit value always wins.
    """
    if type not in VALID_TOOL_TYPES:
        raise ValidationError(
            f"Invalid tool type '{type}'. "
            f"Must be one of: {', '.join(sorted(VALID_TOOL_TYPES))}"
        )

    if type == "subagent":
        _validate_subagent_config(config)

    if is_public is None:
        is_public = type == "subagent"

    tool = Tool(
        tenant_id=tenant_id,
        name=name,
        description=description,
        type=type,
        config=config,
        code=code,
        enabled=enabled,
        is_public=is_public,
        approval_required=approval_required,
        category=derive_tool_category(type),
    )
    db.add(tool)
    await db.commit()
    await db.refresh(tool)
    return tool


async def update_tool(db: AsyncSession, tool_id: str, **fields) -> Tool:
    """Update a tool's fields. Raises NotFoundError if missing,
    ValidationError if type is invalid."""
    tool = await get_tool_by_id(db, tool_id)
    if tool is None:
        raise NotFoundError("Tool not found")

    if "type" in fields and fields["type"] not in VALID_TOOL_TYPES:
        raise ValidationError(
            f"Invalid tool type '{fields['type']}'. "
            f"Must be one of: {', '.join(sorted(VALID_TOOL_TYPES))}"
        )

    effective_type = fields.get("type", tool.type)
    if effective_type == "subagent":
        _validate_subagent_config(fields.get("config", tool.config))

    # Category is system-derived from type and not user-editable.
    fields.pop("category", None)

    if "type" in fields:
        fields["category"] = derive_tool_category(fields["type"])

    for key, value in fields.items():
        if hasattr(tool, key):
            setattr(tool, key, value)

    await db.commit()
    await db.refresh(tool)
    return tool


async def delete_tool(db: AsyncSession, tool_id: str) -> None:
    """Delete a tool by ID. Raises NotFoundError if missing.
    Removes all references (groups, skills, sessions, user preferences) first."""
    tool = await get_tool_by_id(db, tool_id)
    if tool is None:
        raise NotFoundError("Tool not found")

    # Remove tool from any assigned groups
    await db.execute(
        delete(ToolGroup).where(ToolGroup.tool_id == tool_id)
    )

    # Remove tool from skill allowed tools
    await db.execute(
        delete(SkillAllowedTool).where(SkillAllowedTool.tool_id == tool_id)
    )

    # Remove tool from session active tools
    await db.execute(
        delete(SessionActiveTool).where(SessionActiveTool.tool_id == tool_id)
    )

    # Remove tool from user preferences
    await db.execute(
        delete(UserToolPreference).where(UserToolPreference.tool_id == tool_id)
    )

    await db.delete(tool)
    await db.commit()
