#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 21:06:02

import json
import time

from tornado.web import addslash, authenticated

from db import TaskState as Task
from web.handlers.base import BaseHandler


def my_status(task):
    if task.get("browser_state") == Task.BROWSER_VERIFY:
        return "待重新验证"
    if task["disabled"]:
        return "停止"
    if task["last_failed_count"]:
        return "已失败%d次，重试中..." % task["last_failed_count"]
    if (task["last_failed"] or 0) > (task["last_success"] or 0):
        return "失败"
    if task["success_count"] == 0 and task["failed_count"] == 0 and task["next"] and (task["next"] - time.time() < 60):
        return "正在准备执行任务"
    return "正常"


class MyHandler(BaseHandler):
    @addslash
    @authenticated
    async def get(self):
        user = self.current_user
        account = await self.db.user.get(user["id"], fields=("id", "role"))
        if account:
            adminflg = account["role"] == "admin"
            tpls = await self.db.tpl.list(
                userid=user["id"],
                fields=(
                    "id",
                    "userid",
                    "siteurl",
                    "sitename",
                    "banner",
                    "note",
                    "disabled",
                    "lock",
                    "browser",
                    "last_success",
                    "ctime",
                    "mtime",
                    "fork",
                    "_groups",
                    "updateable",
                    "tplurl",
                ),
                limit=None,
            )

            tasks = await self.db.task.list(
                user["id"],
                fields=(
                    "id",
                    "tplid",
                    "note",
                    "disabled",
                    "last_success",
                    "success_count",
                    "failed_count",
                    "last_failed",
                    "next",
                    "last_failed_count",
                    "ctime",
                    "_groups",
                    "browser_state",
                    "pushsw",
                ),
                limit=None,
            )
            by_id = {tpl["id"]: tpl for tpl in tpls}
            missing = sorted({task["tplid"] for task in tasks} - by_id.keys())
            for offset in range(0, len(missing), 500):
                end = offset + 500
                shared = await self.db.tpl.list(
                    id=missing[offset:end], fields=("id", "userid", "sitename", "siteurl", "banner", "note")
                )
                by_id.update((tpl["id"], tpl) for tpl in shared)
            for task in tasks:
                task["tpl"] = by_id.get(task["tplid"])
                try:
                    task["pushsw_obj"] = json.loads(task.get("pushsw") or "{}")
                except Exception:
                    task["pushsw_obj"] = {"pushen": True, "logen": False}

            _groups = []
            for task in tasks:
                if not isinstance(task["_groups"], str):
                    task["_groups"] = str(task["_groups"])
                temp = task["_groups"]
                if temp not in _groups:
                    _groups.append(temp)

            tplgroups = []
            for tpl in tpls:
                temp = tpl["_groups"]
                if temp not in tplgroups:
                    tplgroups.append(temp)

            await self.render(
                "my.html",
                tpls=tpls,
                tasks=tasks,
                my_status=my_status,
                userid=user["id"],
                taskgroups=_groups,
                tplgroups=tplgroups,
                adminflg=adminflg,
                browser_verify=Task.BROWSER_VERIFY,
                browser_group=Task.BROWSER_GROUP,
            )
        else:
            return self.redirect("/login")


class CheckUpdateHandler(BaseHandler):
    @addslash
    @authenticated
    async def get(self):
        user = self.current_user
        async with self.db.transaction() as sql_session:
            tpls = await self.db.tpl.list(
                userid=user["id"], fields=("id", "mtime", "tplurl"), limit=None, sql_session=sql_session
            )

            hjson = {}
            for h in await self.db.pubtpl.latest(
                fields=("id", "filename", "reponame", "date", "update"), sql_session=sql_session
            ):
                hjson[f'{h["filename"]}|{h["reponame"]}'] = h

            for tpl in tpls:
                upstream = hjson.get(tpl["tplurl"])
                if not upstream or not upstream["update"]:
                    continue
                try:
                    modified = time.mktime(time.strptime(upstream["date"], "%Y-%m-%d %H:%M:%S"))
                except (ValueError, TypeError, OverflowError):
                    continue
                if tpl["mtime"] < modified:
                    await self.db.tpl.mod(tpl["id"], updateable=1, sql_session=sql_session)

        self.redirect("/my/")


handlers = [
    ("/my/?", MyHandler),
    ("/my/checkupdate/?", CheckUpdateHandler),
]
