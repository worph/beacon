import asyncio
import unittest
from unittest import mock

import mcp.types as types

from mcp_aggregator import mcp_proxy
from mcp_aggregator.mcp_client import _USE_DEFAULT
from mcp_aggregator.mcp_proxy import RESERVED_TIMEOUT_KEY, _call_resolved
from mcp_aggregator.registry import RegisteredServer, Registry


def _result(text: str, is_error: bool) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=is_error)


class CallResolvedTest(unittest.TestCase):
    """_dispatch is the network collaborator; _call_resolved's routing rules are the unit."""

    def setUp(self) -> None:
        self.registry = Registry()
        self.srv = RegisteredServer("srv", "d", [{"name": "listed"}, {"name": "listed_other"}], ip="10.0.0.5", port=80)
        self.registry.replace_external_group("srv", {"srv": self.srv})

    def _call(self, srv: RegisteredServer, tool: str, result: types.CallToolResult, arguments=None):
        dispatch = mock.AsyncMock(return_value=result)
        with mock.patch.object(mcp_proxy, "_dispatch", dispatch):
            out = asyncio.run(
                _call_resolved(self.registry, srv, tool, arguments, f"{srv.name}__{tool}", None)
            )
        return out, dispatch

    def _texts(self, result: types.CallToolResult) -> list[str]:
        return [c.text for c in result.content]

    def test_unlisted_tool_is_still_forwarded_and_success_is_unchanged(self) -> None:
        out, dispatch = self._call(self.srv, "unlisted", _result("ok", False), {"x": 1})
        dispatch.assert_awaited_once()
        self.assertEqual(dispatch.await_args.args[:3], (self.srv, "unlisted", {"x": 1}))
        self.assertFalse(out.isError)
        self.assertEqual(self._texts(out), ["ok"])

    def test_unlisted_tool_that_fails_gets_hint_with_closest_names(self) -> None:
        out, _ = self._call(self.srv, "listd", _result("boom", True))
        texts = self._texts(out)
        self.assertEqual(texts[0], "boom")
        self.assertEqual(len(texts), 2)
        self.assertIn("srv__listd is not in srv's tool list", texts[1])
        self.assertIn("srv__listed", texts[1])

    def test_listed_tool_that_fails_gets_no_hint(self) -> None:
        out, _ = self._call(self.srv, "listed", _result("boom", True))
        self.assertTrue(out.isError)
        self.assertEqual(self._texts(out), ["boom"])

    def test_server_with_empty_tool_list_gets_no_hint(self) -> None:
        starting = RegisteredServer("starting", "d", [], ip="10.0.0.6", port=80)
        self.registry.replace_external_group("starting", {"starting": starting})
        out, dispatch = self._call(starting, "anything", _result("boom", True))
        dispatch.assert_awaited_once()
        self.assertEqual(self._texts(out), ["boom"])

    def test_timeout_argument_is_popped_before_forwarding(self) -> None:
        _, dispatch = self._call(self.srv, "listed", _result("ok", False), {"x": 1, RESERVED_TIMEOUT_KEY: 5})
        srv, tool, arguments, timeout = dispatch.await_args.args
        self.assertEqual(arguments, {"x": 1})
        self.assertEqual(timeout, 5.0)

    def test_no_timeout_argument_uses_default(self) -> None:
        _, dispatch = self._call(self.srv, "listed", _result("ok", False), {"x": 1})
        self.assertIs(dispatch.await_args.args[3], _USE_DEFAULT)


if __name__ == "__main__":
    unittest.main()
