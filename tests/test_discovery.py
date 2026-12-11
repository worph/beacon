import asyncio
import json
import unittest

from mcp_aggregator.discovery import SchemaFetcher, parse_announce


class ParseAnnounceNullToolsTest(unittest.TestCase):
    """A Go responder marshals a nil []Tool slice as "tools": null."""

    def _announce(self, **fields: object) -> bytes:
        return json.dumps({"type": "announce", "name": "srv", "port": 1, **fields}).encode()

    def test_null_tools_parses_as_empty_list(self) -> None:
        resp = parse_announce(self._announce(tools=None), "127.0.0.1")
        self.assertIsNotNone(resp)
        self.assertEqual(resp.tools, [])

    def test_null_tools_does_not_break_enrich(self) -> None:
        resp = parse_announce(self._announce(tools=None), "127.0.0.1")
        # Port 1 on localhost refuses the connection; the fetch failure is
        # caught and logged, while iterating a None tool list would raise.
        asyncio.run(SchemaFetcher().enrich([resp]))
        self.assertEqual(resp.tools, [])


if __name__ == "__main__":
    unittest.main()
