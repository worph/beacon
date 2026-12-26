"""Main entrypoint — runs MCP proxy and web UI concurrently."""

import asyncio
import logging
import os

import uvicorn

from mcp_aggregator.annotations import AnnotationStore
from mcp_aggregator.discovery import DEFAULT_PORT, ManifestCache, SchemaFetcher, run_discovery
from mcp_aggregator.external import ExternalManager
from mcp_aggregator.federation import load_beacon_id
from mcp_aggregator.mcp_client import redact_urls
from mcp_aggregator.oauth import DEFAULT_WEB_PORT, BeaconOAuthManager
from mcp_aggregator.registry import Registry
from mcp_aggregator.web.api import create_web_app

logger = logging.getLogger("mcp_aggregator")


class RedactingFormatter(logging.Formatter):
    """Redacts URLs in the finished log entry, traceback included.

    The MCP SDK logs request URLs and exceptions through its own loggers, so
    redacting at our own call sites is not enough.
    """

    def format(self, record: logging.LogRecord) -> str:
        return redact_urls(super().format(record))


def configure_logging(log_level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    logging.basicConfig(level=getattr(logging, log_level, logging.INFO), handlers=[handler])
    # httpx logs the full URL of every request at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def strip_query_string(record: logging.LogRecord) -> bool:
    """Filter for uvicorn's access log: drop the query string from the path.

    It carries credentials: the proxy's `?hash=...` on /mcp and the OAuth
    callback's `code` and `state`.
    """
    # uvicorn logs (client address, method, path with query, HTTP version, status).
    if isinstance(record.args, tuple) and len(record.args) == 5:
        client, method, path, *rest = record.args
        record.args = (client, method, str(path).split("?", 1)[0], *rest)
    return True


async def discovery_loop(
    registry: Registry,
    schemas: SchemaFetcher,
    manifests: ManifestCache,
    port: int,
    interval: float,
    mcp_url: str | None = None,
) -> None:
    """Periodically discover MCP servers."""
    while True:
        try:
            responses = await run_discovery(port=port, mcp_url=mcp_url, manifests=manifests)
            await schemas.enrich(responses)
            registry.update_from_discovery(responses)
        except Exception as e:
            logger.error("Discovery error: %s", e, exc_info=True)
        await asyncio.sleep(interval)


async def external_loop(manager: ExternalManager, interval: float) -> None:
    """Periodically poll external MCP servers for their tool list."""
    while True:
        try:
            await manager.refresh_all()
        except Exception as e:
            logger.error("External refresh error: %s", e, exc_info=True)
        await asyncio.sleep(interval)


async def main() -> None:
    log_level = os.environ.get("LOG_LEVEL", "info").upper()
    configure_logging(log_level)

    discovery_port = int(os.environ.get("DISCOVERY_PORT", str(DEFAULT_PORT)))
    discovery_interval = float(os.environ.get("DISCOVERY_INTERVAL", "60"))
    external_interval = float(os.environ.get("EXTERNAL_POLL_INTERVAL", "60"))
    web_port = int(os.environ.get("WEB_PORT", str(DEFAULT_WEB_PORT)))
    mcp_url = os.environ.get("MCP_URL", f"http://beacon:{web_port}/mcp")
    public_url = os.environ.get("PUBLIC_URL") or None
    auth_hash = os.environ.get("AUTH_HASH") or None
    oauth_admin_url = os.environ.get("OAUTH_ADMIN_URL") or None

    annotations = AnnotationStore()
    annotations.load()
    logger.info("Loaded %d description override(s)", len(annotations.all()))

    beacon_id = load_beacon_id()
    registry = Registry(annotations=annotations, beacon_id=beacon_id)
    logger.info("Beacon instance id: %s", beacon_id)

    oauth_manager = BeaconOAuthManager()
    logger.info("OAuth redirect URI: %s", oauth_manager.redirect_uri)

    external_manager = ExternalManager(registry, oauth_manager)
    external_manager.load()
    logger.info("Loaded %d external server config(s)", len(external_manager.configs))

    # Initial discovery so locally-discovered servers are available immediately.
    # NOTE: external servers are deliberately NOT polled here. A slow or
    # misbehaving external endpoint (e.g. one that returns no valid MCP response)
    # would otherwise block startup and prevent the web server from ever binding
    # :3000. They are pre-registered as stubs by external_manager.load() above and
    # refreshed in the background by external_loop() in the gather() below.
    logger.info("Running initial discovery...")
    logger.info("Beacon MCP URL: %s", mcp_url)
    schemas = SchemaFetcher()
    manifests = ManifestCache()
    responses = await run_discovery(port=discovery_port, mcp_url=mcp_url, manifests=manifests)
    # Full schemas are fetched by discovery_loop's first pass, right after the
    # web server starts — never here, where a hung server would delay the bind.
    registry.update_from_discovery(responses)
    logger.info("Found %d discovered server(s)", len(responses))

    web_app = create_web_app(
        registry,
        external_manager,
        annotations,
        oauth_manager,
        discovery_port=discovery_port,
        public_url=public_url,
        auth_hash=auth_hash,
        oauth_admin_url=oauth_admin_url,
        schemas=schemas,
        manifests=manifests,
        mcp_url=mcp_url,
    )
    web_config = uvicorn.Config(web_app, host="0.0.0.0", port=web_port, log_level=log_level.lower())
    # After Config(), which sets up uvicorn's loggers.
    logging.getLogger("uvicorn.access").addFilter(strip_query_string)
    web_server = uvicorn.Server(web_config)

    logger.info("Starting Beacon on :%d (Web UI + MCP at /mcp)", web_port)

    await asyncio.gather(
        web_server.serve(),
        discovery_loop(registry, schemas, manifests, discovery_port, discovery_interval, mcp_url=mcp_url),
        external_loop(external_manager, external_interval),
    )


if __name__ == "__main__":
    asyncio.run(main())
