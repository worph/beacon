"""Credentials embedded in a server's URL stay out of logs and error texts."""

import asyncio
import logging
import sys
import unittest

from mcp_aggregator.main import RedactingFormatter
from mcp_aggregator.mcp_client import call_remote_tool, format_exc, redact_urls


class RedactUrlsTest(unittest.TestCase):
    def test_only_the_secret_parts_are_removed(self) -> None:
        cases = {
            "https://b.example/mcp?hash=S": "https://b.example/mcp",
            "https://user:S@b.example:8443/mcp#S": "https://b.example:8443/mcp",
            "https://b.example/mcp?hash=a'S": "https://b.example/mcp",
            "https://b.example?hash=S": "https://b.example",
            "for url 'http://b/mcp?a=S&b=S'\nmore info?": "for url 'http://b/mcp'\nmore info?",
            "on http://b/mcp?a=S: failed, see http://c/d": "on http://b/mcp: failed, see http://c/d",
            "http://b/mcp is down? mail a@b.example": "http://b/mcp is down? mail a@b.example",
            "missing an 'http://' or 'https://' protocol": "missing an 'http://' or 'https://' protocol",
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(redact_urls(text), expected)

    def test_format_exc_redacts_inside_groups(self) -> None:
        group = ExceptionGroup("g", [ValueError("bad 'http://b/mcp?hash=SECRET'")])
        self.assertEqual(format_exc(group), "ValueError: bad 'http://b/mcp'")

    def test_formatter_redacts_the_traceback(self) -> None:
        try:
            raise ValueError("bad 'http://b/mcp?hash=SECRET'")
        except ValueError:
            record = logging.LogRecord("sdk", logging.ERROR, __file__, 1, "oops", None, sys.exc_info())
        out = RedactingFormatter("%(message)s").format(record)
        self.assertIn("ValueError: bad 'http://b/mcp'", out)
        self.assertNotIn("SECRET", out)


class FailedCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_call_does_not_reveal_the_url_credentials(self) -> None:
        async def fail(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 500 Oops\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(fail, "127.0.0.1", 0)
        self.addCleanup(server.close)
        host = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
        with self.assertLogs("mcp_aggregator.mcp_client", "INFO") as logs:
            result = await asyncio.wait_for(
                call_remote_tool(f"http://user:PWSECRET@{host}/mcp?hash=QUERYSECRET", {}, "t", timeout=3), 10
            )
        logged = "\n".join(logs.output)
        for text in (logged, result.content[0].text):
            self.assertIn(f"http://{host}/mcp", text)
            self.assertIn("500 Oops", text)
            self.assertNotIn("SECRET", text)
        self.assertIn("Traceback", logged)


if __name__ == "__main__":
    unittest.main()
