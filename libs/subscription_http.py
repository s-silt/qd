"""Fetch a public template index and its files from one validated origin."""

import asyncio
import ipaddress
import socket
from contextlib import asynccontextmanager
from urllib.parse import quote

import aiohttp
from yarl import URL

from libs.security import _ip_is_blocked


async def _public_base(url, timeout):
    host = url.raw_host
    if (
        url.scheme not in ("https", "http")
        or not host
        or "%" in host
        or not url.port
        or url.raw_user is not None
        or url.raw_password is not None
        or url.raw_query_string
        or url.raw_fragment
    ):
        raise ValueError("模板仓库地址无效")
    records = await asyncio.wait_for(
        asyncio.get_running_loop().getaddrinfo(host, url.port, type=socket.SOCK_STREAM), timeout
    )
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(_ip_is_blocked(ip, public_only=True) for ip in addresses):
        raise ValueError("模板仓库仅允许公网地址")
    # Pin the connection (including proxy CONNECT) to a checked address. Do not resolve the name again.
    return url.with_host(str(addresses[0]))


@asynccontextmanager
async def repository_reader(raw_url, *, timeout, proxy=None):
    if "\\" in raw_url or any(ord(char) < 32 for char in raw_url):
        raise ValueError("模板仓库地址无效")
    url = URL(raw_url.rstrip("/") + "/")
    base = await _public_base(url, timeout)
    # Keep the original virtual host and certificate identity. Never pool across repositories.
    async with aiohttp.ClientSession(
        base_url=base,
        headers={"Host": url.host_port_subcomponent},
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=timeout),
        proxy=proxy,
    ) as session:
        async def read(filename):
            if "\\" in filename or any(part in ("", ".", "..") for part in filename.split("/")):
                raise ValueError("模板文件路径无效")
            async with session.get(
                "./" + quote(filename), server_hostname=url.raw_host, allow_redirects=False
            ) as response:
                response.raise_for_status()
                if not 200 <= response.status < 300:
                    raise ValueError("模板仓库请求未成功或发生重定向")
                return await response.read()

        yield read
