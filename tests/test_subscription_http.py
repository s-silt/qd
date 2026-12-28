import asyncio
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from libs import subscription_http as http


class TestSubscriptionHTTP(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_invalid_origins_before_dns(self):
        with patch.object(asyncio.get_running_loop(), "getaddrinfo") as resolve:
            for url in ("file:///repo", "https://user@repo.test", "https://repo.test/path?query", "https://"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    async with http.repository_reader(url, timeout=2):
                        self.fail("unexpected repository session")
            resolve.assert_not_called()

    async def test_all_addresses_must_be_public(self):
        url = URL("https://repo.test/templates/")
        with patch.object(asyncio.get_running_loop(), "getaddrinfo") as resolve:
            for addresses in ([], ["127.0.0.1"], ["::1"], ["10.0.0.1"], ["8.8.8.8", "::ffff:127.0.0.1"]):
                resolve.return_value = [(None, None, None, None, (ip, 443)) for ip in addresses]
                with self.subTest(addresses=addresses), self.assertRaises(ValueError):
                    await http._public_base(url, 2)
            resolve.return_value = [(None, None, None, None, ("8.8.8.8", 443))]
            self.assertEqual(await http._public_base(url, 2), URL("https://8.8.8.8/templates/"))

    async def test_pinned_reader_keeps_host_and_does_not_follow_redirects(self):
        seen = []

        async def handler(request):
            seen.append((request.host, request.path))
            if request.path.endswith("redirect.har"):
                raise web.HTTPFound("/unexpected")
            return web.Response(body=b"ok")

        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        async with TestServer(app, host="127.0.0.1") as server:
            with patch.object(http, "_public_base", return_value=server.make_url("/repo/")):
                async with http.repository_reader("http://repo.test/repo", timeout=2) as read:
                    self.assertEqual(await read("tpls_history.json"), b"ok")
                    self.assertEqual(await read("group/签到.har"), b"ok")
                    for name in ("redirect.har", "/outside", "../outside", "//other.test/a", "a\\b"):
                        with self.subTest(name=name), self.assertRaises(ValueError):
                            await read(name)
        paths = ("tpls_history.json", "group/签到.har", "redirect.har")
        self.assertEqual(seen, [("repo.test", "/repo/" + path) for path in paths])
