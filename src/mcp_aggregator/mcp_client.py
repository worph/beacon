"""MCP client for calling tools on remote MCP servers."""

import asyncio
import logging
import os
import re
import traceback
from dataclasses import dataclass, field
from typing import Any

import httpx
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger(__name__)

MCP_CLIENT_TIMEOUT = float(os.environ.get("MCP_CLIENT_TIMEOUT", "300"))

# Sentinel for "caller did not override the timeout" — distinct from an explicit
# None, which means "no timeout at all" (e.g. __beacon_timeout=0).
_USE_DEFAULT: Any = object()

# Upper bound on tools/list pages read from one server, so a server that always
# returns another cursor can't keep us listing forever.
MAX_TOOL_PAGES = 100

# Userinfo, then the part to keep (host and path), then query and fragment up to
# the next whitespace, less any punctuation the surrounding text put after the URL.
_URL_SECRETS = re.compile(r"://(?:[^\s/?#]*@)?([^\s?#]*)(?:[?#]\S*?(?=['\")\],;:]{0,3}(?:\s|$)))?")


def redact_urls(text: str) -> str:
    """Drop userinfo, query string and fragment from every URL in `text`.

    Some MCP endpoints carry their credential there (Beacon's own `?hash=...`).
    """
    return _URL_SECRETS.sub(r"://\1", text)


def build_auth_headers(auth: dict | None) -> dict[str, str]:
    """Build HTTP headers from an auth descriptor used by discovered servers."""
    if not auth:
        return {}
    auth_type = auth.get("type")
    if auth_type == "bearer":
        return {"Authorization": f"Bearer {auth['token']}"}
    # Fail loud: silently dropping auth leads to mystery 401s downstream.
    raise ValueError(f"unsupported auth type {auth_type!r}")


def format_exc(e: BaseException) -> str:
    """Flatten ExceptionGroup sub-exceptions into a readable string.

    anyio task groups (used inside the MCP streamable_http client) wrap failures
    in BaseExceptionGroup whose str() is the unhelpful "unhandled errors in a
    TaskGroup (N sub-exception)". Walk the group so the caller sees the real cause.

    URLs are redacted: httpx puts the full request URL in its status errors.
    """
    if isinstance(e, BaseExceptionGroup):
        inner = [format_exc(sub) for sub in e.exceptions]
        return "; ".join(inner) if inner else redact_urls(repr(e))
    msg = str(e) or repr(e)
    return f"{type(e).__name__}: {redact_urls(msg)}"


def leaf_exceptions(e: BaseException) -> list[BaseException]:
    """Flatten a (possibly nested) ExceptionGroup into its leaf exceptions."""
    if isinstance(e, BaseExceptionGroup):
        out: list[BaseException] = []
        for sub in e.exceptions:
            out.extend(leaf_exceptions(sub))
        return out
    return [e]


def is_timeout_error(leaves: list[BaseException]) -> bool:
    """True if any leaf is a read/connect timeout (httpx) or asyncio/builtin TimeoutError."""
    return any(isinstance(x, (httpx.TimeoutException, TimeoutError)) for x in leaves)


async def call_remote_tool(
    url: str,
    headers: dict[str, str],
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    timeout: Any = _USE_DEFAULT,
    display_name: str | None = None,
    auth: httpx.Auth | None = None,
    raise_errors: bool = False,
) -> types.CallToolResult:
    """Call a tool on a remote MCP server via streamable HTTP.

    `tool_name` is the bare name sent to the remote server; `display_name` is the
    namespaced name the caller used (e.g. 'blackhole__hang') and is used only in
    log/error text so a failure names the tool the caller actually invoked.

    `auth` is an optional httpx auth flow (e.g. the MCP SDK's OAuthClientProvider)
    applied on top of `headers`; it is what carries OAuth bearer tokens and their
    refresh.

    timeout semantics:
      - _USE_DEFAULT  → use MCP_CLIENT_TIMEOUT (the global default)
      - None          → no timeout (read/write/pool unbounded); only `connect` is bounded
      - float (> 0)   → that many seconds

    A failure to complete the call is returned as an `isError` result, unless
    `raise_errors` is set: then it is raised, so that an `isError` result can only
    be the remote's own answer.
    """
    label = display_name or tool_name
    safe_url = redact_urls(url)
    effective = MCP_CLIENT_TIMEOUT if timeout is _USE_DEFAULT else timeout
    logger.info("Calling %s on %s (timeout=%s)", label, safe_url, effective)
    try:
        # Keep a bounded connect timeout even when the read timeout is lifted, so a
        # dead host fails fast instead of hanging on the TCP handshake.
        connect = 10.0 if effective is None or effective >= 10.0 else effective
        http_timeout = httpx.Timeout(effective, connect=connect)
        # follow_redirects: MCP endpoints commonly redirect /mcp -> /mcp/ (Beacon
        # itself does), and a pasted URL without the trailing slash would
        # otherwise fail with a bare 307.
        async with httpx.AsyncClient(
            headers=headers, timeout=http_timeout, auth=auth, follow_redirects=True
        ) as http_client:
            async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    # The httpx timeout only covers gaps between bytes, and the
                    # transport logs its own failures without telling the waiting
                    # request, so the deadline has to be enforced here.
                    async with asyncio.timeout(effective):
                        await session.initialize()
                        return await session.call_tool(tool_name, arguments)
    except asyncio.CancelledError:
        # Genuine external cancellation (caller gone / shutdown) — never swallow it.
        raise
    except (Exception, BaseExceptionGroup) as e:
        # A read timeout cancels the streamable-HTTP stream tasks, so the failure
        # surfaces as a BaseExceptionGroup (a BaseException, NOT an Exception) wrapping
        # the real cause + sibling CancelledErrors. The old `except Exception` missed it,
        # leaking the raw "unhandled errors in a TaskGroup" string. Catch both, flatten,
        # and only re-raise if it is *purely* external cancellation (no real error).
        leaves = leaf_exceptions(e)
        if leaves and all(isinstance(x, asyncio.CancelledError) for x in leaves):
            raise
        # Not exc_info=True: the traceback repeats the exception text, URL included.
        trace = redact_urls("".join(traceback.format_exception(e))).rstrip()
        logger.error("Error calling %s on %s: %s\n%s", label, safe_url, format_exc(e), trace)
        if raise_errors:
            raise
        if is_timeout_error(leaves):
            cap = "no timeout" if effective is None else f"{effective}s"
            text = f"Timed out ({cap}) calling remote tool {label} at {safe_url}"
        else:
            text = f"Error calling remote tool {label} at {safe_url}: {format_exc(e)}"
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            isError=True,
        )


@dataclass
class RemoteInfo:
    """What a single `initialize` + `tools/list` round-trip tells us about a server."""

    instructions: str = ""
    tools: list[dict] = field(default_factory=list)
    # serverInfo from the initialize result — used to recognise that a remote is
    # itself a Beacon, so its registry can be federated instead of nested.
    server_name: str = ""

    def tool_names(self) -> set[str]:
        return {t["name"] for t in self.tools}


async def _list_all_tools(session: ClientSession, url: str) -> list[types.Tool]:
    """Read every page of `tools/list`."""
    tools: list[types.Tool] = []
    seen: set[str] = set()
    params: types.PaginatedRequestParams | None = None
    for _ in range(MAX_TOOL_PAGES):
        page = await session.list_tools(params=params)
        tools.extend(page.tools)
        cursor = page.nextCursor
        if not cursor:
            return tools
        if cursor in seen:
            logger.warning(
                "%s repeated a tools/list cursor; keeping the %d tool(s) read so far", redact_urls(url), len(tools)
            )
            return tools
        seen.add(cursor)
        params = types.PaginatedRequestParams(cursor=cursor)
    logger.warning(
        "%s has more than %d tools/list pages; keeping the first %d tool(s)",
        redact_urls(url), MAX_TOOL_PAGES, len(tools),
    )
    return tools


async def fetch_remote_tools(
    url: str,
    headers: dict[str, str],
    connect_timeout: float = 10.0,
    read_timeout: float = 30.0,
    auth: httpx.Auth | None = None,
) -> RemoteInfo:
    """Connect to a remote MCP server and return its instructions, tools and identity.

    `read_timeout` bounds the initialize exchange and the tool listing, each.
    """
    timeout = httpx.Timeout(read_timeout, connect=connect_timeout)
    async with httpx.AsyncClient(
        headers=headers, timeout=timeout, auth=auth, follow_redirects=True
    ) as http_client:
        async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                # See call_remote_tool: the httpx timeout does not bound these.
                async with asyncio.timeout(read_timeout):
                    init_result = await session.initialize()
                async with asyncio.timeout(read_timeout):
                    remote_tools = await _list_all_tools(session, url)
                tools = [
                    {
                        "name": t.name,
                        "description": t.description or "",
                        "inputSchema": t.inputSchema or {"type": "object", "properties": {}},
                    }
                    for t in remote_tools
                ]
                info = init_result.serverInfo
                return RemoteInfo(
                    instructions=init_result.instructions or "",
                    tools=tools,
                    server_name=getattr(info, "name", "") or "",
                )
