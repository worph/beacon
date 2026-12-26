import os
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from mcp_aggregator import discovery
from mcp_aggregator.discovery import DiscoveryResponse
from mcp_aggregator.mcp_client import RemoteInfo
from mcp_aggregator.registry import Registry
from mcp_aggregator.web import api


class TriggerDiscoveryTest(unittest.TestCase):
    """run_discovery and fetch_remote_tools are the network collaborators; the endpoint's sequence is the unit."""

    def test_manual_discovery_enriches_tools_with_fetched_schemas(self) -> None:
        registry = Registry()
        external = mock.MagicMock()
        external.refresh_all = mock.AsyncMock()
        app = api.create_web_app(registry, external, mock.MagicMock())

        # A large server announces only {name, description}; the full
        # definition with inputSchema is served over HTTP.
        announced = DiscoveryResponse("big", "d", [{"name": "add", "description": "x"}], "10.0.0.5", 80)
        full = [{"name": "add", "description": "x", "inputSchema": {"type": "object"}}]
        with (
            mock.patch.object(api, "run_discovery", mock.AsyncMock(return_value=[announced])),
            mock.patch.object(discovery, "fetch_remote_tools", mock.AsyncMock(return_value=RemoteInfo(tools=full))),
        ):
            resp = TestClient(app, base_url="http://localhost").post("/api/discover")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(registry.servers["big"].tools, full)


class HostGuardTest(unittest.TestCase):
    """Only names Beacon is served under are accepted, so a rebound website is not."""

    def setUp(self) -> None:
        env = {
            "HOSTNAME": "my-container",
            "OAUTH_REDIRECT_BASE_URL": "https://ui.example.com",
            "ALLOWED_HOSTS": "nas.lan, Other.lan:9300",
        }
        with mock.patch.dict(os.environ, env):
            app = api.create_web_app(
                Registry(),
                mock.MagicMock(),
                mock.MagicMock(),
                public_url="https://beacon.example.com/mcp",
                mcp_url="http://aggregator:9300/mcp",
            )
        client = TestClient(app)
        self.client = client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

    def _get(self, host: str) -> int:
        return self.client.get("/api/beacon-info", headers={"Host": host}).status_code

    def test_known_names_and_addresses_are_accepted(self) -> None:
        for host in (
            "localhost:9300", "LOCALHOST", "127.0.0.1:9300", "[::1]:9300", "192.168.1.20:9300",
            "beacon:9300", "my-container:9300", "aggregator:9300", "beacon.example.com",
            "ui.example.com", "nas.lan:9300", "other.lan",
        ):
            with self.subTest(host=host):
                self.assertEqual(self._get(host), 200)

    def test_unknown_names_are_rejected(self) -> None:
        for host in ("evil.example:9300", "localhost.evil.example", "127.0.0.1.evil.example", "[bad", ""):
            with self.subTest(host=host):
                self.assertEqual(self._get(host), 421)

    def test_rebound_origin_is_rejected_on_writes_and_mcp(self) -> None:
        headers = {
            "Host": "evil.example:9300",
            "Origin": "http://evil.example:9300",
            "Accept": "application/json, text/event-stream",
        }
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(self.client.post("/mcp/", json=rpc, headers=headers).status_code, 421)
        self.assertEqual(
            self.client.put("/api/instructions-note", json={"note": "x"}, headers=headers).status_code, 421
        )
        headers["Host"] = "localhost:9300"
        self.assertEqual(
            self.client.put("/api/instructions-note", json={"note": "x"}, headers=headers).status_code, 403
        )
        del headers["Origin"]
        self.assertEqual(self.client.post("/mcp/", json=rpc, headers=headers).status_code, 200)


class CallbackPageTest(unittest.TestCase):
    def test_server_name_cannot_end_the_script_block(self) -> None:
        page = api._callback_page("Connected", "</script><script>alert(1)</script>", True)
        self.assertEqual(page.count("<script>"), 1)
        self.assertEqual(page.count("</script>"), 1)
        self.assertIn(r'"name":"\u003c/script>', page)


if __name__ == "__main__":
    unittest.main()
