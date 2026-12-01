#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 20:40:53

import time
from typing import Any, Optional

import umsgpack

import config
from libs.log import Log
from libs.utils import is_lan

logger_redis_db = Log('QD.RedisDB').getlogger()


class RedisDB(object):
    def __init__(self, host=config.redis.host, port=config.redis.port, password=config.redis.passwd, db=config.redis.db, evil=config.evil):
        self._host = host
        self._port = port
        self._password = password
        self._db = db
        self.evil_limit = evil
        self._client: Optional[Any] = None
        self._retry_after: float = 0.0
        self._warned: bool = False

    @property
    def client(self) -> Optional[Any]:
        if self._client is not None:
            return self._client
        if not self._host or time.monotonic() < self._retry_after:
            return None
        try:
            import redis
        except ImportError:
            self._retry_after = float('inf')
            return None
        try:
            client = redis.StrictRedis(
                host=self._host,
                port=self._port,
                password=self._password,
                db=self._db,
                socket_timeout=0.5,
                socket_connect_timeout=0.2,
            )
            client.ping()
            self._client = client
            return client
        except Exception as e:
            self._retry_after = time.monotonic() + 60.0
            if config.display_import_warning and not self._warned:
                self._warned = True
                logger_redis_db.warning(
                    'Connect Redis falied: "%s". \nTips: This warning message is only for prompting, it will not affect running of QD framework. ',
                    e,
                )
            self._client = None
            return None

    @client.setter
    def client(self, value: Optional[Any]) -> None:
        self._client = value

    def evil(self, ip, userid, cnt=None):
        if not self.client:
            return
        if cnt == self.client.incrby(f'ip_{ip}', cnt):
            self.client.expire(f'ip_{ip}', 3600)
        if userid and cnt == self.client.incrby(f'user_{userid}', cnt):
            self.client.expire(f'user_{userid}', 3600)

    def is_evil(self, ip, userid=None):
        if not self.client:
            return False
        if config.evil_pass_lan_ip and is_lan(ip):
            return False
        if userid:
            if int(self.client.get(f'user_{userid}') or '0') > self.evil_limit:
                return True
            return False
        if int(self.client.get(f'ip_{ip}') or '0') > self.evil_limit:
            return True
        return False

    def cache(self, key, _lambda, timeout=60 * 60):
        if not self.client:
            return _lambda()
        ret = self.client.get(f'cache_{key}')
        if ret:
            return umsgpack.unpackb(ret)
        ret = _lambda()
        packed_ret = umsgpack.packb(ret)
        self.client.set(f'cache_{key}', packed_ret)
        if timeout:
            self.client.expire(f'cache_{key}', timeout)
        return ret

    def close(self):
        if self.client:
            self.client.close()
