import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

import mcp.types as types
from mcp.shared.exceptions import McpError

from mcp_aggregator import external, federation, oauth
from mcp_aggregator.external import ExternalConfig, ExternalManager
from mcp_aggregator.mcp_client import RemoteInfo
from mcp_aggregator.oauth import BeaconOAuthManager
from mcp_aggregator.registry import Registry


def _result(text: str, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=is_error)


class TempStateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"EXTERNAL_CONFIG_PATH": f"{tmp.name}/external.json", "OAUTH_CONFIG_DIR": f"{tmp.name}/oauth"},
        )
        env.start()
        self.addCleanup(env.stop)


class ConfigChangedDuringPollTest(TempStateTest):
    """A poll's result belongs to the config it was started for."""

    def setUp(self) -> None:
        super().setUp()
        self.registry = Registry()
        self.manager = ExternalManager(self.registry)
        self.cfg = ExternalConfig(name="x", url="http://old/mcp")
        self.manager.upsert(self.cfg)

    async def _poll(self, during, outcome) -> None:
        async def fetch(*args, **kwargs):
            during()
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with mock.patch.object(external, "fetch_remote_tools", fetch):
            await self.manager.refresh_one(self.cfg)

    async def test_removed_during_successful_poll_stays_removed(self) -> None:
        await self._poll(lambda: self.manager.remove("x"), RemoteInfo(tools=[{"name": "a"}]))
        self.assertEqual(self.registry.servers, {})

    async def test_removed_during_failed_poll_stays_removed(self) -> None:
        await self._poll(lambda: self.manager.remove("x"), RuntimeError("down"))
        self.assertEqual(self.registry.servers, {})

    async def test_removed_config_is_not_saved_again_when_auth_is_needed(self) -> None:
        await self._poll(lambda: self.manager.remove("x"), oauth.AuthorizationRequired("login"))
        self.assertEqual(self.registry.servers, {})
        self.assertEqual(self.manager.configs, {})
        self.assertEqual(external.load_configs(), {})

    async def test_replaced_config_is_not_overwritten_by_the_older_poll(self) -> None:
        new = ExternalConfig(name="x", url="http://new/mcp")
        await self._poll(lambda: self.manager.upsert(new), RemoteInfo(tools=[{"name": "a"}]))
        self.assertEqual(self.registry.servers["x"].url, "http://new/mcp")
        self.assertEqual(self.registry.servers["x"].tools, [])

    async def test_poll_started_for_a_removed_config_does_nothing(self) -> None:
        self.manager.remove("x")
        await self._poll(lambda: None, RuntimeError("down"))
        self.assertEqual(self.registry.servers, {})

    async def test_removed_during_federation_stays_removed(self) -> None:
        async def registry_fetch(*args):
            self.manager.remove("x")
            return {"servers": [{"name": "one", "tools": []}]}

        with mock.patch.object(external, "fetch_remote_registry", registry_fetch):
            await self._poll(lambda: None, RemoteInfo(server_name=federation.BEACON_SERVER_NAME))
        self.assertEqual(self.registry.servers, {})


class FederationFailureTest(TempStateTest):
    """A failed federation poll keeps the known servers and reports the error."""

    def setUp(self) -> None:
        super().setUp()
        self.registry = Registry()
        self.manager = ExternalManager(self.registry)
        self.cfg = ExternalConfig(name="b", url="http://b/mcp")
        self.manager.upsert(self.cfg)
        self.info = RemoteInfo(
            server_name=federation.BEACON_SERVER_NAME,
            instructions="Available servers:\n- one — First\n- two — Second",
        )

    async def _poll(self, answer) -> None:
        async def call(url, headers, tool_name, arguments=None, **kwargs):
            out = answer(tool_name, arguments)
            if isinstance(out, BaseException):
                if not kwargs.get("raise_errors"):
                    return _result(str(out), is_error=True)
                raise out
            return out

        with (
            mock.patch.object(external, "fetch_remote_tools", mock.AsyncMock(return_value=self.info)),
            mock.patch.object(federation, "call_remote_tool", call),
        ):
            await self.manager.refresh_one(self.cfg)

    @staticmethod
    def _meta_only(tool_name, arguments):
        if tool_name == federation.REGISTRY_TOOL:
            return _result("Unknown tool: beacon_registry", is_error=True)
        name = arguments["server_name"]
        return _result(json.dumps({"server": name, "tools": [{"name": f"{name}__t"}]}))

    def _tools(self) -> dict[str, list[str]]:
        return {n: [t["name"] for t in s.tools] for n, s in self.registry.servers.items()}

    async def test_transport_failure_keeps_servers_and_sets_error(self) -> None:
        await self._poll(self._meta_only)
        good = {"b.one": ["t"], "b.two": ["t"]}
        self.assertEqual(self._tools(), good)

        await self._poll(lambda *_: TimeoutError("no answer"))
        self.assertEqual(self._tools(), good)
        self.assertIn("no answer", self.registry.servers["b.one"].error)

    async def test_one_failed_server_doc_keeps_servers_and_sets_error(self) -> None:
        await self._poll(self._meta_only)

        def partial(tool_name, arguments):
            if (arguments or {}).get("server_name") == "two":
                return TimeoutError("no answer")
            return self._meta_only(tool_name, arguments)

        await self._poll(partial)
        self.assertEqual(self._tools(), {"b.one": ["t"], "b.two": ["t"]})
        self.assertIn("no answer", self.registry.servers["b.two"].error)

    async def test_server_the_remote_no_longer_knows_is_dropped(self) -> None:
        def gone(tool_name, arguments):
            if (arguments or {}).get("server_name") == "two":
                return _result("Unknown server: two", is_error=True)
            return self._meta_only(tool_name, arguments)

        await self._poll(gone)
        self.assertEqual(self._tools(), {"b.one": ["t"]})

    async def test_protocol_level_unknown_tool_falls_back(self) -> None:
        def answer(tool_name, arguments):
            if tool_name == federation.REGISTRY_TOOL:
                return McpError(types.ErrorData(code=types.METHOD_NOT_FOUND, message="no such tool"))
            return self._meta_only(tool_name, arguments)

        await self._poll(answer)
        self.assertEqual(self._tools(), {"b.one": ["t"], "b.two": ["t"]})


class OAuthStartTimeoutTest(TempStateTest):
    async def test_timed_out_start_stops_its_flow_and_leaves_the_retry_alone(self) -> None:
        manager = BeaconOAuthManager("http://localhost:3000")
        cfg = ExternalConfig(name="x", url="http://x/mcp", oauth=True)
        flows: list[asyncio.Task] = []

        async def hang(*args, **kwargs):
            flows.append(asyncio.current_task())
            await asyncio.Event().wait()

        with (
            mock.patch("mcp_aggregator.mcp_client.fetch_remote_tools", hang),
            mock.patch.object(oauth, "AUTHORIZE_URL_TIMEOUT", 0.05),
        ):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await manager.begin_authorization(cfg)
            # Registered before the first flow has had a chance to unwind.
            retry = oauth._Pending(name="x")
            manager._pending["x"] = retry
            await asyncio.wait(flows, timeout=1)
            self.assertTrue(flows[0].cancelled())
            self.assertIs(manager._pending.get("x"), retry)
            self.assertEqual(manager.status("x"), "authorizing")


if __name__ == "__main__":
    unittest.main()
