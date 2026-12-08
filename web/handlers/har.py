#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-01 10:35:08
# pylint: disable=broad-exception-raised

from __future__ import annotations

import json
import re
import time
from io import BytesIO
from typing import TYPE_CHECKING, Sequence

import tornado
from tornado import httpclient

import config
from libs import utils
from libs.parse_url import parse_url
from web.handlers.base import BaseHandler, logger_web_handler

if TYPE_CHECKING:
    from libs import json_typing


class HAREditor(BaseHandler):
    async def get(self, id=None):
        if not self.current_user:
            self.redirect("/login")
            return
        tpl = None
        if id:
            tpl = await self.db.tpl.get(id, fields=("id", "userid", "browser", "tplurl"))
            if tpl and tpl.get("browser"):
                self.check_permission(tpl, "w")
                self.redirect(f"/tpl/{int(tpl['id'])}/browser")
                return
            self.check_permission(tpl)
        filename, _, repository = self.get_argument("tplurl", "|").partition("|")
        harname = self.get_argument("name", filename)
        reponame = self.get_argument("reponame", repository)
        workbench = self.get_argument("workbench", "") == "1" and not id
        self.set_header("Cache-Control", "no-store")
        self.set_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
        source_name, _, source_repo = ((tpl or {}).get("tplurl") or "").partition("|")
        return await self.render(
            "har/template_editor.html",
            tplid=id,
            owner=self.current_user["id"],
            workbench=workbench,
            source_name=harname or source_name,
            source_repo=reponame or source_repo,
            init_url=self.get_argument("url", ""),
            init_cookie=self.get_argument("cookie", ""),
            push_id="",
            jinja_globals=sorted(utils.jinja_globals),
        )

    async def post(self, id=None):
        self.set_header("Cache-Control", "no-store")
        if not id:
            reponame = self.get_argument("reponame", "")
            harname = self.get_argument("name", "")
            if not (reponame and harname):
                await self.finish(dict(filename="", har={}, env={}, setting={}, readonly=False))
                return
            rows = await self.db.pubtpl.list(
                filename=harname,
                reponame=reponame,
                fields=("id", "name", "content", "comments"),
            )
            if not rows:
                raise tornado.web.HTTPError(404, reason="此模板不存在")
            raw = json.loads(rows[0]["content"])
            if isinstance(raw, list):
                raw = self.fetcher.tpl2har(raw)
            await self.finish(
                dict(
                    filename=rows[0]["name"] or "未命名模板",
                    har=raw,
                    env={},
                    setting=dict(
                        sitename=rows[0]["name"] or "",
                        siteurl="",
                        note=rows[0]["comments"] or "",
                        banner="",
                        interval="",
                    ),
                    readonly=False,
                )
            )
            return
        user = self.current_user
        taskid = self.get_query_argument("taskid", "")

        async with self.db.transaction() as sql_session:
            tpl = self.check_permission(
                await self.db.tpl.get(
                    id,
                    fields=(
                        "id",
                        "userid",
                        "sitename",
                        "siteurl",
                        "banner",
                        "note",
                        "interval",
                        "browser",
                        "har",
                        "variables",
                        "lock",
                        "init_env",
                    ),
                    sql_session=sql_session,
                )
            )

            if tpl.get("browser"):
                raise tornado.web.HTTPError(400, reason="此模板使用浏览器签到脚本")
            tpl["har"] = await self.db.user.decrypt(
                tpl["userid"], tpl["har"], sql_session=sql_session
            )
            tpl["variables"] = json.loads(tpl["variables"])
            if not tpl["init_env"]:
                tpl["init_env"] = "{}"
            envs = json.loads(tpl["init_env"])
            if taskid:
                if not user:
                    raise tornado.web.HTTPError(403)
                task = self.check_permission(
                    await self.db.task.get(
                        taskid, fields=("userid", "tplid", "init_env"), sql_session=sql_session
                    ),
                    "w",
                )
                if str(task["tplid"]) != str(id):
                    raise tornado.web.HTTPError(404)
                if task["init_env"]:
                    task_envs = await self.db.user.decrypt(
                        user["id"], task["init_env"], sql_session=sql_session
                    )
                    envs.update(task_envs)

            # await self.db.tpl.mod(id, atime=time.time(), sql_session=sql_session)
        await self.finish(
            dict(
                filename=tpl["sitename"] or "未命名模板",
                har=tpl["har"],
                env=dict((x, envs[x] if x in envs else "") for x in tpl["variables"]),
                setting=dict(
                    sitename=tpl["sitename"],
                    siteurl=tpl["siteurl"],
                    note=tpl["note"],
                    banner=tpl["banner"],
                    interval=tpl["interval"] or "",
                ),
                readonly=not tpl["userid"]
                or not self.permission(tpl, "w")
                or tpl["lock"],
            )
        )


class HARTest(BaseHandler):
    async def post(self) -> None:
        self.evil(+1)
        try:
            if "json" in self.request.headers["Content-Type"]:
                self.request.body = self.request.body.replace(b"\xc2\xa0", b" ")
        except Exception as e:
            logger_web_handler.debug("HARTest Replace error: %s", e)
        data: json_typing.HARTest = json.loads(self.request.body)
        # 限制URL长度，避免过长的URL导致正则匹配问题
        url = data["request"]["url"].strip()[:1200]
        FOR_START = re.compile(
            r"^{%\s*for\s+(\w+)\s+in\s+(\w+|list\([\s\S]*\)|range\([\s\S]*\))\s*%}"
        ).match(url)  # pylint: disable=invalid-name
        WHILE_START = re.compile(r"^{%\s*while\s+([\s\S]*)\s*%}").match(url)  # pylint: disable=invalid-name
        IF_START = re.compile(r"^{%\s*if\s+(.+)\s*%}").match(url)  # pylint: disable=invalid-name
        ELSE_START = re.compile(r"^{%\s*else\s*%}").match(url)  # pylint: disable=invalid-name
        PARSE_END = re.compile(r"^{%\s*end(for|if)\s*%}").match(url)  # pylint: disable=invalid-name
        if FOR_START or WHILE_START or IF_START or ELSE_START or PARSE_END:
            from libs.safe_eval import safe_eval
            tmp = {"env": data["env"], "rule": data["rule"]}
            tmp["request"] = {
                "method": "GET",
                "url": "api://util/unicode?content=",
                "headers": [],
                "cookies": [],
            }  # type: ignore
            req, rule, env = self.fetcher.build_request(tmp)
            if FOR_START:
                _target = FOR_START.group(1)
                _from_var = FOR_START.group(2)
                _from = env["variables"].get(_from_var, [])
                try:
                    if _from_var.startswith(("list(", "range(")):
                        _from = safe_eval(_from_var, env["variables"])
                    if not isinstance(_from, Sequence):
                        raise Exception("for 循环只支持可迭代类型及变量")
                    env["variables"]["loop_index0"] = str(
                        env["variables"].get("loop_index0", 0)
                    )
                    env["variables"]["loop_index"] = str(
                        env["variables"].get("loop_index", 1)
                    )
                    env["variables"]["loop_first"] = str(
                        env["variables"].get("loop_first", True)
                    )
                    env["variables"]["loop_last"] = str(
                        env["variables"].get("loop_last", False)
                    )
                    env["variables"]["loop_length"] = str(
                        env["variables"].get("loop_length", len(_from))
                    )
                    env["variables"]["loop_revindex0"] = str(
                        env["variables"].get("loop_revindex0", len(_from) - 1)
                    )
                    env["variables"]["loop_revindex"] = str(
                        env["variables"].get("loop_revindex", len(_from))
                    )
                    res = f"循环内赋值变量: {_target}, 循环列表变量: {_from_var}, 循环次数: {len(_from)}, \r\n循环列表内容: {list(_from)}."
                    code = 200
                except NameError as e:
                    logger_web_handler.debug(
                        "for 循环变量错误: %s", e, exc_info=config.traceback_print
                    )
                    res = f"循环变量错误: {e}"
                    code = 500
                except ValueError as e:
                    code = 500
                    if str(e).startswith("<class 'NameError'>:"):
                        e_str = str(e).replace("<class 'NameError'>", "NameError")
                        logger_web_handler.debug(
                            "for 循环变量错误: %s",
                            e_str,
                            exc_info=config.traceback_print,
                        )
                        res = f"循环变量错误: {e_str}"
                    else:
                        e_str = str(e).replace("<class 'ValueError'>", "ValueError")
                        logger_web_handler.debug(
                            "for 循环错误: %s", e_str, exc_info=config.traceback_print
                        )
                        res = f"for 循环错误: {e_str}"
                except Exception as e:
                    logger_web_handler.debug(
                        "for 循环错误: %s", e, exc_info=config.traceback_print
                    )
                    res = f"for 循环错误: {e}"
                    code = 500
                res += "\r\n此页面仅用于显示循环信息, 禁止在此页面提取变量"
                response = httpclient.HTTPResponse(
                    request=req, code=code, buffer=BytesIO(str(res).encode())
                )
            elif WHILE_START:
                try:
                    env["variables"]["loop_index0"] = str(
                        env["variables"].get("loop_index0", 0)
                    )
                    env["variables"]["loop_index"] = str(
                        env["variables"].get("loop_index", 1)
                    )
                    condition = safe_eval(WHILE_START.group(1), env["variables"])
                    condition = (
                        "while 循环判断结果: true"
                        if condition
                        else "while 循环判断结果: false"
                    )
                    code = 200
                except NameError as e:
                    logger_web_handler.debug(
                        "while 循环判断结果: false, error: %s",
                        e,
                        exc_info=config.traceback_print,
                    )
                    condition = "while 循环判断结果: false"
                    code = 200
                except ValueError as e:
                    if len(str(e)) > 20 and str(e)[:20] == "<class 'NameError'>:":
                        logger_web_handler.debug(
                            "while 循环判断结果: false, error: %s",
                            e,
                            exc_info=config.traceback_print,
                        )
                        condition = "while 循环判断结果: false"
                        code = 200
                    else:
                        logger_web_handler.debug(
                            "while 循环条件错误: %s, 条件表达式: %s",
                            e,
                            WHILE_START.group(1),
                            exc_info=config.traceback_print,
                        )
                        e_str = str(e).replace("<class 'ValueError'>", "ValueError")
                        condition = f"while 循环条件错误: {e_str}\r\n条件表达式: {WHILE_START.group(1)}"
                        code = 500
                except Exception as e:
                    logger_web_handler.debug(
                        "while 循环条件错误: %s, 条件表达式: %s",
                        e,
                        WHILE_START.group(1),
                        exc_info=config.traceback_print,
                    )
                    condition = (
                        f"while 循环条件错误: {e}\r\n条件表达式: {WHILE_START.group(1)}"
                    )
                    code = 500
                condition += "\r\n此页面仅用于显示循环判断结果, 禁止在此页面提取变量"
                response = httpclient.HTTPResponse(
                    request=req, code=code, buffer=BytesIO(str(condition).encode())
                )
            elif IF_START:
                try:
                    condition = safe_eval(IF_START.group(1), env["variables"])
                    condition = "判断结果: true" if condition else "判断结果: false"
                    code = 200
                except NameError as e:
                    logger_web_handler.debug(
                        "判断结果: false, error: %s", e, exc_info=config.traceback_print
                    )
                    condition = False
                except ValueError as e:
                    if len(str(e)) > 20 and str(e)[:20] == "<class 'NameError'>:":
                        logger_web_handler.debug(
                            "判断结果: false, error: %s",
                            e,
                            exc_info=config.traceback_print,
                        )
                        condition = False
                    else:
                        logger_web_handler.debug(
                            "判断条件错误: %s, 条件表达式: %s",
                            e,
                            IF_START.group(1),
                            exc_info=config.traceback_print,
                        )
                        e_str = str(e).replace("<class 'ValueError'>", "ValueError")
                        condition = (
                            f"判断条件错误: {e_str}\r\n条件表达式: {IF_START.group(1)}"
                        )
                        code = 500
                except Exception as e:
                    logger_web_handler.debug(
                        "判断条件错误: %s, 条件表达式: %s",
                        e,
                        IF_START.group(1),
                        exc_info=config.traceback_print,
                    )
                    condition = f"判断条件错误: {e}\r\n条件表达式: {IF_START.group(1)}"
                    code = 500
                condition += "\r\n此页面仅用于显示判断结果, 禁止在此页面提取变量"
                response = httpclient.HTTPResponse(
                    request=req, code=code, buffer=BytesIO(str(condition).encode())
                )
            else:
                exc = httpclient.HTTPError(405, "结束等控制语句不支持在单条请求中测试")  # type: ignore
                response = httpclient.HTTPResponse(
                    request=req,
                    code=exc.code,
                    reason=exc.message,
                    buffer=BytesIO(str(exc).encode()),
                )
            env["session"].extract_cookies_to_jar(response.request, response)
            success, _ = self.fetcher.run_rule(response, rule, env)
            result = {
                "success": success,
                "har": self.fetcher.response2har(response),
                "env": {
                    "variables": env["variables"],
                    "session": env["session"].to_json(),
                },
            }
        else:
            # 从环境变量中获取代理设置
            data['env'].pop('allow_relogin', None)
            _proxy = parse_url(data["env"]["variables"].get("_proxy", ""))
            if _proxy:
                proxy = {
                    "scheme": _proxy["scheme"],
                    "host": _proxy["host"],
                    "port": _proxy["port"],
                    "username": _proxy["username"],
                    "password": _proxy["password"],
                }
                # 使用指定的代理执行请求
                ret = await self.fetcher.fetch(data, proxy=proxy)
            else:
                ret = await self.fetcher.fetch(data)

            # 保存任务执行结果，确保代理设置被保留在环境变量中
            # 如果在请求过程中修改了_proxy，这里会保留修改后的值
            result = {
                "success": ret["success"],
                "har": self.fetcher.response2har(ret["response"]),
                "env": {
                    "variables": ret["env"]["variables"],
                    "session": ret["env"]["session"].to_json(),
                },
            }

        await self.finish(result)


class HARSave(BaseHandler):
    @property
    def env(self):
        return self.fetcher.jinja_env

    @staticmethod
    def get_variables(env, tpl):
        from jinja2 import meta
        variables = set()
        extracted = set(utils.jinja_globals.keys())
        loop_extracted = set(
            (
                "loop_index0",
                "loop_index",
                "loop_first",
                "loop_last",
                "loop_length",
                "loop_revindex0",
                "loop_revindex",
                "loop_depth",
                "loop_depth0",
            )
        )
        for entry in tpl:
            req = entry["request"]
            rule = entry["rule"]
            var = set()

            def _get(obj, key):
                if not obj.get(key):
                    return
                try:
                    ast = env.parse(obj[key])
                except Exception as e:
                    logger_web_handler.debug(
                        "Parse %s from env failed: %s",
                        obj[key],
                        e,
                        exc_info=config.traceback_print,
                    )
                    return
                var.update(meta.find_undeclared_variables(ast))  # pylint: disable=cell-var-from-loop

            _get(req, "method")
            _get(req, "url")
            _get(req, "data")
            for header in req["headers"]:
                _get(header, "name")
                _get(header, "value")
            for cookie in req["cookies"]:
                _get(cookie, "name")
                _get(cookie, "value")

            variables.update(var - extracted - loop_extracted)
            extracted.update(set(x["name"] for x in rule.get("extract_variables", [])))
        return variables

    @tornado.web.authenticated
    async def post(self, id):
        self.evil(+1)
        reponame = self.get_argument("reponame", "")
        harname = self.get_argument("name", "")
        userid = self.current_user["id"]
        try:
            if "json" in self.request.headers["Content-Type"]:
                self.request.body = self.request.body.replace(b"\xc2\xa0", b" ")
        except Exception as e:
            logger_web_handler.debug(
                "HARSave Replace error: %s", e, exc_info=config.traceback_print
            )
        data = json.loads(self.request.body)

        async with self.db.transaction() as sql_session:
            har = await self.db.user.encrypt(
                userid, data["har"], sql_session=sql_session
            )
            tpl = await self.db.user.encrypt(
                userid, data["tpl"], sql_session=sql_session
            )
            variables = list(self.get_variables(self.env, data["tpl"]))
            init_env = {}
            try:
                from jinja2.nodes import Filter, Name
                ast = self.env.parse(data["tpl"])
                for x in ast.find_all(Filter):
                    if (
                        x.name == "default"
                        and isinstance(x.node, Name)
                        and len(x.args) > 0
                        and x.node.name in variables
                        and x.node.name not in init_env
                    ):
                        try:
                            init_env[x.node.name] = x.args[0].as_const()
                        except Exception as e:
                            logger_web_handler.debug(
                                "HARSave init_env error: %s",
                                e,
                                exc_info=config.traceback_print,
                            )
            except Exception as e:
                logger_web_handler.debug(
                    "HARSave ast error: %s", e, exc_info=config.traceback_print
                )
            variables = json.dumps(variables)
            init_env = json.dumps(init_env)
            group_name = "None"
            if id:
                _tmp = self.check_permission(
                    await self.db.tpl.get(
                        id, fields=("id", "userid", "lock", "browser"), sql_session=sql_session
                    ),
                    "w",
                )
                if _tmp.get("browser"):
                    raise tornado.web.HTTPError(400, reason="此模板使用浏览器签到脚本")
                if not _tmp["userid"]:
                    self.set_status(403)
                    await self.finish("公开模板不允许编辑")
                    return
                if _tmp["lock"]:
                    self.set_status(403)
                    await self.finish("模板已锁定")
                    return

                await self.db.tpl.mod(
                    id,
                    har=har,
                    tpl=tpl,
                    variables=variables,
                    init_env=init_env,
                    sql_session=sql_session,
                )
                group_name = (
                    await self.db.tpl.get(
                        id, fields=("_groups",), sql_session=sql_session
                    )
                )["_groups"]
            else:
                try:
                    id = await self.db.tpl.add(
                        userid,
                        har,
                        tpl,
                        variables,
                        init_env=init_env,
                        sql_session=sql_session,
                    )
                except Exception as e:
                    if "max_allowed_packet" in str(e):
                        raise Exception(
                            "har大小超过MySQL max_allowed_packet 限制; \n" + str(e)
                        ) from e
                if not id:
                    raise Exception("create tpl error")

        setting = data.get("setting", {})
        await self.db.tpl.mod(
            id,
            tplurl=f"{harname}|{reponame}",
            sitename=setting.get("sitename"),
            siteurl=setting.get("siteurl"),
            note=setting.get("note"),
            interval=setting.get("interval") or None,
            mtime=time.time(),
            updateable=0,
            _groups=group_name,
            sql_session=sql_session,
        )
        await self.finish({"id": id})


class GetCookiesPage(BaseHandler):
    """Cookie 抓取页面。"""

    async def get(self) -> None:
        await self.render("get_cookies.html")


class GetCookiesAPI(BaseHandler):
    """Cookie 抓取 API。

    请求体:
        {
            "url": "https://...",
            "user_agent": "..."  // 可选
        }
    响应:
        {"ok": true, "cookies": "k1=v1; k2=v2", "storage_state": {...}, ...}
    """

    @tornado.web.authenticated
    async def post(self) -> None:
        self.evil(+1)

        from libs import playwright_capture

        if not playwright_capture.is_available():
            self.set_status(503)
            await self.finish(
                {
                    "ok": False,
                    "error": "Playwright 未安装，请运行: pip install playwright && playwright install chromium",
                }
            )
            return

        try:
            payload = json.loads(self.request.body or b"{}")
        except json.JSONDecodeError as e:
            self.set_status(400)
            await self.finish({"ok": False, "error": f"请求体不是合法 JSON: {e}"})
            return

        url = payload.get("url")
        if not isinstance(url, str):
            self.set_status(400)
            await self.finish({"ok": False, "error": "url 字段必填"})
            return

        # 验证 URL
        try:
            playwright_capture.validate_url(url)
        except ValueError as e:
            self.set_status(400)
            await self.finish({"ok": False, "error": str(e)})
            return

        user_agent = payload.get("user_agent")

        try:
            result = await playwright_capture.capture_cookies(
                url=url,
                user_agent=user_agent,
            )
        except Exception as e:
            from libs.ai.redact import redact_secrets

            logger_web_handler.error(
                "get_cookies 异常: %s", e, exc_info=config.traceback_print
            )
            self.set_status(500)
            await self.finish(
                {"ok": False, "error": f"内部错误: {redact_secrets(str(e))}"}
            )
            return

        await self.finish(result)


class GetCookiesExtension(BaseHandler):
    """下载 Get-Cookies 浏览器扩展（ZIP 包）。"""

    async def get(self) -> None:
        import io
        import os
        import zipfile

        extension_dir = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "static",
            "get-cookies-extension",
        )

        if not os.path.isdir(extension_dir):
            self.set_status(404)
            await self.finish({"ok": False, "error": "扩展文件不存在"})
            return

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(extension_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    arc_name = os.path.relpath(file_path, extension_dir)
                    zf.write(file_path, arc_name)

        self.set_header("Content-Type", "application/zip")
        self.set_header(
            "Content-Disposition", 'attachment; filename="get-cookies-extension.zip"'
        )
        await self.finish(buf.getvalue())


handlers = [
    (r"/tpl/(\d+)/edit", HAREditor),
    (r"/tpl/(\d+)/save", HARSave),
    (r"/har/edit", HAREditor),
    (r"/har/save/?(\d+)?", HARSave),
    (r"/har/test", HARTest),
    (r"/get_cookies", GetCookiesAPI),
    (r"/get_cookies/page", GetCookiesPage),
    (r"/get_cookies/extension", GetCookiesExtension),
]
