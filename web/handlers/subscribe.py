#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-08 21:06:02
# pylint: disable=broad-exception-raised

import asyncio
import base64
import json
import random
import time
from typing import Dict
from urllib.parse import quote, urlparse

import aiohttp
from tornado.web import addslash, authenticated

import config
from config import domain, proxies
from libs.fetcher_har import subscription_har
from web.handlers.base import BaseHandler, BaseWebSocketHandler, logger_web_handler


class SubscribeHandler(BaseHandler):
    @addslash
    @authenticated
    async def get(self, userid):
        msg = ""
        user = self.current_user
        adminflg = False
        if (user["id"] == int(userid)) and (user["role"] == "admin"):
            adminflg = True
        repos = json.loads((await self.db.site.get(1, fields=("repos",)))["repos"])
        tpls = await self.db.pubtpl.latest(
            fields=("name", "author", "date", "comments", "reponame", "filename", "commenturl")
        )
        stale = int(time.time()) - int(repos["lastupdate"]) > 86400
        if stale and self.get_argument("cached", "") != "1":
            await self.render(
                "pubtpl_wait.html",
                tpls=tpls,
                user=user,
                userid=user["id"],
                adminflg=adminflg,
                repos=repos["repos"],
                msg=msg,
            )
            return
        if stale:
            msg = "当前显示本地缓存，重新打开公共市场可重试同步。"
        await self.render(
            "pubtpl_subscribe.html",
            tpls=tpls,
            user=user,
            userid=user["id"],
            adminflg=adminflg,
            repos=repos["repos"],
            msg=msg,
        )


class SubscribeUpdatingHandler(BaseWebSocketHandler):
    users: Dict[int, BaseWebSocketHandler] = {}
    updating = False

    def check_origin(self, origin: str) -> bool:
        parsed_origin = urlparse(origin)
        origin = parsed_origin.netloc.lower()
        host: str = self.request.headers.get("Host", "")
        logger_web_handler.debug("check_origin: %s, host: %s", origin, host)

        return origin.endswith(domain) or host.lower() == origin

    @staticmethod
    def repository_url(repo):
        if repo["repoacc"]:
            if config.subscribe_accelerate_url == "jsdelivr_cdn":
                url = f"{repo['repourl'].replace('https://github.com/', 'https://cdn.jsdelivr.net/gh/')}@{repo['repobranch']}"
            elif config.subscribe_accelerate_url == "jsdelivr_fastly":
                url = f"{repo['repourl'].replace('https://github.com/', 'https://fastly.jsdelivr.net/gh/')}@{repo['repobranch']}"
            elif config.subscribe_accelerate_url == "ghproxy":
                url = f"{repo['repourl'].replace('https://github.com/', 'https://ghfast.top/https://raw.githubusercontent.com/')}/{repo['repobranch']}"
            elif config.subscribe_accelerate_url == "gh-proxy":
                url = f"{repo['repourl'].replace('https://github.com/', 'https://gh-proxy.com/https://raw.githubusercontent.com/')}/{repo['repobranch']}"
            else:
                if config.subscribe_accelerate_url.endswith("/"):
                    url = f"{repo['repourl'].replace('https://github.com/', config.subscribe_accelerate_url)}/{repo['repobranch']}"
                else:
                    url = f"{repo['repourl'].replace('https://github.com', config.subscribe_accelerate_url)}/{repo['repobranch']}"
        else:
            if repo["repourl"].find("https://github.com/") > -1:
                url = f"{repo['repourl'].replace('https://github.com/', 'https://raw.githubusercontent.com/')}/{repo['repobranch']}"
            else:
                url = repo["repourl"]
        return url

    async def sync_repository(self, session, repo, proxy):
        url = self.repository_url(repo)
        async with session.get(url + "/tpls_history.json", proxy=proxy) as response:
            response.raise_for_status()
            index = (await response.json(content_type=None))["har"]
        if not isinstance(index, dict):
            raise ValueError("仓库索引格式错误")
        source = {key: repo[key] for key in ("reponame", "repourl", "repobranch")}
        fields = ("id", "name", "version")
        existing = await self.db.pubtpl.list(**source, fields=fields, limit=None)
        versions = {row["name"]: int(row["version"] or 0) for row in existing}
        changes = []
        for item in index.values():
            if not item["name"] or not item["filename"]:
                raise ValueError("缺少模板名或文件名")
            version = int(item["version"])
            if item["name"] in versions and version <= versions[item["name"]]:
                continue
            if not item.get("content"):
                async with session.get(f"{url}/{quote(item['filename'])}", proxy=proxy) as response:
                    response.raise_for_status()
                    item["content"] = base64.b64encode(await response.read()).decode()
            subscription_har(item["content"])
            fields_to_save = (
                "name",
                "author",
                "comments",
                "content",
                "filename",
                "date",
                "version",
                "url",
                "update",
                "commenturl",
            )
            change = {key: item[key] for key in fields_to_save if key in item}
            changes.append({**change, **source, "repoacc": repo["repoacc"]})
        if not changes:
            return 0

        # Recheck configuration and versions after network I/O, before writing this repository.
        async with self.db.transaction() as sql_session:
            site = await self.db.site.get(1, fields=("repos",), sql_session=sql_session, to_dict=False)
            if repo not in json.loads(site.repos)["repos"]:
                raise ValueError("仓库配置已变化")
            rows = await self.db.pubtpl.list(**source, fields=fields, limit=None, sql_session=sql_session)
            current = {row["name"]: row for row in rows}
            for item in changes:
                row = current.get(item["name"])
                if row is None:
                    await self.db.pubtpl.add(item, sql_session=sql_session)
                elif int(item["version"]) > int(row["version"] or 0):
                    item["update"] = True
                    await self.db.pubtpl.mod(row["id"], sql_session=sql_session, **item)
        return len(changes)

    async def update(self, userid):
        SubscribeUpdatingHandler.updating = True
        try:
            site = await self.db.site.get(1, fields=("repos",))
            repos = json.loads(site["repos"])
            if int(time.time()) - int(repos["lastupdate"]) > 86400:
                failures = 0
                proxy = (random.choice(proxies) or {}).get("href") if proxies else None
                timeout = aiohttp.ClientTimeout(total=config.request_timeout)
                async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as session:
                    for repo in repos["repos"]:
                        name = repo["reponame"]
                        try:
                            count = await self.sync_repository(session, repo, proxy)
                        except Exception as exc:
                            failures += 1
                            reason = (
                                f"HTTP {exc.status}"
                                if isinstance(exc, aiohttp.ClientResponseError)
                                else type(exc).__name__
                            )
                            logger_web_handler.error("Subscription %s failed (%s)", name, reason)
                            await self.send_global_message(
                                {"code": 0, "message": f"{name} 同步失败（{reason}），保留原缓存。"}
                            )
                        else:
                            await self.send_global_message({"code": 1000, "message": f"{name} 更新了 {count} 个模板。"})
                if failures:
                    await self.close_all(4001, f"{failures} repositories failed")
                    return
                async with self.db.transaction() as sql_session:
                    current = await self.db.site.get(1, fields=("repos",), to_dict=False, sql_session=sql_session)
                    if current.repos != site["repos"]:
                        raise ValueError("仓库配置已变化")
                    repos["lastupdate"] = int(time.time())
                    await self.db.site.mod(1, repos=json.dumps(repos, ensure_ascii=False), sql_session=sql_session)
            await self.close_all(1000, "Update success")
        except Exception as exc:
            logger_web_handler.error("Subscription update failed for %s (%s)", userid, type(exc).__name__)
            await self.close_all(4006, "Update failed")
        finally:
            SubscribeUpdatingHandler.updating = False

    def on_message(self, message):
        return

    def on_close(self):
        for userid, ws in list(SubscribeUpdatingHandler.users.items()):
            if ws == self:
                SubscribeUpdatingHandler.users[userid].close(1000, "client close connection")
                SubscribeUpdatingHandler.users.pop(userid)
                break

    async def send_global_message(self, message):
        task = []
        for userid, ws in list(SubscribeUpdatingHandler.users.items()):
            if ws and ws.ws_connection and not ws.ws_connection.is_closing():
                task.append(ws.write_message(message))
            else:
                SubscribeUpdatingHandler.users.pop(userid)
        await asyncio.gather(*task)

    @addslash
    @authenticated
    async def open(self, userid):  # pylint: disable=arguments-differ,invalid-overridden-method
        user = self.current_user
        # 判断用户是否已经登录
        if not user:
            self.close(4403, "Forbidden: user not login or cookie expired")
            return

        # 判断是否为当前用户
        if user["id"] != int(userid):
            self.close(
                4403,
                "Forbidden: userid not match with cookie, please check your cookie or login again",
            )
            return

        # 判断用户是否为管理员
        adminflg = False
        if (user["id"] == int(userid)) and (user["role"] == "admin"):
            adminflg = True

        if not adminflg and len(SubscribeUpdatingHandler.users) >= config.websocket.max_connections_subscribe:
            self.close(4429, "Too many connections, please wait for a moment")
            return

        # 判断用户是否已经在列表中
        if userid in SubscribeUpdatingHandler.users:
            SubscribeUpdatingHandler.users[userid].close(1001, "Another client login, close this connection")
            SubscribeUpdatingHandler.users.pop(userid)
        SubscribeUpdatingHandler.users[userid] = self

        # 判断是否已经在更新中
        if SubscribeUpdatingHandler.updating:
            self.write_message({"code": 1000, "message": "正在更新中..."})
            return
        else:
            self.write_message({"code": 1000, "message": "开始更新..."})
            try:
                await self.update(userid)
            except Exception as e:
                SubscribeUpdatingHandler.updating = False
                raise e

    async def close_all(self, code, reason):
        for userid, ws in list(SubscribeUpdatingHandler.users.items()):
            if ws and ws.ws_connection and not ws.ws_connection.is_closing():
                ws.close(code, reason)
                SubscribeUpdatingHandler.users.pop(userid)
        SubscribeUpdatingHandler.users = {}


class SubscribeRefreshHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        await self.post(userid)

    @authenticated
    async def post(self, userid):
        try:
            user = self.current_user
            op = self.get_argument("op", "")
            if op == "":
                raise Exception("op参数为空")

            async with self.db.transaction() as sql_session:
                if (user["id"] == int(userid)) and (user["role"] == "admin"):
                    repos = json.loads((await self.db.site.get(1, fields=("repos",), sql_session=sql_session))["repos"])
                    repos["lastupdate"] = 0
                    await self.db.site.mod(
                        1,
                        repos=json.dumps(repos, ensure_ascii=False, indent=4),
                        sql_session=sql_session,
                    )
                    if op == "clear":
                        await self.db.pubtpl.clear(sql_session=sql_session)
                else:
                    raise Exception("没有权限操作")
        except Exception as e:
            logger_web_handler.error(
                "UserID: %s refresh Subscribe failed! Reason: %s",
                userid,
                str(e).replace("\\r\\n", "\r\n"),
                exc_info=config.traceback_print,
            )
            await self.render("utils_run_result.html", log=str(e), title="设置失败", flg="danger")
            return

        self.redirect(f"/subscribe/{int(userid)}/")
        return


class SubscribSignupReposHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        user = self.current_user
        if (user["id"] == int(userid)) and (user["role"] == "admin"):
            await self.render("pubtpl_register.html", userid=userid)
        else:
            await self.render(
                "utils_run_result.html",
                log="非管理员用户，不可设置",
                title="设置失败",
                flg="danger",
            )
            logger_web_handler.error(
                "UserID: %s browse Subscrib_signup_repos failed! Reason: 非管理员用户，不可设置",
                userid,
            )
        return

    @authenticated
    async def post(self, userid):
        try:
            user = self.current_user
            if (user["id"] == int(userid)) and (user["role"] == "admin"):
                envs = {}
                for key in self.request.body_arguments:
                    envs[key] = self.get_body_arguments(key)
                env = {}
                for k, v in envs.items():
                    if (v[0] == "false") or (v[0] == "true"):
                        env[k] = True if v[0] == "true" else False
                    else:
                        env[k] = v[0]

                if (env["reponame"] != "") and (env["repourl"] != "") and (env["repobranch"] != ""):
                    repos = json.loads((await self.db.site.get(1, fields=("repos",)))["repos"])
                    tmp = repos["repos"]
                    inflg = False

                    # 检查是否存在同名仓库
                    for repo in repos["repos"]:
                        if repo["reponame"] == env["reponame"]:
                            inflg = True
                            break

                    if inflg:
                        raise Exception("已存在同名仓库")
                    else:
                        tmp.append(env)
                        repos["repos"] = tmp
                        repos["lastupdate"] = 0
                        await self.db.site.mod(1, repos=json.dumps(repos, ensure_ascii=False, indent=4))
                else:
                    raise Exception("仓库名/url/分支不能为空")
            else:
                raise Exception("非管理员用户，不可设置")

        except Exception as e:
            logger_web_handler.error(
                "UserID: %s modify Subscribe_signup_repos failed! Reason: %s",
                userid,
                str(e).replace("\\r\\n", "\r\n"),
                exc_info=config.traceback_print,
            )
            await self.render("utils_run_result.html", log=str(e), title="设置失败", flg="danger")
            return

        await self.render(
            "utils_run_result.html",
            log="设置成功，请关闭操作对话框或刷新页面查看",
            title="设置成功",
            flg="success",
        )
        return


class GetReposInfoHandler(BaseHandler):
    @authenticated
    async def post(self, userid):
        try:
            user = self.current_user
            if (user["id"] == int(userid)) and (user["role"] == "admin"):
                envs = {}
                for key in self.request.body_arguments:
                    envs[key] = self.get_body_arguments(key)
                tmp = json.loads((await self.db.site.get(1, fields=("repos",)))["repos"])["repos"]
                repos = []
                for repoid, selected in envs.items():
                    if isinstance(selected[0], bytes):
                        selected[0] = selected[0].decode()
                    if selected[0] == "true":
                        repos.append(tmp[int(repoid)])
            else:
                raise Exception("非管理员用户，不可查看")
        except Exception as e:
            logger_web_handler.error(
                "UserID: %s get Subscribe_Repos_Info failed! Reason: %s",
                userid,
                str(e).replace("\\r\\n", "\r\n"),
                exc_info=config.traceback_print,
            )
            await self.render("utils_run_result.html", log=str(e), title="获取信息失败", flg="danger")
            return

        await self.render("pubtpl_reposinfo.html", repos=repos)
        return


class UnsubscribeReposHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        try:
            user = self.current_user
            if (user["id"] == int(userid)) and (user["role"] == "admin"):
                await self.render("pubtpl_unsubscribe.html", user=user)
            else:
                raise Exception("非管理员用户，不可设置")
            return
        except Exception as e:
            logger_web_handler.error(
                "UserID: %s browse UnSubscribe_Repos failed! Reason: %s",
                userid,
                str(e).replace("\\r\\n", "\r\n"),
                exc_info=config.traceback_print,
            )
            await self.render("utils_run_result.html", log=str(e), title="打开失败", flg="danger")
            return

    @authenticated
    async def post(self, userid):
        try:
            user = self.current_user
            if (user["id"] == int(userid)) and (user["role"] == "admin"):
                envs = {}
                for key in self.request.body_arguments:
                    envs[key] = self.get_body_arguments(key)
                env = {}
                for k, v in envs.items():
                    try:
                        env[k] = json.loads(v[0])
                    except Exception as e:
                        logger_web_handler.debug(
                            "Deserialize failed! Reason: %s",
                            str(e).replace("\\r\\n", "\r\n"),
                        )
                        env[k] = v[0]
                async with self.db.transaction() as sql_session:
                    repos = json.loads((await self.db.site.get(1, fields=("repos",), sql_session=sql_session))["repos"])
                    tmp = repos["repos"]
                    result = []
                    for i, j in enumerate(tmp):
                        # 检查是否存在同名仓库
                        if not env["selectedrepos"].get(str(i), False):
                            result.append(j)
                        else:
                            await self.db.pubtpl.clear(reponame=j["reponame"], sql_session=sql_session)
                    repos["repos"] = result
                    await self.db.site.mod(
                        1,
                        repos=json.dumps(repos, ensure_ascii=False, indent=4),
                        sql_session=sql_session,
                    )
            else:
                raise Exception("非管理员用户，不可设置")

        except Exception as e:
            logger_web_handler.error(
                "UserID: %s unsubscribe Subscribe_Repos failed! Reason: %s",
                userid,
                str(e).replace("\\r\\n", "\r\n"),
                exc_info=config.traceback_print,
            )
            await self.render("utils_run_result.html", log=str(e), title="设置失败", flg="danger")
            return

        await self.render(
            "utils_run_result.html",
            log="设置成功，请关闭操作对话框或刷新页面查看",
            title="设置成功",
            flg="success",
        )
        return


class ToggleRepoAccHandler(BaseHandler):
    @authenticated
    async def post(self, userid):
        try:
            user = self.current_user
            if (user["id"] == int(userid)) and (user["role"] == "admin"):
                repo_id = self.get_argument("repo_id", "")
                repo_acc = self.get_argument("repo_acc", "").lower() == "true"

                if repo_id == "":
                    raise Exception("仓库ID为空")

                async with self.db.transaction() as sql_session:
                    repos = json.loads((await self.db.site.get(1, fields=("repos",), sql_session=sql_session))["repos"])

                    try:
                        repo_id = int(repo_id)
                        if repo_id < 0 or repo_id >= len(repos["repos"]):
                            raise ValueError("仓库ID超出范围")

                        # 获取仓库名称
                        repo_name = repos["repos"][repo_id]["reponame"]

                        # 更新加速状态
                        repos["repos"][repo_id]["repoacc"] = repo_acc

                        # 保存更改
                        await self.db.site.mod(
                            1,
                            repos=json.dumps(repos, ensure_ascii=False, indent=4),
                            sql_session=sql_session,
                        )

                        msg = f"已成功{('开启' if repo_acc else '关闭')}仓库 {repo_name} 的加速"
                        logger_web_handler.info(
                            "UserID: %s toggle repo '%s' accelerate to '%s' success",
                            userid,
                            repo_name,
                            "on" if repo_acc else "off",
                        )
                        await self.render(
                            "utils_run_result.html",
                            log=msg,
                            title="设置成功",
                            flg="success",
                        )
                        return
                    except (ValueError, IndexError) as e:
                        raise Exception(f"操作失败: {str(e)}")
            else:
                raise Exception("非管理员用户，不可设置")
        except Exception as e:
            logger_web_handler.error(
                "UserID: %s toggle repo accelerate failed! Reason: %s",
                userid,
                str(e).replace("\\r\\n", "\r\n"),
                exc_info=config.traceback_print,
            )
            await self.render("utils_run_result.html", log=str(e), title="设置失败", flg="danger")
            return


handlers = [
    (r"/subscribe/(\d+)/", SubscribeHandler),
    (r"/subscribe/(\d+)/updating/", SubscribeUpdatingHandler),
    (r"/subscribe/refresh/(\d+)/", SubscribeRefreshHandler),
    (r"/subscribe/signup_repos/(\d+)/", SubscribSignupReposHandler),
    (r"/subscribe/(\d+)/get_reposinfo", GetReposInfoHandler),
    (r"/subscribe/unsubscribe_repos/(\d+)/", UnsubscribeReposHandler),
    (r"/subscribe/toggle_acc/(\d+)/", ToggleRepoAccHandler),
]
