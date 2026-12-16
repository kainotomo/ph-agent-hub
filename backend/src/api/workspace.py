# =============================================================================
# PH Agent Hub — Remote Workspace Connection API (Issue #692)
# =============================================================================
# Tenant-scoped CRUD for workspace connections, per-user encrypted SSH keys,
# the named connection test, and enable/disable.  Session binding lives on the
# chat router (PUT /chat/session/{id}/workspace) because it owns the unified
# permanent/temporary session representation.
#
# Security rules enforced here and in the service:
#   * private keys and passphrases are never returned, logged or audited;
#   * only the public key/fingerprint is exposed;
#   * another user's personal connection is a 404, not a 403;
#   * shared connections are managed by tenant admins.
# =============================================================================

from dataclasses import asdict
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.dependencies import get_current_user, get_db
from ..core.exceptions import NotFoundError
from ..core.limiter import limiter
from ..db.orm.users import User as UserORM
from ..db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from ..services import audit_service, workspace_service

router = APIRouter(prefix="/workspace", tags=["workspace"])


# =============================================================================
# Schemas
# =============================================================================


def _validate_optional_fingerprint(value: str | None) -> str | None:
    """Reject a private key accidentally placed in the fingerprint field.

    The field is optional and accepts only a public ``SHA256:`` fingerprint.
    Keeping a generous max_length lets this validator return a useful message
    for a pasted key instead of Pydantic's generic length error.
    """

    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not value.startswith("SHA256:"):
        raise ValueError(
            "host_key_fingerprint must be a public SHA256:… fingerprint, "
            "not a private SSH key"
        )
    return value


class WorkspaceConnectionCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str = Field(min_length=1, max_length=64)
    root_path: str = Field(min_length=1, max_length=1024)
    host_key_fingerprint: str | None = Field(default=None, max_length=4096)
    # Issue #695 — file-change review gate.  Admin-shared connections may not
    # select "off".
    review_mode: Literal["off", "destructive", "always"] = "destructive"
    # Issue #711 — the highest session access level this connection allows.
    max_session_access: Literal["read_only", "workspace", "full"] = "workspace"
    shared: bool = False

    @field_validator("host_key_fingerprint")
    @classmethod
    def _check_host_key_fingerprint(cls, value: str | None) -> str | None:
        return _validate_optional_fingerprint(value)


class WorkspaceConnectionUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    ssh_user: str | None = Field(default=None, min_length=1, max_length=64)
    root_path: str | None = Field(default=None, min_length=1, max_length=1024)
    host_key_fingerprint: str | None = Field(default=None, max_length=4096)
    review_mode: Literal["off", "destructive", "always"] | None = None
    # Issue #711 — the ceiling a connection puts on its sessions' access level.
    max_session_access: Literal["read_only", "workspace", "full"] | None = None

    @field_validator("host_key_fingerprint")
    @classmethod
    def _check_host_key_fingerprint(cls, value: str | None) -> str | None:
        return _validate_optional_fingerprint(value)


class WorkspaceCredentialRequest(BaseModel):
    private_key: str | None = Field(default=None, max_length=32768)
    passphrase: str | None = Field(default=None, max_length=1024)
    generate: bool = False


class WorkspaceTestRequest(BaseModel):
    trust_new_host_key: bool = False


# =============================================================================
# Issue #720 — folder browsing
# =============================================================================


class WorkspaceFolderEntryResponse(BaseModel):
    name: str
    path: str
    hidden: bool
    is_symlink: bool
    selectable: bool


class WorkspaceFolderListingResponse(BaseModel):
    ok: bool
    code: str | None = None
    message: str = ""
    connection_id: str
    root_path: str
    path: str = ""
    absolute_path: str = ""
    parent: str | None = None
    is_repo: bool = False
    file_count: int = 0
    truncated: bool = False
    entries: list[WorkspaceFolderEntryResponse] = Field(default_factory=list)


class WorkspaceConnectionResponse(BaseModel):
    id: str
    tenant_id: str
    owner_user_id: str | None
    name: str
    host: str
    port: int
    ssh_user: str
    root_path: str
    host_key_fingerprint: str | None
    enabled: bool
    review_mode: str
    # Issue #711 — the ceiling this connection puts on a session's access.
    max_session_access: str = "workspace"
    shared: bool
    can_manage: bool
    has_credential: bool
    credential_fingerprint: str | None = None
    last_used_at: datetime | None = None
    last_error: str | None = None
    # Issue #697 — state of the auto-installed remote helper.
    helper_version: str | None = None
    helper_protocol: str | None = None
    helper_sha256: str | None = None
    helper_installed_at: datetime | None = None
    helper_checked_at: datetime | None = None
    # Issue #732 — the helper build this hub expects, so the rail panel can
    # tell a stale helper from a healthy connection without an SSH probe.
    helper_expected_version: str | None = None
    helper_expected_protocol: str | None = None
    created_at: datetime
    updated_at: datetime


class WorkspaceConnectionListResponse(BaseModel):
    items: list[WorkspaceConnectionResponse]
    total: int


class WorkspaceCredentialResponse(BaseModel):
    key_type: str
    fingerprint: str
    public_key: str
    has_passphrase: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


# =============================================================================
# Helpers
# =============================================================================


def _client_ip(request: Request) -> str | None:
    return request.headers.get("X-Real-IP") or (
        request.client.host if request.client else None
    )


def _connection_response(
    connection: WorkspaceConnection,
    credential: WorkspaceConnectionCredential | None,
    user: UserORM,
) -> WorkspaceConnectionResponse:
    expected_version, expected_protocol = workspace_service.expected_helper_build()
    return WorkspaceConnectionResponse(
        id=connection.id,
        tenant_id=connection.tenant_id,
        owner_user_id=connection.owner_user_id,
        name=connection.name,
        host=connection.host,
        port=connection.port,
        ssh_user=connection.ssh_user,
        root_path=connection.root_path,
        host_key_fingerprint=connection.host_key_fingerprint,
        enabled=connection.enabled,
        review_mode=connection.review_mode or "destructive",
        max_session_access=(
            getattr(connection, "max_session_access", None) or "workspace"
        ),
        shared=workspace_service.is_shared(connection),
        can_manage=workspace_service.can_manage(connection, user),
        has_credential=credential is not None,
        credential_fingerprint=(
            credential.public_key_fingerprint if credential is not None else None
        ),
        last_used_at=connection.last_used_at,
        last_error=connection.last_error,
        helper_version=connection.helper_version,
        helper_protocol=connection.helper_protocol,
        helper_sha256=connection.helper_sha256,
        helper_installed_at=connection.helper_installed_at,
        helper_checked_at=connection.helper_checked_at,
        helper_expected_version=expected_version,
        helper_expected_protocol=expected_protocol,
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    )


async def _audit(
    db: AsyncSession,
    request: Request,
    user: UserORM,
    action: str,
    connection: WorkspaceConnection,
    payload: dict | None = None,
) -> None:
    await audit_service.write_audit_log(
        db,
        actor=user,
        action=action,
        target_type="workspace_connection",
        target_id=connection.id,
        payload=payload or {},
        tenant_id=user.tenant_id,
        ip_address=_client_ip(request),
    )


# =============================================================================
# Connection CRUD
# =============================================================================


@router.get("/connections", response_model=WorkspaceConnectionListResponse)
async def list_connections(
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List the connections visible to the caller (own + admin-shared)."""

    rows = await workspace_service.list_accessible_connections(db, current_user)
    items = [
        _connection_response(connection, credential, current_user)
        for connection, credential in rows
    ]
    return WorkspaceConnectionListResponse(items=items, total=len(items))


@router.get(
    "/connections/{connection_id}",
    response_model=WorkspaceConnectionResponse,
)
async def get_connection(
    connection_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    return _connection_response(connection, credential, current_user)


@router.post(
    "/connections",
    response_model=WorkspaceConnectionResponse,
    status_code=201,
)
async def create_connection(
    body: WorkspaceConnectionCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.create_connection(
        db,
        current_user,
        name=body.name,
        host=body.host,
        port=body.port,
        ssh_user=body.ssh_user,
        root_path=body.root_path,
        host_key_fingerprint=body.host_key_fingerprint,
        review_mode=body.review_mode,
        shared=body.shared,
        max_session_access=body.max_session_access,
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.connection_created",
        connection,
        payload={
            "name": connection.name,
            "host": connection.host,
            "port": connection.port,
            "ssh_user": connection.ssh_user,
            "root_path": connection.root_path,
            "review_mode": connection.review_mode,
            "max_session_access": connection.max_session_access,
            "shared": workspace_service.is_shared(connection),
        },
    )
    return _connection_response(connection, None, current_user)


@router.patch(
    "/connections/{connection_id}",
    response_model=WorkspaceConnectionResponse,
)
async def update_connection(
    connection_id: str,
    body: WorkspaceConnectionUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id, require_manage=True
    )
    fields = body.model_dump(exclude_unset=True)
    connection = await workspace_service.update_connection(
        db, current_user, connection, fields
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.connection_updated",
        connection,
        payload={
            "fields": sorted(fields),
            "max_session_access": connection.max_session_access,
        },
    )
    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    return _connection_response(connection, credential, current_user)


@router.post(
    "/connections/{connection_id}/enable",
    response_model=WorkspaceConnectionResponse,
)
async def enable_connection(
    connection_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id, require_manage=True
    )
    connection = await workspace_service.set_enabled(
        db, current_user, connection, True
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.connection_enabled",
        connection,
    )
    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    return _connection_response(connection, credential, current_user)


@router.post(
    "/connections/{connection_id}/disable",
    response_model=WorkspaceConnectionResponse,
)
async def disable_connection(
    connection_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id, require_manage=True
    )
    connection = await workspace_service.set_enabled(
        db, current_user, connection, False
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.connection_disabled",
        connection,
    )
    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    return _connection_response(connection, credential, current_user)


@router.delete("/connections/{connection_id}", status_code=204)
async def delete_connection(
    connection_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id, require_manage=True
    )
    name = connection.name
    await workspace_service.delete_connection(db, current_user, connection)
    await audit_service.write_audit_log(
        db,
        actor=current_user,
        action="workspace.connection_deleted",
        target_type="workspace_connection",
        target_id=connection_id,
        payload={"name": name},
        tenant_id=current_user.tenant_id,
        ip_address=_client_ip(request),
    )


# =============================================================================
# Per-user credentials
# =============================================================================


@router.get(
    "/connections/{connection_id}/credential",
    response_model=WorkspaceCredentialResponse,
)
async def get_credential(
    connection_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    if credential is None:
        raise NotFoundError("No SSH key is stored for this workspace")
    return WorkspaceCredentialResponse(
        key_type=credential.key_type,
        fingerprint=credential.public_key_fingerprint,
        public_key=workspace_service.credential_public_key(credential),
        has_passphrase=credential.passphrase is not None,
        created_at=credential.created_at,
        updated_at=credential.updated_at,
    )


@router.put(
    "/connections/{connection_id}/credential",
    response_model=WorkspaceCredentialResponse,
)
async def set_credential(
    connection_id: str,
    body: WorkspaceCredentialRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    result = await workspace_service.set_credential(
        db,
        current_user,
        connection,
        private_key=body.private_key,
        passphrase=body.passphrase,
        generate=body.generate,
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.credential_set",
        connection,
        payload={
            "key_type": result["key_type"],
            "fingerprint": result["fingerprint"],
            "generated": body.generate,
        },
    )
    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    return WorkspaceCredentialResponse(
        key_type=result["key_type"],
        fingerprint=result["fingerprint"],
        public_key=result["public_key"],
        has_passphrase=result["has_passphrase"],
        created_at=credential.created_at if credential else None,
        updated_at=credential.updated_at if credential else None,
    )


@router.delete("/connections/{connection_id}/credential", status_code=204)
async def delete_credential(
    connection_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    await workspace_service.delete_credential(db, current_user, connection)
    await _audit(
        db,
        request,
        current_user,
        "workspace.credential_deleted",
        connection,
    )


# =============================================================================
# Connection test
# =============================================================================


@router.post("/connections/{connection_id}/test")
@limiter.limit(settings.WORKSPACE_TEST_RATE_LIMIT)
async def test_connection(
    connection_id: str,
    request: Request,
    body: WorkspaceTestRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Probe the connection and return a structured, named result.

    Handshake, host key, authentication and root checks are the hard gates.
    The helper check is advisory, and the test also installs or updates the
    helper from the hub's baked artifact (Issue #697).
    """

    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    result = await workspace_service.test_connection(
        db,
        current_user,
        connection,
        trust_new_host_key=body.trust_new_host_key if body else False,
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.connection_tested",
        connection,
        payload={
            "ok": result.ok,
            "code": result.code,
            "helper_present": result.helper_present,
        },
    )
    return asdict(result)


# =============================================================================
# Folder browsing (Issue #720)
# =============================================================================


def _folder_listing_response(
    connection: WorkspaceConnection,
    listing,
) -> WorkspaceFolderListingResponse:
    return WorkspaceFolderListingResponse(
        ok=listing.ok,
        code=listing.code,
        message=listing.message,
        connection_id=connection.id,
        root_path=connection.root_path,
        path=listing.path,
        absolute_path=listing.absolute_path,
        parent=listing.parent,
        is_repo=listing.is_repo,
        file_count=listing.file_count,
        truncated=listing.truncated,
        entries=[
            WorkspaceFolderEntryResponse(
                name=entry.name,
                path=entry.path,
                hidden=entry.hidden,
                is_symlink=entry.is_symlink,
                selectable=entry.selectable,
            )
            for entry in listing.entries
        ],
    )


@router.get(
    "/connections/{connection_id}/folders",
    response_model=WorkspaceFolderListingResponse,
)
@limiter.limit(settings.WORKSPACE_FOLDER_LIST_RATE_LIMIT)
async def list_folders(
    connection_id: str,
    request: Request,
    path: str = "",
    refresh: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List one level of directories inside the connection root.

    Answers HTTP 200 with a structured body (``ok``/``code``/``message``) like
    the connection test; only a missing connection (404) or a syntactically
    invalid path (422) fails the request.  Browsing is not audited.
    """

    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    if not connection.enabled:
        return _folder_listing_response(
            connection,
            workspace_service.folder_failure(
                "connection_disabled",
                "This workspace connection is disabled.",
            ),
        )

    credential = await workspace_service.get_credential(
        db, current_user, connection
    )
    if credential is None:
        return _folder_listing_response(
            connection,
            workspace_service.folder_failure(
                "credential_missing",
                "Add your SSH key for this workspace before browsing it.",
            ),
        )

    clean = workspace_service.clean_workspace_path(path)
    listing = await workspace_service.list_connection_folders(
        connection, credential, clean or "", refresh=refresh
    )
    return _folder_listing_response(connection, listing)
