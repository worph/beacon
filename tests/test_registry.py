import unittest

from mcp_aggregator.discovery import DiscoveryResponse
from mcp_aggregator.registry import RegisteredServer, Registry


def _discovered(name: str, tools: list[dict], ip: str = "10.0.0.6") -> DiscoveryResponse:
    return DiscoveryResponse(name, "", tools, ip, 80)


class ResolveToolTest(unittest.TestCase):
    def test_resolve_tool_keeps_double_underscore_in_tool_name(self) -> None:
        reg = Registry()
        reg.update_from_discovery([_discovered("notes", [{"name": "get__item"}])])
        server, tool = reg.resolve_tool("notes__get__item")
        self.assertEqual((server.name, tool), ("notes", "get__item"))

    def test_unknown_server_or_missing_separator_resolves_to_none(self) -> None:
        reg = Registry()
        reg.update_from_discovery([_discovered("notes", [{"name": "add"}])])
        self.assertIsNone(reg.resolve_tool("missing__x"))
        self.assertIsNone(reg.resolve_tool("notes"))


class UpdateFromDiscoveryTest(unittest.TestCase):
    def test_discovery_fully_replaces_discovered_and_keeps_external(self) -> None:
        reg = Registry()
        ext = RegisteredServer("ext", "", [{"name": "t"}], url="http://ext/mcp", origin="external")
        reg.replace_external_group("ext", {"ext": ext})
        reg.update_from_discovery([_discovered("a", []), _discovered("b", [])])
        reg.update_from_discovery([_discovered("b", [{"name": "new"}])])
        self.assertEqual(set(reg.servers), {"b", "ext"})
        self.assertEqual(reg.servers["b"].tools, [{"name": "new"}])
        self.assertIs(reg.servers["ext"], ext)

    def test_external_server_wins_over_discovered_with_same_name(self) -> None:
        reg = Registry()
        reg.update_from_discovery([_discovered("dup", [{"name": "local"}])])
        ext = RegisteredServer("dup", "", [{"name": "remote"}], url="http://ext/mcp", origin="external")
        reg.replace_external_group("cfg", {"dup": ext})
        server, tool = reg.resolve_tool("dup__remote")
        self.assertIs(server, ext)
        self.assertEqual(server.endpoint_url(), "http://ext/mcp")


if __name__ == "__main__":
    unittest.main()
