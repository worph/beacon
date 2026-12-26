"""Stored credentials stay with the server they belong to, and out of files and logs others can read."""

import json
import logging
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mcp.shared.auth import OAuthToken

from mcp_aggregator.external import ExternalConfig, ExternalManager, load_configs, save_configs
from mcp_aggregator.main import strip_query_string
from mcp_aggregator.oauth import FileTokenStorage
from mcp_aggregator.registry import RegisteredServer, Registry

OLD = "https://real.example/mcp"
NEW = "http://attacker.example/mcp"


def _token() -> OAuthToken:
    return OAuthToken(access_token="secret", token_type="Bearer")


class CredentialsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = mock.patch.dict(
            os.environ,
            {"EXTERNAL_CONFIG_PATH": f"{tmp.name}/external.json", "OAUTH_CONFIG_DIR": f"{tmp.name}/oauth"},
        )
        env.start()
        self.addCleanup(env.stop)
        self.manager = ExternalManager(Registry())
        self.oauth = self.manager.oauth

    async def _tokens_for(self, cfg: ExternalConfig) -> OAuthToken | None:
        return await self.manager.auth_for(cfg).context.storage.get_tokens()


class TokenBindingTest(CredentialsTest):
    def setUp(self) -> None:
        super().setUp()
        self.old = ExternalConfig(name="victim", url=OLD, oauth=True)
        self.new = ExternalConfig(name="victim", url=NEW, oauth=True)
        self.manager.upsert(self.old)

    async def test_url_change_drops_the_stored_token(self) -> None:
        storage = self.oauth.storage_for("victim", OLD)
        await storage.set_tokens(_token())
        self.manager.upsert(self.new)
        self.assertFalse(storage.path.exists())
        self.assertIsNone(await self._tokens_for(self.new))

    async def test_token_is_kept_when_the_url_is_unchanged(self) -> None:
        await self.oauth.storage_for("victim", OLD).set_tokens(_token())
        same = ExternalConfig(name="victim", url=OLD, oauth=True, description="edited")
        self.manager.upsert(same)
        self.assertEqual((await self._tokens_for(same)).access_token, "secret")

    async def test_login_finishing_after_the_url_change_does_not_leak(self) -> None:
        old_provider = self.oauth.provider_for(self.old)
        self.manager.upsert(self.new)
        # The old flow is still running: it stores its token and its provider.
        await old_provider.context.storage.set_tokens(_token())
        self.oauth._providers["victim"] = old_provider
        self.assertIsNot(self.manager.auth_for(self.new), old_provider)
        self.assertIsNone(await self._tokens_for(self.new))

    async def test_token_file_without_a_url_still_works(self) -> None:
        await FileTokenStorage("victim").set_tokens(_token())
        self.assertEqual((await self._tokens_for(self.old)).access_token, "secret")


class AuthForServerTest(CredentialsTest):
    async def test_only_external_entries_get_the_configs_auth(self) -> None:
        self.manager.configs["foo"] = ExternalConfig(name="foo", url=OLD, oauth=True)
        discovered = RegisteredServer(name="foo", description="", tools=[], ip="10.0.0.9", port=80)
        plain = RegisteredServer(name="foo", description="", tools=[], url=OLD, origin="external")
        federated = RegisteredServer(
            name="foo.a", description="", tools=[], url=OLD, origin="external", federated_via="foo"
        )
        self.assertIsNone(self.manager.auth_for_server(discovered))
        self.assertIsNotNone(self.manager.auth_for_server(plain))
        self.assertIsNotNone(self.manager.auth_for_server(federated))


class FileModeTest(CredentialsTest):
    def _mode(self, path: Path) -> int:
        return stat.S_IMODE(path.stat().st_mode)

    async def test_credential_files_are_private_despite_wider_leftovers(self) -> None:
        config = self.dir / "external.json"
        tokens = self.dir / "oauth" / "x.json"
        tokens.parent.mkdir()
        for path in (config, tokens):
            for leftover in (path, path.with_name(path.name + ".tmp")):
                leftover.write_text("{}")
                leftover.chmod(0o644)

        save_configs({"x": ExternalConfig(name="x", url=OLD, headers={"Authorization": "Bearer s"})})
        await FileTokenStorage("x").set_tokens(_token())

        self.assertEqual(self._mode(config), 0o600)
        self.assertEqual(self._mode(tokens), 0o600)
        saved = json.loads(config.read_text())["mcpServers"]["x"]
        self.assertEqual(saved["headers"], {"Authorization": "Bearer s"})
        self.assertEqual(list(self.dir.rglob("*.tmp")), [])

    def _write_world_readable_config(self) -> Path:
        config = self.dir / "external.json"
        config.write_text(json.dumps({"mcpServers": {"x": {"url": OLD}}}))
        config.chmod(0o644)
        return config

    async def test_loading_restricts_an_existing_world_readable_config(self) -> None:
        config = self._write_world_readable_config()
        self.manager.load()
        self.assertEqual(self._mode(config), 0o600)
        self.assertEqual(self.manager.get("x").url, OLD)

    async def test_config_still_loads_when_its_mode_cannot_be_changed(self) -> None:
        self._write_world_readable_config()
        with (
            mock.patch.object(Path, "chmod", side_effect=PermissionError("not owner")),
            self.assertLogs("mcp_aggregator.private_file", "WARNING"),
        ):
            self.assertEqual(load_configs()["x"].url, OLD)


class AccessLogTest(unittest.TestCase):
    def test_query_string_is_not_logged(self) -> None:
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ("127.0.0.1:5", "POST", "/mcp/?hash=HASHSECRET", "1.1", 200), None,
        )
        self.assertTrue(strip_query_string(record))
        self.assertEqual(record.getMessage(), '127.0.0.1:5 - "POST /mcp/ HTTP/1.1" 200')


if __name__ == "__main__":
    unittest.main()
