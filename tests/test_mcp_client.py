import asyncio
import json
import unittest
from unittest import mock

from mcp_aggregator import mcp_client
from mcp_aggregator.mcp_client import call_remote_tool, fetch_remote_tools

# Fails a test instead of hanging the suite if a deadline is not enforced.
GUARD = 10.0


class FakeMcpServer:
    """A minimal streamable-HTTP MCP server with controllable misbehaviour."""

    def __init__(self, html: bool = False, pages: dict | None = None) -> None:
        self.html = html
        # cursor (None for the first page) -> (tool names, next cursor)
        self.pages = pages or {None: (["a"], None)}
        self.list_calls = 0

    async def __aenter__(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/mcp"

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            length = next(
                (int(line.split(":")[1]) for line in head.split("\r\n") if line.startswith("content-length:")), 0
            )
            body = await reader.readexactly(length)
            if self.html:
                self._reply(writer, "200 OK", "text/html", b"<html></html>")
            elif not head.startswith("post"):
                self._reply(writer, "405 Method Not Allowed", "text/plain", b"")
            else:
                await self._rpc(json.loads(body), writer)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    @staticmethod
    def _reply(writer: asyncio.StreamWriter, status: str, ctype: str, body: bytes) -> None:
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode() + body
        )

    async def _rpc(self, msg: dict, writer: asyncio.StreamWriter) -> None:
        if "id" not in msg:
            self._reply(writer, "202 Accepted", "application/json", b"")
            return
        if msg["method"] == "tools/call":
            # Keep-alives arrive more often than any read timeout; the answer never does.
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            while True:
                writer.write(b": ping\n\n")
                await writer.drain()
                await asyncio.sleep(0.05)
        if msg["method"] == "initialize":
            result = {
                "protocolVersion": msg["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        else:
            self.list_calls += 1
            names, cursor = self.pages[(msg.get("params") or {}).get("cursor")]
            result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}
            if cursor:
                result["nextCursor"] = cursor
        payload = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode()
        self._reply(writer, "200 OK", "application/json", payload)


class DeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def test_call_times_out_although_the_stream_stays_alive(self) -> None:
        async with FakeMcpServer() as url:
            result = await asyncio.wait_for(call_remote_tool(url, {}, "slow", timeout=0.5), GUARD)
        self.assertTrue(result.isError)
        self.assertIn("Timed out (0.5s)", result.content[0].text)

    async def test_raise_errors_raises_the_timeout(self) -> None:
        async with FakeMcpServer() as url:
            with self.assertRaises(BaseException) as ctx:
                await asyncio.wait_for(call_remote_tool(url, {}, "slow", timeout=0.5, raise_errors=True), GUARD)
        self.assertTrue(mcp_client.is_timeout_error(mcp_client.leaf_exceptions(ctx.exception)))

    async def test_fetch_fails_on_an_endpoint_that_never_speaks_mcp(self) -> None:
        loop = asyncio.get_running_loop()
        async with FakeMcpServer(html=True) as url:
            start = loop.time()
            with self.assertRaises((Exception, BaseExceptionGroup)):
                await asyncio.wait_for(fetch_remote_tools(url, {}, read_timeout=0.5), GUARD)
            self.assertLess(loop.time() - start, GUARD / 2)


class PaginationTest(unittest.IsolatedAsyncioTestCase):
    async def _names(self, server: FakeMcpServer) -> list[str]:
        async with server as url:
            info = await asyncio.wait_for(fetch_remote_tools(url, {}), GUARD)
        return [t["name"] for t in info.tools]

    async def test_every_page_is_read(self) -> None:
        server = FakeMcpServer(pages={None: (["a"], "p2"), "p2": (["b"], "p3"), "p3": (["c"], None)})
        self.assertEqual(await self._names(server), ["a", "b", "c"])

    async def test_repeated_cursor_ends_the_loop(self) -> None:
        server = FakeMcpServer(pages={None: (["a"], "x"), "x": (["b"], "x")})
        self.assertEqual(await self._names(server), ["a", "b"])
        self.assertEqual(server.list_calls, 2)

    async def test_page_limit_ends_the_loop(self) -> None:
        pages: dict = {None: (["t0"], "1")}
        pages.update({str(i): ([f"t{i}"], str(i + 1)) for i in range(1, 10)})
        with mock.patch.object(mcp_client, "MAX_TOOL_PAGES", 3):
            self.assertEqual(await self._names(FakeMcpServer(pages=pages)), ["t0", "t1", "t2"])


if __name__ == "__main__":
    unittest.main()
