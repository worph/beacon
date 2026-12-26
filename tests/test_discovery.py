import asyncio
import json
import struct
import unittest
from types import SimpleNamespace
from unittest import mock

from mcp_aggregator import discovery
from mcp_aggregator.discovery import (
    ACK_MAGIC,
    DiscoveryProtocol,
    DiscoveryResponse,
    ManifestCache,
    SchemaFetcher,
    parse_announce,
)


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


class ParseAnnounceMalformedTest(unittest.TestCase):
    """A malformed announce is dropped, so it cannot break the sweep for other servers."""

    def test_bad_name_or_tools_is_dropped(self) -> None:
        for fields in (
            {"name": ["bad"]},
            {"name": ""},
            {"name": None},
            {"tools": ["a"]},
            {"tools": {"a": 1}},
            {"tools": [{"description": "no name"}]},
            {"tools": [{"name": 1}]},
        ):
            with self.subTest(fields=fields):
                data = json.dumps({"type": "announce", "name": "srv", **fields}).encode()
                self.assertIsNone(parse_announce(data, "127.0.0.1"))


class SchemaFetcherMergeTest(unittest.TestCase):
    """Fetched definitions complete the announce; they must not drop announced flags."""

    def _announced(self) -> DiscoveryResponse:
        return DiscoveryResponse(
            "s",
            "",
            [
                {"name": "list_notes", "inputSchema": {"type": "object"}, "direct": True},
                {"name": "big", "description": "announced"},
            ],
            "10.0.0.5",
            80,
        )

    def test_direct_flag_survives_enrich_and_cache_hit(self) -> None:
        fetched = [
            {"name": "list_notes", "description": "fetched", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "big", "description": "fetched", "inputSchema": {"type": "object", "properties": {}}},
        ]
        fetch = mock.AsyncMock(return_value=SimpleNamespace(tools=fetched))
        fetcher = SchemaFetcher()
        with mock.patch.object(discovery, "fetch_remote_tools", fetch):
            for _ in range(2):  # first cycle fetches, second is served from cache
                resp = self._announced()
                asyncio.run(fetcher.enrich([resp]))
                by_name = {t["name"]: t for t in resp.tools}
                self.assertTrue(by_name["list_notes"].get("direct"))
                self.assertNotIn("direct", by_name["big"])
                # The fetched definition wins over the announced one.
                self.assertEqual(by_name["big"]["description"], "fetched")
                self.assertEqual(by_name["list_notes"]["inputSchema"], {"type": "object", "properties": {}})
        self.assertEqual(fetch.await_count, 1)


class DiscoveryProtocolTest(unittest.TestCase):
    """The wire protocol every SDK responder depends on: 8-byte acks and legacy announces."""

    def test_ack_is_recorded_and_not_parsed_as_announce(self) -> None:
        p = DiscoveryProtocol()
        p.datagram_received(ACK_MAGIC + struct.pack(">I", 0xDEADBEEF), ("10.0.0.5", 9099))
        self.assertEqual(p.acks, {("10.0.0.5", 9099, 0xDEADBEEF)})
        self.assertEqual(p.announces, [])

    def test_acks_from_one_responder_are_kept_per_hash(self) -> None:
        p = DiscoveryProtocol()
        p.datagram_received(ACK_MAGIC + struct.pack(">I", 1), ("10.0.0.5", 9099))
        p.datagram_received(ACK_MAGIC + struct.pack(">I", 2), ("10.0.0.5", 9099))
        self.assertEqual(p.acks, {("10.0.0.5", 9099, 1), ("10.0.0.5", 9099, 2)})

    def test_legacy_announce_parsed_and_deduplicated_by_name(self) -> None:
        p = DiscoveryProtocol()
        msg = json.dumps({"type": "announce", "name": "notes", "port": 80, "tools": [{"name": "add"}]}).encode()
        p.datagram_received(msg, ("10.0.0.6", 9099))
        p.datagram_received(msg, ("10.0.0.6", 9099))
        p.datagram_received(b"not json", ("10.0.0.7", 9099))
        self.assertEqual([(r.name, r.ip, r.port) for r in p.announces], [("notes", "10.0.0.6", 80)])
        self.assertEqual(p.acks, set())


class ManifestCacheTest(unittest.TestCase):
    """fetch_manifest is the network collaborator; the cache policy is the unit."""

    def _resp(self, name: str) -> DiscoveryResponse:
        return DiscoveryResponse(name, "", [], "10.0.0.5", 80)

    def test_cached_key_is_not_fetched_again_and_unacked_key_is_evicted(self) -> None:
        a = ("10.0.0.5", 9099, 1)
        b = ("10.0.0.6", 9099, 2)
        manifests = {a: self._resp("a"), b: self._resp("b")}
        fetch = mock.AsyncMock(side_effect=lambda ip, port, rev: manifests[(ip, port, rev)])
        cache = ManifestCache()
        with mock.patch.object(discovery, "fetch_manifest", fetch):
            first = asyncio.run(cache.resolve({a, b}))
            self.assertEqual(sorted(r.name for r in first), ["a", "b"])
            self.assertEqual(fetch.await_count, 2)

            # Stable sweep: both served from cache, nothing fetched.
            second = asyncio.run(cache.resolve({a, b}))
            self.assertEqual(sorted(r.name for r in second), ["a", "b"])
            self.assertEqual(fetch.await_count, 2)

            # b not acked this sweep: it is forgotten...
            third = asyncio.run(cache.resolve({a}))
            self.assertEqual([r.name for r in third], ["a"])
            self.assertEqual(fetch.await_count, 2)

            # ...so when it comes back it is fetched afresh.
            asyncio.run(cache.resolve({a, b}))
            self.assertEqual(fetch.await_count, 3)
            fetch.assert_awaited_with(*b)

    def test_failed_fetch_is_dropped_and_retried_next_sweep(self) -> None:
        key = ("10.0.0.5", 9099, 7)
        fetch = mock.AsyncMock(side_effect=[None, self._resp("late")])
        cache = ManifestCache()
        with mock.patch.object(discovery, "fetch_manifest", fetch):
            self.assertEqual(asyncio.run(cache.resolve({key})), [])
            self.assertEqual([r.name for r in asyncio.run(cache.resolve({key}))], ["late"])
        self.assertEqual(fetch.await_count, 2)

    def test_enriching_an_empty_announce_does_not_stop_the_next_sweep_from_looking(self) -> None:
        key = ("10.0.0.5", 9099, 1)
        catalogs = [["a"], ["a", "b"], ["a", "b", "c"]]
        fetch_tools = mock.AsyncMock(
            side_effect=[SimpleNamespace(tools=[{"name": n, "inputSchema": {}} for n in c]) for c in catalogs]
        )
        cache, schemas = ManifestCache(), SchemaFetcher()
        with (
            mock.patch.object(discovery, "fetch_manifest", mock.AsyncMock(return_value=self._resp("s"))),
            mock.patch.object(discovery, "fetch_remote_tools", fetch_tools),
        ):
            for expected in catalogs:
                responses = asyncio.run(cache.resolve({key}))
                asyncio.run(schemas.enrich(responses))
                self.assertEqual([t["name"] for t in responses[0].tools], expected)


if __name__ == "__main__":
    unittest.main()
