# =============================================================================
# PH Agent Hub — MCP Tool Callable Builder
# =============================================================================
# Given a Tool ORM record with type="mcp", resolves the associated MCP
# server config and returns MAF tool callables that can be passed to an
# Agent.
# =============================================================================

import json
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_framework import MCPStreamableHTTPTool

from ..core.encryption import decrypt
from ..core.exceptions import NotFoundError
from ..db.orm.mcp_servers import McpServer
from ..db.orm.tools import Tool

logger = logging.getLogger(__name__)


async def build_mcp_tool_callables(
    db: AsyncSession,
    tool: Tool,
    tenant_id: str,
    session_id: str = "",
    cleanup_clients: list | None = None,
    allowed_tool_names: list[str] | None = None,
    user_id: str = "",
) -> list:
    """Build MAF callables for an MCP tool.

    Given a Tool record with type="mcp", loads the associated McpServer
    config, connects to it, and returns the discovered FunctionTool
    instances.

    Returns a list with a single MCPStreamableHTTPTool (or equivalent)
    whose .functions attribute contains the individual MCP-discovered
    callables.  The agent runner flattens these via .extend().

    NOTE: Connection is NOT established here — the caller (runner.py)
    is responsible for calling .connect() before the agent run and
    .close() after, via the cleanup_clients mechanism.

    The session's active MCP tool names are passed explicitly by the caller;
    ``tool.config`` is read-only input for this function.
    """
    if cleanup_clients is None:
        cleanup_clients = []

    config = tool.config or {}
    if config.get("connection_id") and not config.get("mcp_server_id"):
        # Issue #693 — a workspace connection is bound to the session.  The
        # execution plane is enabled by default; when enabled, build one
        # ssh-stdio MCP tool for the helper, otherwise return no callables
        # instead of warning about a missing MCP server.
        from ..core.config import settings

        if not settings.WORKSPACE_REMOTE_EXECUTION_ENABLED:
            logger.debug(
                "Workspace execution plane is disabled; tool %s stays idle", tool.id
            )
            return []
        from .workspace import build_workspace_mcp_tool

        return await build_workspace_mcp_tool(
            db,
            tool,
            tenant_id,
            user_id=user_id,
            session_id=session_id,
            cleanup_clients=cleanup_clients,
        )

    mcp_server_id = config.get("mcp_server_id")
    if not mcp_server_id:
        logger.warning("MCP tool %s has no mcp_server_id in config", tool.id)
        return []

    # Load the McpServer record
    result = await db.execute(
        select(McpServer).where(McpServer.id == mcp_server_id)
    )
    server = result.scalar_one_or_none()
    if server is None:
        logger.warning("MCP server %s not found for tool %s", mcp_server_id, tool.id)
        return []

    if not server.enabled:
        logger.info("MCP server %s is disabled, skipping tool %s", server.name, tool.id)
        return []

    # Decrypt headers for auth
    headers = {}
    if server.headers:
        try:
            headers = json.loads(decrypt(server.headers))
        except Exception:
            logger.warning("Failed to decrypt headers for MCP server %s", server.id)

    # Decrypt env vars for stdio
    env = {}
    if server.env_vars:
        try:
            env = json.loads(decrypt(server.env_vars))
        except Exception:
            logger.warning("Failed to decrypt env_vars for MCP server %s", server.id)

    mcp_tool_name = config.get("tool_name", tool.name)

    # Restrict this server connection to the tools active in the session.
    # The list is passed explicitly so resolving tools never mutates the
    # shared Tool row (Issue #613). Empty/None falls back to the server's
    # own allow-list.
    common_kwargs = {
        "name": server.name,
        "allowed_tools": allowed_tool_names or server.allowed_tools,
        "approval_mode": "never_require",
    }

    if server.transport == "streamable_http":
        # Create an httpx client with headers baked in, so auth is sent
        # during the initial connect() handshake (not just call_tool).
        import httpx
        http_client = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(30.0, read=300.0),
            headers=headers,
        )
        if cleanup_clients is not None:
            cleanup_clients.append(http_client)
        mcp_tool = MCPStreamableHTTPTool(
            **common_kwargs,
            url=server.url,
            http_client=http_client,
            header_provider=lambda _ctx: headers,
        )
    elif server.transport == "websocket":
        from agent_framework import MCPWebsocketTool
        mcp_tool = MCPWebsocketTool(
            **common_kwargs,
            url=server.url,
        )
    elif server.transport == "stdio":
        from agent_framework import MCPStdioTool
        mcp_tool = MCPStdioTool(
            **common_kwargs,
            command=server.command,
            args=server.args or [],
            env=env,
        )
    else:
        logger.warning("Unsupported MCP transport: %s", server.transport)
        return []

    # The MCP tool will be connected by the runner's lifecycle management
    return [mcp_tool]
