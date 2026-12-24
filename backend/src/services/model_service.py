# =============================================================================
# PH Agent Hub — Model Service (CRUD)
# =============================================================================

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.exceptions import ConflictError, NotFoundError, ValidationError
from ..db.orm.embed_configs import EmbedConfig
from ..db.orm.model_role_bindings import ModelRoleBinding
from ..db.orm.models import Model
from ..db.orm.groups import ModelGroup, UserGroupMember
from ..db.orm.sessions import Session
from ..db.orm.users import User
from ..db.orm.skills import Skill
from ..db.orm.messages import Message


async def list_models(
    db: AsyncSession,
    tenant_id: str | None = None,
    user_id: str | None = None,
    *,
    search: str | None = None,
    provider: str | None = None,
    enabled: bool | None = None,
    is_public: bool | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    page: int | None = None,
    page_size: int = 25,
) -> tuple[list[Model], int]:
    """Return models with optional filtering, sorting, and pagination.

    When user_id is provided, only returns models where:
    - is_public=True, OR
    - the model is assigned to a group the user belongs to
    """
    stmt = select(Model)
    if tenant_id is not None:
        stmt = stmt.where(Model.tenant_id == tenant_id)

    if user_id is not None:
        # Subquery: group IDs the user belongs to
        user_group_subq = (
            select(ModelGroup.model_id)
            .join(UserGroupMember, UserGroupMember.group_id == ModelGroup.group_id)
            .where(UserGroupMember.user_id == user_id)
        )
        stmt = stmt.where(
            or_(
                Model.is_public == True,  # noqa: E712
                Model.id.in_(user_group_subq),
            )
        )

    if provider is not None:
        stmt = stmt.where(Model.provider == provider)
    if enabled is not None:
        stmt = stmt.where(Model.enabled == enabled)
    if is_public is not None:
        stmt = stmt.where(Model.is_public == is_public)

    from ..core.pagination import apply_search, apply_sorting, paginate
    stmt = apply_search(
        stmt, search,
        [Model.name, Model.model_id, Model.provider],
    )
    stmt = apply_sorting(
        stmt, sort_by, sort_dir,
        column_map={
            "name": Model.name,
            "provider": Model.provider,
            "enabled": Model.enabled,
            "created_at": Model.created_at,
            "max_tokens": Model.max_tokens,
        },
        default_sort=Model.created_at,
    )

    return await paginate(db, stmt, page=page, page_size=page_size)


async def get_model_by_id(db: AsyncSession, model_id: str) -> Model | None:
    """Look up a model by primary key."""
    result = await db.execute(select(Model).where(Model.id == model_id))
    return result.scalar_one_or_none()


async def create_model(
    db: AsyncSession,
    tenant_id: str,
    name: str,
    provider: str,
    api_key: str,
    base_url: str | None = None,
    enabled: bool = True,
    is_public: bool = False,
    max_tokens: int = 4096,
    temperature: float = 0.7,
    thinking_enabled: bool = False,
    reasoning_effort: str | None = None,
    follow_up_questions_enabled: bool = False,
    model_id: str | None = None,
    context_length: int | None = None,
    input_price_per_1m: float | None = None,
    output_price_per_1m: float | None = None,
    cache_hit_price_per_1m: float | None = None,
    auto_route_eligible: bool = True,
    supports_vision: bool = False,
) -> Model:
    """Create a new model. api_key is transparently encrypted by the ORM.

    For Ollama models, api_key is auto-filled with "ollama" when empty
    (Ollama does not require authentication but the column is non-nullable).
    """
    provider_name = (provider or "").strip().lower()

    # Auto-fill API key for local/placeholder providers.
    if provider_name == "ollama" and not api_key:
        api_key = "ollama"
    elif provider_name in {"customendpoint", "custom_endpoint", "custom-endpoint"} and not api_key:
        api_key = "customendpoint"
    elif provider_name in {"customendpoint", "custom_endpoint", "custom-endpoint"} and not api_key.strip():
        api_key = "customendpoint"

    if provider_name in {"customendpoint", "custom_endpoint", "custom-endpoint"} and not (base_url or "").strip():
        raise ValidationError(
            "Custom endpoint provider requires a base_url like 'http://127.0.0.1:1919/v1/chat/completions'"
        )

    model = Model(
        tenant_id=tenant_id,
        name=name,
        model_id=model_id,
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        enabled=enabled,
        is_public=is_public,
        max_tokens=max_tokens,
        temperature=temperature,
        thinking_enabled=thinking_enabled,
        reasoning_effort=reasoning_effort,
        follow_up_questions_enabled=follow_up_questions_enabled,
        auto_route_eligible=auto_route_eligible,
        supports_vision=supports_vision,
        context_length=context_length,
        input_price_per_1m=input_price_per_1m,
        output_price_per_1m=output_price_per_1m,
        cache_hit_price_per_1m=cache_hit_price_per_1m,
    )
    db.add(model)
    await db.commit()
    await db.refresh(model)
    return model


async def update_model(db: AsyncSession, model_id: str, **fields) -> Model:
    """Update a model's fields. Raises NotFoundError if missing.

    For Ollama models, api_key is auto-filled with "ollama" when empty
    (Ollama does not require authentication but the column is non-nullable).
    """
    model = await get_model_by_id(db, model_id)
    if model is None:
        raise NotFoundError("Model not found")

    # Determine effective provider: use the incoming value if provided,
    # otherwise fall back to the current provider from DB.
    provider = fields.get("provider", model.provider)
    provider_name = (provider or "").strip().lower()

    if "api_key" in fields and not fields["api_key"] and provider_name == "ollama":
        fields["api_key"] = "ollama"
    if "api_key" in fields and not fields["api_key"] and provider_name in {"customendpoint", "custom_endpoint", "custom-endpoint"}:
        fields["api_key"] = "customendpoint"
    if provider_name in {"customendpoint", "custom_endpoint", "custom-endpoint"}:
        base_url = fields.get("base_url", model.base_url)
        if not (base_url or "").strip():
            raise ValidationError(
                "Custom endpoint provider requires a base_url like 'http://127.0.0.1:1919/v1/chat/completions'"
            )

    for key, value in fields.items():
        if hasattr(model, key):
            setattr(model, key, value)

    await db.commit()
    await db.refresh(model)
    return model


def _model_session_filter(model_id: str):
    """SQL predicate matching sessions that use *model_id*.

    A session uses a model when the model is its current selection or when
    the session contains at least one message attributed to that model.
    """
    message_exists = (
        select(Message.id)
        .where(
            Message.session_id == Session.id,
            Message.model_id == model_id,
        )
        .exists()
    )
    return or_(Session.selected_model_id == model_id, message_exists)


async def _count_model_sessions(db: AsyncSession, model: Model) -> int:
    """Count the tenant's sessions that use *model*."""
    result = await db.execute(
        select(func.count())
        .select_from(Session)
        .where(
            Session.tenant_id == model.tenant_id,
            _model_session_filter(model.id),
        )
    )
    return int(result.scalar_one())


async def _model_delete_snapshot(
    db: AsyncSession, model: Model
) -> tuple[list[str], dict]:
    """Return the session IDs and reference counts for deleting *model*."""
    from .run_registry import get_runs

    result = await db.execute(
        select(Session.id).where(
            Session.tenant_id == model.tenant_id,
            _model_session_filter(model.id),
        )
    )
    session_ids = list(result.scalars().all())

    message_count = 0
    if session_ids:
        message_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(Message)
                    .where(Message.session_id.in_(session_ids))
                )
            ).scalar_one()
        )

    model_message_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(Message)
                .where(Message.model_id == model.id)
            )
        ).scalar_one()
    )
    role_binding_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(ModelRoleBinding)
                .where(ModelRoleBinding.model_id == model.id)
            )
        ).scalar_one()
    )
    embed_config_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(EmbedConfig)
                .where(EmbedConfig.default_model_id == model.id)
            )
        ).scalar_one()
    )

    leases = await get_runs(session_ids) if session_ids else {}

    return session_ids, {
        "sessions": len(session_ids),
        "messages": message_count,
        "model_messages": model_message_count,
        "role_bindings": role_binding_count,
        "embed_configs": embed_config_count,
        "running_sessions": len(leases),
    }


async def get_model_delete_impact(db: AsyncSession, model_id: str) -> dict:
    """Return what deleting *model_id* would remove or clear."""
    model = await get_model_by_id(db, model_id)
    if model is None:
        raise NotFoundError("Model not found")
    _, impact = await _model_delete_snapshot(db, model)
    return impact


async def delete_model(
    db: AsyncSession,
    model_id: str,
    *,
    clear_session_refs: bool = True,
) -> None:
    """Delete a model by ID. Raises NotFoundError if missing.

    Clears references first: role bindings, embed-config defaults, model
    groups, and — unless the caller has already deleted the affected sessions
    — session selections, user/skill defaults, and message model attribution.
    """
    model = await get_model_by_id(db, model_id)
    if model is None:
        raise NotFoundError("Model not found")

    if clear_session_refs:
        # Clear selected_model_id in sessions that reference this model
        await db.execute(
            update(Session)
            .where(Session.selected_model_id == model_id)
            .values(selected_model_id=None)
        )

        # Clear model_id in messages that reference this model
        await db.execute(
            update(Message)
            .where(Message.model_id == model_id)
            .values(model_id=None)
        )

    # Clear default_model_id in users that reference this model
    await db.execute(
        update(User)
        .where(User.default_model_id == model_id)
        .values(default_model_id=None)
    )

    # Clear default_model_id in skills that reference this model
    await db.execute(
        update(Skill)
        .where(Skill.default_model_id == model_id)
        .values(default_model_id=None)
    )

    # Remove model from any assigned groups
    await db.execute(
        ModelGroup.__table__.delete().where(ModelGroup.model_id == model_id)
    )

    # Remove workflow role bindings (FK to models.id)
    await db.execute(
        ModelRoleBinding.__table__.delete().where(
            ModelRoleBinding.model_id == model_id
        )
    )

    # Embed/widget configs keep their row but lose the deleted default model
    await db.execute(
        update(EmbedConfig)
        .where(EmbedConfig.default_model_id == model_id)
        .values(default_model_id=None)
    )

    await db.delete(model)
    await db.commit()


async def delete_model_with_sessions(
    db: AsyncSession,
    model_id: str,
    *,
    actor_user_id: str,
    actor_tenant_id: str,
    allow_session_deletion: bool,
    expected_sessions: int | None = None,
) -> dict:
    """Delete *model_id* after deleting every session that uses it.

    ``allow_session_deletion`` must be true when matching sessions exist;
    without it the caller gets a 409 before anything is written.  The
    optional ``expected_sessions`` is the count the administrator confirmed in
    the UI; a mismatch aborts so a stale confirmation cannot delete unseen
    conversations.  Running sessions abort the operation without cancellation.
    """
    from .session_service import delete_sessions_batch

    model = await get_model_by_id(db, model_id)
    if model is None:
        raise NotFoundError("Model not found")

    session_ids, impact = await _model_delete_snapshot(db, model)

    if impact["sessions"] and not allow_session_deletion:
        raise ConflictError(
            f"This model is used by {impact['sessions']} session(s). "
            "Confirm deleting those sessions with the model.",
            extra={"code": "model_sessions_attached", **impact},
        )
    if expected_sessions is not None and impact["sessions"] != expected_sessions:
        raise ConflictError(
            "The number of sessions using this model changed from "
            f"{expected_sessions} to {impact['sessions']}. Review and retry.",
            extra={"code": "model_sessions_changed", **impact},
        )
    if impact["running_sessions"]:
        raise ConflictError(
            f"{impact['running_sessions']} session(s) using this model are "
            "currently running. Stop them before deleting the model.",
            extra={
                "code": "sessions_running",
                "sessions": impact["running_sessions"],
            },
        )

    if session_ids:
        await delete_sessions_batch(
            db=db,
            session_ids=session_ids,
            user_id=actor_user_id,
            tenant_id=actor_tenant_id,
            admin_override=True,
            cancel_busy=False,
        )

    # A session could have been created after the snapshot.  Do not delete the
    # model while any reference remains; the admin can retry.
    remaining = await _count_model_sessions(db, model)
    if remaining:
        raise ConflictError(
            f"{remaining} session(s) using this model could not be deleted. "
            "Stop any running sessions and retry.",
            extra={
                "code": "sessions_not_deleted",
                "sessions": remaining,
            },
        )

    try:
        await delete_model(db, model_id, clear_session_refs=False)
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "The model is still in use by a session. Retry after stopping it.",
            extra={"code": "model_in_use"},
        ) from exc

    return {
        "deleted_sessions": impact["sessions"],
        "deleted_messages": impact["messages"],
        "role_bindings": impact["role_bindings"],
        "embed_configs": impact["embed_configs"],
    }
