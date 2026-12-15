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
            resp = TestClient(app).post("/api/discover")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(registry.servers["big"].tools, full)


if __name__ == "__main__":
    unittest.main()
