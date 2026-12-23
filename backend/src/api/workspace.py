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

import asyncio
import base64
import binascii
import json
import logging
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from typing import Literal
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from jose import JWTError
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.dependencies import get_current_user, get_db
from ..core.exceptions import NotFoundError
from ..core.jwt import decode_token
from ..core.limiter import limiter
from ..core.redis import get_temp_session
from ..db.orm.users import User as UserORM
from ..db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from ..services import (
    audit_service,
    session_service,
    tenant_service,
    user_service,
    workspace_files,
    workspace_service,
    workspace_terminals,
)
from ..core.schemas import UtcDatetime

router = APIRouter(prefix="/workspace", tags=["workspace"])
logger = logging.getLogger(__name__)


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
    # Issue #770 — the trusted agent shell opt-in (default off).
    trusted_agent_shell: bool | None = None


class WorkspaceTrustedShellRequest(BaseModel):
    trusted_agent_shell: bool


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
    # Issue #770 — whether this caller's key opted in to the trusted shell.
    credential_trusted_agent_shell: bool = False
    last_used_at: UtcDatetime | None = None
    last_error: str | None = None
    # Issue #697 — state of the auto-installed remote helper.
    helper_version: str | None = None
    helper_protocol: str | None = None
    helper_sha256: str | None = None
    helper_installed_at: UtcDatetime | None = None
    helper_checked_at: UtcDatetime | None = None
    # Issue #732 — the helper build this hub expects, so the rail panel can
    # tell a stale helper from a healthy connection without an SSH probe.
    helper_expected_version: str | None = None
    helper_expected_protocol: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime


class WorkspaceConnectionListResponse(BaseModel):
    items: list[WorkspaceConnectionResponse]
    total: int


class WorkspaceCredentialResponse(BaseModel):
    key_type: str
    fingerprint: str
    public_key: str
    has_passphrase: bool
    # Issue #770 — trusted agent shell opt-in for this key.
    trusted_agent_shell: bool = False
    created_at: UtcDatetime | None = None
    updated_at: UtcDatetime | None = None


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
        credential_trusted_agent_shell=bool(
            getattr(credential, "trusted_agent_shell", False)
        ) if credential is not None else False,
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
        trusted_agent_shell=bool(
            getattr(credential, "trusted_agent_shell", False)
        ),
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
        trusted_agent_shell=body.trusted_agent_shell,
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
        trusted_agent_shell=bool(result.get("trusted_agent_shell", False)),
        created_at=credential.created_at if credential else None,
        updated_at=credential.updated_at if credential else None,
    )


@router.patch(
    "/connections/{connection_id}/credential/trusted-shell",
    response_model=WorkspaceCredentialResponse,
)
async def set_trusted_shell(
    connection_id: str,
    body: WorkspaceTrustedShellRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Turn the trusted agent shell on or off for the caller's own key."""

    connection = await workspace_service.get_accessible_connection(
        db, current_user, connection_id
    )
    credential = await workspace_service.set_trusted_agent_shell(
        db, current_user, connection, body.trusted_agent_shell
    )
    await _audit(
        db,
        request,
        current_user,
        "workspace.credential_trusted_shell",
        connection,
        payload={"trusted_agent_shell": bool(body.trusted_agent_shell)},
    )
    return WorkspaceCredentialResponse(
        key_type=credential.key_type,
        fingerprint=credential.public_key_fingerprint,
        public_key=workspace_service.credential_public_key(credential),
        has_passphrase=credential.passphrase is not None,
        trusted_agent_shell=bool(credential.trusted_agent_shell),
        created_at=credential.created_at,
        updated_at=credential.updated_at,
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


# =============================================================================
# Session file API (Issue #733)
# =============================================================================
# Read-only list / stat / read / bytes of files inside ONE session's workspace
# root.  The root is resolved server-side from the session binding (its
# connection plus ``sessions.workspace_path``); a client path is always
# relative to it and is confined by ``workspace_files``.  Nothing here goes
# through the LLM tool channel, file contents are never logged, and reads are
# not audited — only the connection's existing ``last_error`` trail follows a
# transport failure.
# =============================================================================


class WorkspaceFileEntryResponse(BaseModel):
    name: str
    type: Literal["file", "directory", "other"]
    size: int | None = None


class WorkspaceFileListResponse(BaseModel):
    path: str
    absolute_path: str
    entries: list[WorkspaceFileEntryResponse] = Field(default_factory=list)
    truncated: bool = False


class WorkspaceFileStatResponse(BaseModel):
    path: str
    absolute_path: str
    kind: Literal["file", "directory", "other"]
    size: int | None = None
    #: Opaque equality token (mtime + size) — never persisted, never a date.
    version: str


class WorkspaceFileReadResponse(BaseModel):
    path: str
    offset: int
    text: str
    lines: int
    eof: bool
    version: str
    total_lines: int = 0
    size: int = 0


class WorkspaceFileSearchMatchResponse(BaseModel):
    path: str
    type: Literal["file", "directory"]


class WorkspaceFileSearchResponse(BaseModel):
    matches: list[WorkspaceFileSearchMatchResponse] = Field(default_factory=list)
    truncated: bool = False
    incomplete: bool = False
    limit: int


async def _session_workspace(
    db: AsyncSession, user: UserORM, session_id: str
) -> tuple[WorkspaceConnection, WorkspaceConnectionCredential, str]:
    """Resolve a session to (connection, caller's key, absolute root).

    The root belongs to the *session* binding: its connection plus
    ``sessions.workspace_path``.  A session that does not exist or belongs to
    another user is a 404 — the same answer the connection routes give, so a
    session id cannot be probed.  A session with no binding answers the named
    code ``no_workspace`` rather than ``not_found``.
    """

    session = await session_service.get_session_by_id(db, session_id)
    if session is not None:
        owner_id = session.user_id
        tenant_id = session.tenant_id
        connection_id = session.workspace_connection_id
        session_path = session.workspace_path
    else:
        temp = await get_temp_session(session_id)
        if temp is None:
            raise NotFoundError("Session not found")
        owner_id = temp.get("user_id")
        tenant_id = temp.get("tenant_id")
        connection_id = temp.get("workspace_connection_id")
        session_path = temp.get("workspace_path")

    if owner_id != user.id or tenant_id != user.tenant_id:
        raise NotFoundError("Session not found")

    if not connection_id:
        raise workspace_files.WorkspaceFileError(
            "no_workspace", "This session is not bound to a workspace."
        )

    connection = await workspace_service.get_accessible_connection(
        db, user, connection_id
    )
    if not connection.enabled:
        raise workspace_files.WorkspaceFileError(
            "connection_disabled", "This workspace connection is disabled."
        )
    credential = await workspace_service.get_credential(db, user, connection)
    if credential is None:
        raise workspace_files.WorkspaceFileError(
            "credential_missing",
            "Add your SSH key for this workspace before browsing it.",
        )
    clean_path = workspace_service.clean_workspace_path(session_path)
    return (
        connection,
        credential,
        workspace_files.absolute_root(connection.root_path, clean_path),
    )


async def _run_file_operation(db: AsyncSession, connection, operation):
    """Run one file operation, keeping ``connection.last_error`` current.

    A transport/connection failure records the named code on the connection
    row (the trail the connection test and the helper installer already
    write); a successful read clears a stale error.  File contents are never
    recorded, and a path problem (wrong code, missing file) is not a
    connection failure.
    """

    try:
        result = await operation()
    except workspace_files.WorkspaceFileError as exc:
        if exc.transport:
            note = f"{exc.code}: {exc.message}"[:1000]
            if connection.last_error != note:
                connection.last_error = note
                await db.commit()
        raise
    if connection.last_error:
        connection.last_error = None
        await db.commit()
    return result


def _content_disposition(path: str) -> str:
    """``inline`` disposition with the basename, ASCII-safe and UTF-8 aware."""

    name = path.rsplit("/", 1)[-1] or "file"
    quoted = quote(name, safe="")
    return f"inline; filename=\"{quoted}\"; filename*=UTF-8''{quoted}"


@router.get(
    "/sessions/{session_id}/files",
    response_model=WorkspaceFileListResponse,
)
@limiter.limit(settings.WORKSPACE_FILES_RATE_LIMIT)
async def list_session_files(
    session_id: str,
    request: Request,
    path: str = "",
    include_hidden: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List one directory's direct children inside the session workspace root.

    Directories first, then case-insensitive natural name order.  Entries
    starting with ``.`` are left out unless ``include_hidden=true``.  A long
    directory is cut at the server cap with ``truncated: true`` (not paged).
    """

    connection, credential, root = await _session_workspace(
        db, current_user, session_id
    )
    listing = await _run_file_operation(
        db,
        connection,
        lambda: workspace_files.list_directory(
            connection=connection,
            credential=credential,
            root_path=root,
            path=path,
            include_hidden=include_hidden,
        ),
    )
    return WorkspaceFileListResponse(
        path=listing.path,
        absolute_path=listing.absolute_path,
        entries=[
            WorkspaceFileEntryResponse(
                name=entry.name, type=entry.type, size=entry.size
            )
            for entry in listing.entries
        ],
        truncated=listing.truncated,
    )


@router.get(
    "/sessions/{session_id}/files/stat",
    response_model=WorkspaceFileStatResponse,
)
@limiter.limit(settings.WORKSPACE_FILES_RATE_LIMIT)
async def stat_session_file(
    session_id: str,
    request: Request,
    path: str = "",
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Metadata for one path inside the session workspace root.

    ``version`` is an opaque equality token so a later refresh can tell
    "unchanged" from "changed".
    """

    connection, credential, root = await _session_workspace(
        db, current_user, session_id
    )
    info = await _run_file_operation(
        db,
        connection,
        lambda: workspace_files.stat_path(
            connection=connection,
            credential=credential,
            root_path=root,
            path=path,
        ),
    )
    return WorkspaceFileStatResponse(
        path=info.path,
        absolute_path=info.absolute_path,
        kind=info.kind,
        size=info.size,
        version=info.version,
    )


@router.get(
    "/sessions/{session_id}/files/read",
    response_model=WorkspaceFileReadResponse,
)
@limiter.limit(settings.WORKSPACE_FILES_RATE_LIMIT)
async def read_session_file(
    session_id: str,
    request: Request,
    path: str = "",
    offset: int = Query(default=1, ge=1),
    limit: int | None = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """One page of lines of a UTF-8 text file inside the session workspace.

    ``offset`` is 1-based; ``limit`` above the server page size is clamped.
    A binary or non-UTF-8 file answers ``not_text`` and one above the text cap
    ``too_large`` rather than a partial or mojibake page.
    """

    connection, credential, root = await _session_workspace(
        db, current_user, session_id
    )
    page = await _run_file_operation(
        db,
        connection,
        lambda: workspace_files.read_text(
            connection=connection,
            credential=credential,
            root_path=root,
            path=path,
            offset=offset,
            limit=limit,
        ),
    )
    return WorkspaceFileReadResponse(
        path=page.path,
        offset=page.offset,
        text=page.text,
        lines=page.lines,
        eof=page.eof,
        version=page.version,
        total_lines=page.total_lines,
        size=page.size,
    )


@router.get("/sessions/{session_id}/files/bytes")
@limiter.limit(settings.WORKSPACE_FILES_RATE_LIMIT)
async def read_session_file_bytes(
    session_id: str,
    request: Request,
    path: str = "",
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
) -> Response:
    """The complete bytes of one file, under the raw-bytes cap.

    The content type comes from the suffix.  ``nosniff`` plus a sandbox CSP
    keep an SVG or HTML file from running script if it is opened directly;
    the preview renders SVG as an ``<img>`` (Issue #736).
    """

    connection, credential, root = await _session_workspace(
        db, current_user, session_id
    )
    blob = await _run_file_operation(
        db,
        connection,
        lambda: workspace_files.read_bytes(
            connection=connection,
            credential=credential,
            root_path=root,
            path=path,
        ),
    )
    return Response(
        content=blob.content,
        media_type=blob.content_type,
        headers={
            "Content-Disposition": _content_disposition(blob.path),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/sessions/{session_id}/files/search",
    response_model=WorkspaceFileSearchResponse,
)
@limiter.limit(settings.WORKSPACE_FILES_RATE_LIMIT)
async def search_session_files(
    session_id: str,
    request: Request,
    q: str = "",
    include_hidden: bool = False,
    respect_gitignore: bool = True,
    exclude: list[str] | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Search entries inside the session workspace root by name or path.

    A query with ``/`` matches workspace-relative paths, one without matches
    entry names; both are case-insensitive substrings.  The walk applies the
    repeated ``exclude`` rules (newest first as the client sends them; order
    does not change matching) and, unless ``respect_gitignore=false``, the
    ignore files.  Results are flat workspace-relative paths with
    ``type: file|directory``; ancestor directories are left for the client to
    derive.  ``truncated`` and ``incomplete`` are separate honesty flags, and
    ``limit`` is the applied result cap.
    """

    connection, credential, root = await _session_workspace(
        db, current_user, session_id
    )
    result = await _run_file_operation(
        db,
        connection,
        lambda: workspace_files.search_files(
            connection=connection,
            credential=credential,
            root_path=root,
            query=q,
            include_hidden=include_hidden,
            respect_gitignore=respect_gitignore,
            exclude=exclude or (),
        ),
    )
    return WorkspaceFileSearchResponse(
        matches=[
            WorkspaceFileSearchMatchResponse(path=match.path, type=match.type)
            for match in result.matches
        ],
        truncated=result.truncated,
        incomplete=result.incomplete,
        limit=result.limit,
    )


# =============================================================================
# Session terminal API (Issue #737)
# =============================================================================
# WebSocket transport: GET /api/workspace/sessions/{session_id}/terminal.
#
# Auth is a user JWT — the browser cannot set an Authorization header on a
# WebSocket, so it comes from ``?token=`` (an Authorization: Bearer header is
# also accepted when a non-browser client sets it).  Demo/guest tokens are not
# user JWTs and sessions in a demo tenant are refused.  Session ownership and
# the workspace binding are resolved with the same rules as the file API and
# all of that happens BEFORE any SSH connection is attempted.
#
# Server -> client: JSON control text frames (ready/exit/error) and raw PTY
# output as binary frames.  Client -> server: input / resize / close JSON
# frames.  An unexpected disconnect detaches and RETAINS the terminal so a
# reload or reconnect can reattach (Issue #738); only explicit close, process
# exit, the idle reaper or hub shutdown terminate it.
# =============================================================================


def _ws_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _ws_close_code(code: str) -> int:
    return {
        "unauthorized": 4401,
        "demo_not_allowed": 4403,
        "not_found": 4404,
        "terminal_not_found": 4404,
        "terminal_limit": 4429,
    }.get(code, 1008)


def _ws_as_int(value) -> int | None:
    if value is None or isinstance(value, bool) or isinstance(value, float):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _ws_reject(
    websocket: WebSocket,
    code: str,
    message: str,
    close_code: int,
) -> None:
    """Send a named error frame and close (never a bare close)."""

    with suppress(Exception):
        await websocket.send_text(
            json.dumps(
                {"type": "error", "code": code, "message": message},
                separators=(",", ":"),
            )
        )
    with suppress(Exception):
        await websocket.close(code=close_code)


async def _ws_authenticate(websocket: WebSocket, db: AsyncSession):
    """Resolve the caller from ?token= / Authorization: Bearer header.

    Mirrors ``get_current_user``: decode the user JWT, load the user and check
    ``is_active``.  A demo/guest token is signed with a different secret, so
    it fails ``decode_token``; the explicit ``type`` check rejects it even if
    that ever changes.
    """

    token = websocket.query_params.get("token")
    if not token:
        header = (
            websocket.headers.get("authorization")
            or websocket.headers.get("Authorization")
            or ""
        )
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
    if not token:
        return None
    try:
        payload = decode_token(token)
    except JWTError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("type") in ("guest", "demo"):
        return None
    user_id = payload.get("sub")
    if not isinstance(user_id, str) or not user_id:
        return None
    try:
        user = await user_service.get_user_by_id(db, user_id)
    except Exception:  # noqa: BLE001 - fail closed without leaking a stack
        logger.warning("Workspace terminal auth lookup failed", exc_info=True)
        return None
    if user is None or not user.is_active:
        return None
    # Impersonation tokens carry the acting admin in ``act``; mirror the
    # checks get_current_user applies to a malformed/privileged actor claim.
    act = payload.get("act")
    if act is not None:
        if not isinstance(act, dict) or not act.get("sub"):
            return None
        if user.role == "admin":
            return None
    return user


async def _handle_terminal_control(
    manager: "workspace_terminals.TerminalManager",
    terminal: "workspace_terminals.Terminal",
    attachment: "workspace_terminals.Attachment",
    text: str,
) -> bool:
    """Apply one JSON control frame; False means stop serving this socket."""

    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        await manager.close_attachment(
            terminal,
            attachment,
            error_code="bad_frame",
            message="The control frame is not valid JSON.",
        )
        return False
    if not isinstance(payload, dict):
        await manager.close_attachment(
            terminal,
            attachment,
            error_code="bad_frame",
            message="The control frame must be a JSON object.",
        )
        return False

    kind = payload.get("type")
    if kind == "input":
        encoded = payload.get("data")
        if not isinstance(encoded, str):
            await manager.close_attachment(
                terminal,
                attachment,
                error_code="bad_frame",
                message="The input frame requires base64 data.",
            )
            return False
        try:
            data = base64.b64decode(encoded.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError):
            await manager.close_attachment(
                terminal,
                attachment,
                error_code="bad_frame",
                message="The input data is not valid base64.",
            )
            return False
        result = await manager.write_input(terminal, attachment, data)
        if result == "not_writer":
            manager.notify_error(
                attachment,
                "not_writer",
                "Another attachment owns terminal input.",
            )
            return True
        if result == "input_limit":
            await manager.close_attachment(
                terminal,
                attachment,
                error_code="input_limit",
                message="The terminal input limit was exceeded.",
            )
            return False
        if result == "closed":
            await manager.close_attachment(
                terminal,
                attachment,
                error_code="terminal_not_found",
                message="The terminal is no longer available.",
                close_code=1000,
            )
            return False
        return True

    if kind == "resize":
        cols = _ws_as_int(payload.get("cols"))
        rows = _ws_as_int(payload.get("rows"))
        if cols is None or rows is None:
            await manager.close_attachment(
                terminal,
                attachment,
                error_code="bad_frame",
                message="The resize frame requires integer cols and rows.",
            )
            return False
        await manager.resize(terminal, cols, rows)
        return True

    if kind == "close":
        await manager.close_terminal(terminal, reason="client_close")
        return False

    await manager.close_attachment(
        terminal,
        attachment,
        error_code="bad_frame",
        message="Unknown terminal control frame.",
    )
    return False


async def _serve_terminal_socket(
    websocket: WebSocket,
    manager: "workspace_terminals.TerminalManager",
    terminal: "workspace_terminals.Terminal",
    attachment: "workspace_terminals.Attachment",
) -> None:
    """Read client control frames until disconnect or the sender closes."""

    while True:
        receive_task = asyncio.create_task(websocket.receive())
        done_task = asyncio.create_task(attachment.done.wait())
        try:
            finished, pending = await asyncio.wait(
                {receive_task, done_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        if done_task in finished:
            # The sender closed the socket (exit frame, named error, slow
            # consumer or explicit close).  Retrieve any completed receive
            # result so no exception is left unretrieved.
            if receive_task in finished and not receive_task.cancelled():
                with suppress(Exception):
                    receive_task.result()
            return

        message = receive_task.result()
        if message.get("type") == "websocket.disconnect":
            return
        text = message.get("text")
        if text is None:
            await manager.close_attachment(
                terminal,
                attachment,
                error_code="bad_frame",
                message="Binary client frames are not supported.",
            )
            return
        if not await _handle_terminal_control(
            manager, terminal, attachment, text
        ):
            return


@router.websocket("/sessions/{session_id}/terminal")
async def workspace_terminal_socket(
    websocket: WebSocket,
    session_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Interactive SSH PTY over WebSocket for one session's workspace."""

    await websocket.accept()
    manager = workspace_terminals.terminal_manager
    terminal = None
    attachment = None
    try:
        user = await _ws_authenticate(websocket, db)
        if user is None:
            await _ws_reject(
                websocket,
                "unauthorized",
                "Invalid or expired token.",
                4401,
            )
            return

        tenant = await tenant_service.get_tenant_by_id(db, user.tenant_id)
        if tenant is not None and bool(getattr(tenant, "is_demo", False)):
            await _ws_reject(
                websocket,
                "demo_not_allowed",
                "Terminals are not available in demo mode.",
                4403,
            )
            return

        raw_terminal_id = websocket.query_params.get("terminal_id")
        terminal_id = None
        if raw_terminal_id is not None:
            terminal_id = workspace_terminals.normalize_terminal_id(
                raw_terminal_id
            )
            if terminal_id is None:
                await _ws_reject(
                    websocket,
                    "invalid_terminal",
                    "The terminal id is not valid.",
                    1008,
                )
                return
        create = _ws_truthy(websocket.query_params.get("create"))
        cols, rows = workspace_terminals.clamp_size(
            websocket.query_params.get("cols"),
            websocket.query_params.get("rows"),
        )

        # Session ownership, workspace binding, enabled connection and the
        # caller's credential are all resolved before any SSH work.
        try:
            connection, credential, root = await _session_workspace(
                db, user, session_id
            )
        except NotFoundError:
            await _ws_reject(websocket, "not_found", "Session not found.", 4404)
            return
        except workspace_files.WorkspaceFileError as exc:
            await _ws_reject(websocket, exc.code, exc.message, 1008)
            return

        # The dependency session lives for the whole socket.  End its read
        # transaction now so it does not hold a pooled DB connection while the
        # terminal is open; expire_on_commit=False keeps the loaded objects.
        with suppress(Exception):
            await db.commit()

        try:
            terminal, _created = await manager.open_terminal(
                session_id=session_id,
                user_id=user.id,
                tenant_id=user.tenant_id,
                connection=connection,
                credential=credential,
                root=root,
                requested_id=terminal_id,
                create=create,
                cols=cols,
                rows=rows,
            )
        except workspace_terminals.TerminalError as exc:
            await _ws_reject(
                websocket, exc.code, exc.message, _ws_close_code(exc.code)
            )
            return

        try:
            attachment = await manager.attach(terminal, websocket)
        except workspace_terminals.TerminalError as exc:
            await _ws_reject(
                websocket, exc.code, exc.message, _ws_close_code(exc.code)
            )
            return

        await _serve_terminal_socket(websocket, manager, terminal, attachment)
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - never leave the browser with a bare close
        logger.exception(
            "Workspace terminal WebSocket failed (session=%s)", session_id
        )
        if attachment is not None and terminal is not None:
            # The attachment already has a sender task; route the error
            # through it instead of writing to the socket concurrently.
            with suppress(Exception):
                await manager.close_attachment(
                    terminal,
                    attachment,
                    error_code="internal_error",
                    message="The terminal failed unexpectedly.",
                    close_code=1011,
                )
        else:
            with suppress(Exception):
                await websocket.send_text(
                    json.dumps(
                        {"type": "error", "code": "internal_error"},
                        separators=(",", ":"),
                    )
                )
            with suppress(Exception):
                await websocket.close(code=1011)
    finally:
        if terminal is not None and attachment is not None:
            try:
                await manager.detach(terminal, attachment)
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.warning(
                    "Failed to detach workspace terminal attachment",
                    exc_info=True,
                )
        # The sender owns the normal close.  This only closes early-error
        # paths and unexpected failures; a second close is ignored.
        with suppress(Exception):
            await websocket.close()
