"""MCP proxy server that exposes meta-tools for indirect tool access."""

import contextlib
import json
import logging
from typing import Any, Callable

import httpx
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.routing import Mount

from mcp_aggregator.mcp_client import _USE_DEFAULT, build_auth_headers, call_remote_tool
from mcp_aggregator.registry import NAMESPACE_SEP, RegisteredServer, Registry

logger = logging.getLogger(__name__)

# Reserved argument key: an optional per-call timeout override (in seconds) that beacon
# strips before forwarding to the remote tool. Absent → global default; 0 → no timeout;
# > 0 → that many seconds. Works on both the `call` meta-tool and direct tool calls.
RESERVED_TIMEOUT_KEY = "__beacon_timeout"

# Beacon-to-Beacon plumbing: returns the whole registry as JSON so another
# Beacon can flatten it. Deliberately NOT advertised in list_tools — an LLM has
# no use for it and it would cost context on every session.
REGISTRY_TOOL_NAME = "beacon_registry"

# Resolves a server to the httpx auth flow to use for it (OAuth), or None.
AuthResolver = Callable[[Any], "httpx.Auth | None"]


def pop_timeout(arguments: dict[str, Any] | None) -> tuple[Any, dict[str, Any] | None]:
    """Pop RESERVED_TIMEOUT_KEY out of a tool's arguments.

    Returns (timeout, cleaned_arguments) where timeout is:
      - _USE_DEFAULT  → no override present (use the global default)
      - None          → explicit "no timeout" (__beacon_timeout == 0)
      - float (> 0)   → that many seconds
    Invalid/negative values are ignored (treated as no override).
    """
    if not isinstance(arguments, dict) or RESERVED_TIMEOUT_KEY not in arguments:
        return _USE_DEFAULT, arguments
    cleaned = dict(arguments)
    raw = cleaned.pop(RESERVED_TIMEOUT_KEY)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring non-numeric %s=%r", RESERVED_TIMEOUT_KEY, raw)
        return _USE_DEFAULT, cleaned
    if val == 0:
        return None, cleaned  # explicit no-timeout
    if val < 0:
        logger.warning("Ignoring negative %s=%r", RESERVED_TIMEOUT_KEY, raw)
        return _USE_DEFAULT, cleaned
    return val, cleaned

META_TOOLS = [
    types.Tool(
        name="overview",
        description="List all available tools across discovered MCP servers with names and short descriptions.",
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="tool_doc",
        description="Get the full schema and description for a specific tool.",
        inputSchema={
            "type": "object",
            "properties": {
                "tool_name": {
                    "type": "string",
                    "description": "Namespaced tool name, e.g. 'mock-notes__create_note'",
                },
            },
            "required": ["tool_name"],
        },
    ),
    types.Tool(
        name="server_doc",
        description="Get the full schema and description for all tools on a specific server.",
        inputSchema={
            "type": "object",
            "properties": {
                "server_name": {
                    "type": "string",
                    "description": "Server name as shown in overview, e.g. 'mock-notes'",
                },
            },
            "required": ["server_name"],
        },
    ),
    types.Tool(
        name="call",
        description=(
            "Call a tool on a discovered MCP server. To override the timeout for a single "
            "call, include '__beacon_timeout' (seconds) inside 'arguments': 0 means no "
            "timeout, a positive number sets that many seconds; omit it for the default."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tool_name": {
                    "type": "string",
                    "description": "Namespaced tool name, e.g. 'mock-notes__create_note'",
                },
                "arguments": {
                    "type": "object",
                    "description": (
                        "Arguments to pass to the tool. May include the reserved key "
                        "'__beacon_timeout' (seconds; 0 = no timeout) which beacon strips "
                        "before forwarding."
                    ),
                    "additionalProperties": True,
                },
            },
            "required": ["tool_name"],
        },
    ),
]


async def _dispatch(
    srv: RegisteredServer,
    tool_name: str,
    arguments: dict[str, Any] | None,
    timeout: Any = _USE_DEFAULT,
    display_name: str | None = None,
    auth_for: AuthResolver | None = None,
) -> types.CallToolResult:
    """Route a tool call to a discovered or external server using its configured URL/headers."""
    url = srv.endpoint_url()
    headers = dict(srv.headers) if srv.headers else build_auth_headers(srv.auth)
    auth = auth_for(srv) if auth_for is not None else None

    if srv.auth_required:
        # Fail fast instead of queueing behind an OAuth flow: the SDK provider
        # holds its context lock for the whole authorization, including the wait
        # for a human, so a call issued now could block for minutes.
        return types.CallToolResult(
            content=[types.TextContent(
                type="text",
                text=(
                    f"Cannot call {display_name or tool_name}: server {srv.name!r} is not "
                    "authorized. Connect it from the Beacon UI first."
                ),
            )],
            isError=True,
        )

    if srv.federated_via:
        # The server lives behind another Beacon: wrap the call in that Beacon's
        # `call` meta-tool, re-namespaced to the name it uses over there.
        inner_args = dict(arguments or {})
        if timeout is not _USE_DEFAULT:
            # Give the remote the same bound we're using, or it applies its own
            # default and gives up while we are still waiting.
            inner_args[RESERVED_TIMEOUT_KEY] = 0 if timeout is None else timeout
        return await call_remote_tool(
            url,
            headers,
            "call",
            {"tool_name": f"{srv.remote_name}{NAMESPACE_SEP}{tool_name}", "arguments": inner_args},
            timeout=timeout,
            display_name=display_name,
            auth=auth,
        )

    return await call_remote_tool(
        url, headers, tool_name, arguments, timeout=timeout, display_name=display_name, auth=auth
    )


def _unknown_tool(registry: Registry, tool_name: str) -> types.CallToolResult:
    """The error for a tool name no server has, with the closest real names."""
    text = f"Unknown tool: {tool_name}. {registry.unknown_tool_hint(tool_name)}"
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)


async def _call_resolved(
    registry: Registry,
    srv: RegisteredServer,
    tool_name: str,
    arguments: dict[str, Any] | None,
    display_name: str,
    auth_for: AuthResolver | None,
) -> types.CallToolResult:
    """Dispatch a call, adding "did you mean" to its error if the name is not listed.

    The call is forwarded even when the server does not list the tool: a server's
    announced catalog can trail the real one (a restart, a slimmed announce), and
    refusing would break a call that works. Only when the remote fails and the name
    is not in its catalog is the closest-name hint appended, so the caller can
    correct a guessed name instead of concluding the capability does not exist.
    """
    timeout, arguments = pop_timeout(arguments)
    result = await _dispatch(
        srv, tool_name, arguments, timeout, display_name=display_name, auth_for=auth_for
    )
    if result.isError and not registry.is_announced(srv, tool_name):
        hint = f"{display_name} is not in {srv.name}'s tool list. {registry.unknown_tool_hint(display_name)}"
        result.content = [*result.content, types.TextContent(type="text", text=hint)]
    return result


def _create_mcp_server(
    registry: Registry, auth_for: AuthResolver | None = None
) -> StreamableHTTPSessionManager:
    """Build the MCP server and return its session manager."""
    server = Server(
        name="mcp-aggregator",
        version="0.1.0",
        instructions=registry.get_instructions(),
    )

    # The SDK reads `server.instructions` when it builds the InitializationOptions
    # for each request (create_initialization_options is called per request). Refresh
    # it there so the `initialize` response always reflects the current registry +
    # user annotations, instead of a snapshot taken at construction time.
    _orig_init_opts = server.create_initialization_options

    def _init_opts(*args, **kwargs):
        server.instructions = registry.get_instructions()
        return _orig_init_opts(*args, **kwargs)

    server.create_initialization_options = _init_opts

    @server.list_tools()
    async def handle_list_tools() -> list[types.Tool]:
        server.instructions = registry.get_instructions()
        tools = list(META_TOOLS)
        for t in registry.get_direct_tools():
            tools.append(
                types.Tool(
                    name=t["name"],
                    description=t.get("description", ""),
                    inputSchema=t.get("inputSchema", {"type": "object", "properties": {}}),
                )
            )
        return tools

    @server.call_tool()
    async def handle_call_tool(name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
        arguments = arguments or {}

        if name == REGISTRY_TOOL_NAME:
            # Federation endpoint for another Beacon. Unadvertised on purpose.
            return types.CallToolResult(
                content=[types.TextContent(
                    type="text", text=json.dumps(registry.export_registry())
                )],
            )

        if name == "overview":
            overview = registry.get_overview_text()
            if not overview:
                overview = "No servers discovered yet."
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=overview)],
            )

        if name == "tool_doc":
            tool_name = arguments.get("tool_name", "")
            doc = registry.get_tool_doc(tool_name)
            if doc is None:
                return _unknown_tool(registry, tool_name)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(doc, indent=2))],
            )

        if name == "server_doc":
            server_name = arguments.get("server_name", "")
            doc = registry.get_server_doc(server_name)
            if doc is None:
                close = registry.suggest_servers(server_name)
                hint = (
                    "Did you mean: " + ", ".join(close) + "?"
                    if close
                    else "Call overview for the list of servers."
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=f"Unknown server: {server_name}. {hint}")],
                    isError=True,
                )
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(doc, indent=2))],
            )

        if name == "call":
            tool_name = arguments.get("tool_name", "")
            tool_args = arguments.get("arguments", {})
            resolved = registry.resolve_tool(tool_name)
            if resolved is None:
                return _unknown_tool(registry, tool_name)
            srv, original_name = resolved
            return await _call_resolved(
                registry, srv, original_name, tool_args, tool_name, auth_for
            )

        # Hybrid: direct tool call
        resolved = registry.resolve_tool(name)
        if resolved is None:
            return _unknown_tool(registry, name)
        srv, tool_name = resolved
        return await _call_resolved(registry, srv, tool_name, arguments, name, auth_for)

    session_manager = StreamableHTTPSessionManager(app=server, stateless=True)
    return session_manager


def create_mcp_session_manager(
    registry: Registry, auth_for: AuthResolver | None = None
) -> StreamableHTTPSessionManager:
    """Create just the session manager (for mounting into another app)."""
    return _create_mcp_server(registry, auth_for)


def create_mcp_app(registry: Registry, auth_for: AuthResolver | None = None) -> Starlette:
    """Create a standalone Starlette ASGI app serving the MCP endpoint."""
    session_manager = _create_mcp_server(registry, auth_for)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        async with session_manager.run():
            yield

    return Starlette(
        routes=[
            Mount("/mcp", app=session_manager.handle_request),
        ],
        lifespan=lifespan,
    )
