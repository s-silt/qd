#!/usr/bin/env python
# -*- coding: utf-8 -*-
# pylint: disable=broad-exception-raised

import asyncio
import base64
import datetime
import functools
import html
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib
from typing import Optional
from zoneinfo import ZoneInfo

import regex
from tornado import gen
from tornado.ioloop import IOLoop
from tornado.web import HTTPError, authenticated
from yarl import URL

import config
from config import delay_max_timeout, strtobool
from libs.log import Log
from libs.security import resolve_blocked_reason
from web.handlers.base import BaseHandler, logger_web_handler

logger_web_util = Log("QD.Web.Util").getlogger()
_UNSET = object()
ddddocr = _UNSET
aiohttp = None


def _resolve_ddddocr():
    global ddddocr
    if ddddocr is not _UNSET:
        return ddddocr
    try:
        import ddddocr as _mod  # type: ignore
        ddddocr = _mod
    except ImportError as e:
        if config.display_import_warning:
            logger_web_util.warning(
                'Import DdddOCR module falied: "%s". \nTips: This warning message is only for prompting, it will not affect running of QD framework.',
                e,
            )
        ddddocr = None
    return ddddocr


def request_parse(req_data):
    """解析请求数据并以json形式返回"""
    if req_data.method == "POST":
        data = req_data.body_arguments
    elif req_data.method == "GET":
        data = req_data.arguments
    return data


GMT_FORMAT = "%a, %d %b %Y %H:%M:%S GMT"


def _write_json_rtv(handler, rtv):
    # Keep untrusted strings valid JSON even if the payload is embedded in an HTML page.
    body = json.dumps(rtv, ensure_ascii=False).translate({60: r"\u003c", 62: r"\u003e", 38: r"\u0026"})
    handler.set_header("Content-Type", "application/json; charset=UTF-8")
    handler.set_header("X-Content-Type-Options", "nosniff")
    handler.write(body)


def _tool_pattern(pattern, data, flags=0):
    if len(pattern) > 512 or len(data) > 65536:
        raise ValueError("正则输入过长")
    compiled = regex.compile(pattern, flags | regex.VERSION0)
    if compiled.groups > 32:
        raise ValueError("正则捕获组过多")
    return compiled


class _BaseDelayHandler(BaseHandler):
    _inclusive_limit = True
    _limit_msg = "Error, limited by delay_max_timeout, delay {seconds} second."

    async def _run_delay(self, raw_seconds):
        try:
            seconds = float(raw_seconds)
        except Exception as e:
            logger_web_handler.debug(
                "Error, delay 0.0 second: %s", e, exc_info=config.traceback_print
            )
            self.write("Error, delay 0.0 second.")
            return
        if seconds < 0:
            seconds = 0.0
        elif (seconds >= delay_max_timeout) if self._inclusive_limit else (seconds > delay_max_timeout):
            seconds = delay_max_timeout
            await gen.sleep(seconds)
            self.write(self._limit_msg)
            return
        await gen.sleep(seconds)
        self.write(f"delay {seconds} second.")


class UtilDelayParaHandler(_BaseDelayHandler):
    async def get(self):
        await self._run_delay(self.get_argument("seconds", 0))


class UtilDelayIntHandler(_BaseDelayHandler):
    _inclusive_limit = False

    async def get(self, seconds):
        await self._run_delay(seconds)


class UtilDelayHandler(_BaseDelayHandler):
    async def get(self, seconds):
        try:
            sec = float(seconds)
        except Exception as e:
            logger_web_handler.debug(
                "Error, delay 0.0 second: %s", e, exc_info=config.traceback_print
            )
            self.write("Error, delay 0.0 second.")
            return
        if sec < 0:
            sec = 0.0
        elif sec >= delay_max_timeout:
            sec = delay_max_timeout
            await gen.sleep(sec)
            self.write(f"Error, limited by {delay_max_timeout}, delay {sec} second.")
            return
        await gen.sleep(sec)
        self.write(f"delay {sec} second.")


def yearday(year):
    return "366" if (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0) else "365"


class _SharedGetPostHandler(BaseHandler):
    async def post(self):
        return await self.get()


class TimeStampHandler(_SharedGetPostHandler):
    async def get(self):
        rtv = {}
        try:
            ts = self.get_argument("ts", "")
            dt = self.get_argument("dt", "")
            time_format = self.get_argument("form", "") or "%Y-%m-%d %H:%M:%S"
            cst_tz = ZoneInfo("Asia/Shanghai")
            utc_tz = ZoneInfo("UTC")
            tmp = datetime.datetime.fromtimestamp

            if dt:
                ts = datetime.datetime.strptime(dt, time_format).timestamp()

            if ts:
                full_ts = float(ts)
            else:
                full_ts = time.time()
                rtv["本机时间"] = tmp(full_ts).strftime(time_format)

            rtv["完整时间戳"] = full_ts
            rtv["时间戳"] = int(full_ts)
            rtv["16位时间戳"] = int(full_ts * 1000000)
            rtv["周"] = tmp(full_ts).strftime("%w/%W")
            rtv["日"] = f"{tmp(full_ts).strftime('%j')}/{yearday(tmp(full_ts).year)}"
            rtv["北京时间"] = tmp(full_ts, cst_tz).strftime(time_format)
            rtv["GMT格式"] = tmp(full_ts, utc_tz).strftime(GMT_FORMAT)
            rtv["ISO格式"] = tmp(full_ts, utc_tz).isoformat().split("+")[0] + "Z"
            rtv["状态"] = "200"
        except Exception:
            rtv["状态"] = "输入无效或处理失败"

        _write_json_rtv(self, rtv)


class UniCodeHandler(_SharedGetPostHandler):
    async def get(self):
        rtv = {}
        try:
            content = self.get_argument("content", "")
            html_unescape = self.get_argument("html_unescape", "false")
            tmp = (
                bytes(content, "unicode_escape")
                .decode("utf-8")
                .replace(r"\u", r"\\u")
                .replace(r"\\\u", r"\\u")
            )
            tmp = (
                bytes(tmp, "utf-8")
                .decode("unicode_escape")
                .encode("utf-8")
                .replace(b"\xc2\xa0", b"\xa0")
                .decode("unicode_escape")
            )
            if strtobool(html_unescape):
                tmp = html.unescape(tmp)
            rtv["转换后"] = tmp
            rtv["状态"] = "200"
        except Exception:
            rtv["状态"] = "输入无效或处理失败"
        _write_json_rtv(self, rtv)


class GB2312Handler(_SharedGetPostHandler):
    async def get(self):
        rtv = {}
        try:
            rtv["转换后"] = urllib.parse.quote(self.get_argument("content", ""), encoding="gb2312")
            rtv["状态"] = "200"
        except Exception:
            rtv["状态"] = "输入无效或处理失败"
        _write_json_rtv(self, rtv)


class UrlDecodeHandler(_SharedGetPostHandler):
    async def get(self):
        rtv = {}
        try:
            content = self.get_argument("content", "")
            encoding = self.get_argument("encoding", "utf-8")
            unquote_fn = urllib.parse.unquote_plus if strtobool(self.get_argument("unquote_plus", "false")) else urllib.parse.unquote
            rtv["转换后"] = unquote_fn(content, encoding=encoding)
            rtv["状态"] = "200"
        except Exception:
            rtv["状态"] = "输入无效或处理失败"
        _write_json_rtv(self, rtv)


class UtilRegexHandler(_SharedGetPostHandler):
    async def get(self):
        rtv = {}
        try:
            data = self.get_argument("data", "")
            pattern = _tool_pattern(self.get_argument("p", ""), data, regex.IGNORECASE)
            ds = pattern.findall(data, timeout=0.2)
            rtv["数据"] = {cnt + 1: d for cnt, d in enumerate(ds)}
            rtv["状态"] = "OK"
        except TimeoutError:
            rtv["状态"] = "正则运算超时"
        except (ValueError, regex.error, IndexError):
            rtv["状态"] = "正则表达式或输入无效"
        _write_json_rtv(self, rtv)


class UtilStrReplaceHandler(_SharedGetPostHandler):
    async def get(self):
        rtv = {}
        try:
            s = self.get_argument("s", "")
            replacement = self.get_argument("t", "")
            if len(replacement) > 1024:
                raise ValueError("替换内容过长")
            pattern = _tool_pattern(self.get_argument("p", ""), s)
            result_size = len(s)

            def substitute(match):
                nonlocal result_size
                value = match.expand(replacement)
                result_size += len(value) - len(match.group())
                if result_size > 1024 * 1024:
                    raise ValueError("替换结果过长")
                return value

            replaced = pattern.sub(substitute, s, timeout=0.2)
            rtv["原始字符串"] = s
            rtv["处理后字符串"] = replaced
            rtv["状态"] = "OK"
            if self.get_argument("r", "") == "text":
                self.write(html.escape(replaced))
                return
        except TimeoutError:
            rtv["状态"] = "正则运算超时"
        except (ValueError, regex.error, IndexError):
            rtv["状态"] = "正则表达式或输入无效"
        _write_json_rtv(self, rtv)


class UtilRSAHandler(BaseHandler):
    def _exec_rsa(self, is_post: bool):
        try:
            key = self.get_argument("key", "")
            data = self.get_argument("data", "")
            func = self.get_argument("f", "encode")
            if not (key and data and func):
                self.write("参数不完整，请确认")
                return
            if is_post:
                lines = "\n".join(
                    line if "--" in line else line.replace(" ", "+")
                    for line in key.split("\n")
                ) + "\n"
                data = data.replace(" ", "+")
            else:
                headers = re.findall("-----.*?-----", key)
                if len(headers) != 2:
                    self.write("证书格式错误")
                    return
                body = key
                for hdr in headers:
                    body = body.replace(hdr, "")
                chunks = [body[i : i + 63] for i in range(0, len(body), 63)]
                lines = headers[0] + "\n" + "".join(c + "\n" for c in chunks) + headers[1]

            from Crypto import Random
            from Crypto.Cipher import PKCS1_v1_5
            from Crypto.PublicKey import RSA

            cipher_rsa = PKCS1_v1_5.new(RSA.import_key(lines))
            if "encode" in func:
                self.write(base64.b64encode(cipher_rsa.encrypt(data.encode("utf8"))).decode("utf8"))
            elif "decode" in func:
                self.write(cipher_rsa.decrypt(base64.b64decode(data), Random.new().read).decode("utf8"))
            else:
                self.write("功能选择错误")
        except Exception:
            self.write("RSA 参数无效或处理失败")

    async def get(self):
        self._exec_rsa(False)

    async def post(self):
        self._exec_rsa(True)


class ToolboxInputError(ValueError):
    def __init__(self, public_message):
        super().__init__(public_message)
        self.public_message = public_message


class _BaseToolboxHandler(BaseHandler):
    def _write_text(self, text):
        self.set_header("Content-Type", "text/plain; charset=UTF-8")
        self.set_header("X-Content-Type-Options", "nosniff")
        self.finish(text or "")

    def _toolbox_error(self, exc):
        if isinstance(exc, ToolboxInputError):
            self._write_text(exc.public_message)
        else:
            logger_web_handler.exception("记事本请求处理失败")
            self._write_text("记事本请求处理失败，请检查参数")

    async def _auth_userid(self, email, pwd, sql_session):
        if not (
            await self.db.user.challenge_md5(email, pwd, sql_session=sql_session)
            or await self.db.user.challenge(email, pwd, sql_session=sql_session)
        ):
            raise ToolboxInputError("账号密码错误")
        return (await self.db.user.get(email=email, fields=("id",), sql_session=sql_session))["id"]

    async def _load_user_notepads(self, userid):
        notepadlist = await self.db.notepad.list(
            fields=("notepadid", "content"),
            limit=config.notepad_limit,
            userid=userid,
        )
        notepadlist.sort(key=lambda x: x["notepadid"])
        if not notepadlist:
            if await self.db.user.get(id=userid, fields=("id",)) is not None:
                await self.db.notepad.add(dict(userid=userid, notepadid=1))
                notepadlist = await self.db.notepad.list(
                    fields=("notepadid", "content"),
                    limit=config.notepad_limit,
                    userid=userid,
                )
            else:
                raise HTTPError(404, log_message="用户不存在或未创建记事本", reason="用户不存在或未创建记事本")
        return notepadlist

    async def _write_or_append_notepad(self, userid, notepadid, current_content, f, sql_session):
        new_data = self.get_argument("data", "")
        text_data = current_content
        if "write" in f:
            text_data = new_data
            await self.db.notepad.mod(userid, notepadid, content=text_data, sql_session=sql_session)
        elif "append" in f:
            text_data = f"{text_data}\r\n{new_data}" if text_data is not None else new_data
            await self.db.notepad.mod(userid, notepadid, content=text_data, sql_session=sql_session)
        return text_data


class ToolboxHandler(_BaseToolboxHandler):
    async def get(self, userid):
        if self.current_user["isadmin"] or self.check_permission({"userid": int(userid)}, "r"):
            await self.render("toolbox.html", userid=userid)

    async def post(self, userid):
        try:
            email = self.get_argument("email", "")
            pwd = self.get_argument("pwd", "")
            f = self.get_argument("f", "")
            if not (email and pwd and f):
                raise ToolboxInputError("参数不完整，请确认")
            async with self.db.transaction() as sql_session:
                uid = await self._auth_userid(email, pwd, sql_session)
                notepadid = self.get_argument("id_notepad", 1)
                current = (await self.db.notepad.get(uid, notepadid, fields=("content",), sql_session=sql_session))["content"]
                content = await self._write_or_append_notepad(uid, notepadid, current, f, sql_session)
            self._write_text(content)
        except Exception as e:
            self._toolbox_error(e)


class ToolboxNotepadHandler(_BaseToolboxHandler):
    @authenticated
    async def get(self, userid=None, notepadid=1):
        if userid is None:
            raise HTTPError(405)
        if self.current_user["isadmin"] or self.check_permission({"userid": int(userid)}, "r"):
            notepadlist = await self._load_user_notepads(userid)
            nid = notepadlist[-1]["notepadid"] if int(notepadid) == 0 else int(notepadid)
            await self.render("toolbox-notepad.html", notepad_id=nid, notepad_list=notepadlist, userid=userid)

    async def post(self, userid=None):
        try:
            email = self.get_argument("email", "")
            pwd = self.get_argument("pwd", "")
            f = self.get_argument("f", "")
            if not (email and pwd and f):
                raise ToolboxInputError("参数不完整，请确认")
            async with self.db.transaction() as sql_session:
                uid = await self._auth_userid(email, pwd, sql_session)
                notepadid = int(self.get_argument("id_notepad", 1))
                notepad = await self.db.notepad.get(uid, notepadid, fields=("content",), sql_session=sql_session)
                if not notepad:
                    if notepadid == 1:
                        await self.db.notepad.add(dict(userid=uid, notepadid=notepadid), sql_session=sql_session)
                    else:
                        raise ToolboxInputError("记事本不存在")
                content = await self._write_or_append_notepad(uid, notepadid, notepad["content"], f, sql_session)
            self._write_text(content)
        except Exception as e:
            self.set_status(400)
            self._toolbox_error(e)


class ToolboxNotepadListHandler(_BaseToolboxHandler):
    async def get(self, userid=None, notepadid=1):
        if userid is None:
            raise HTTPError(405)
        if self.current_user["isadmin"] or self.check_permission({"userid": int(userid)}, "r"):
            notepadlist = await self._load_user_notepads(userid)
            nid = notepadlist[-1]["notepadid"] if int(notepadid) == 0 else notepadid
            await self.render("toolbox-notepad.html", notepad_id=nid, notepad_list=notepadlist, userid=userid)

    async def post(self, userid=None):
        f = ""
        try:
            email = self.get_argument("email", "")
            pwd = self.get_argument("pwd", "")
            f = self.get_argument("f", "list")
            if not (email and pwd and f):
                raise ToolboxInputError("参数不完整，请确认")
            async with self.db.transaction() as sql_session:
                uid = await self._auth_userid(email, pwd, sql_session)
                raw_nid = self.get_argument("id_notepad", "-1")
                notepadid = int(raw_nid) if raw_nid else -1
                notepads = sorted(
                    x["notepadid"]
                    for x in await self.db.notepad.list(
                        fields=("notepadid",), limit=config.notepad_limit, userid=uid, sql_session=sql_session
                    )
                )
                if not notepads:
                    raise ToolboxInputError("无法获取该用户记事本编号")
                if "add" in f:
                    if len(notepads) >= config.notepad_limit:
                        raise ToolboxInputError(f"记事本数量超过上限, limit: {config.notepad_limit}")
                    new_data = self.get_argument("data", "") or None
                    if notepadid == -1:
                        notepadid = notepads[-1] + 1
                    elif notepadid in notepads:
                        raise ToolboxInputError(f"记事本编号已存在, id_notepad: {notepadid}")
                    await self.db.notepad.add(dict(userid=uid, notepadid=notepadid, content=new_data), sql_session=sql_session)
                    self.write(f"添加成功, id_notepad: {notepadid}")
                elif "delete" in f:
                    if notepadid <= 0:
                        raise ToolboxInputError("id_notepad参数不完整, 请确认")
                    if notepadid not in notepads:
                        raise ToolboxInputError(f"记事本编号不存在, id_notepad: {notepadid}")
                    if notepadid == 1:
                        raise ToolboxInputError("默认记事本不能删除")
                    await self.db.notepad.delete(uid, notepadid, sql_session=sql_session)
                    self.write(f"删除成功, id_notepad: {notepadid}")
                elif "list" in f:
                    self.set_header("Content-Type", "application/json; charset=UTF-8")
                    self.set_header("X-Content-Type-Options", "nosniff")
                    self.write(json.dumps(notepads))
                else:
                    raise ToolboxInputError("参数不完整, 请确认")
        except Exception as e:
            self.set_status(400)
            self._toolbox_error(e)


class DdddOcrServer:
    def __init__(self):
        mod = _resolve_ddddocr()
        if mod is not None and hasattr(mod, "DdddOcr"):
            self.oldocr = mod.DdddOcr(old=True, show_ad=False)
            self.ocr = mod.DdddOcr(show_ad=False)
            self.det = mod.DdddOcr(det=True, show_ad=False)
            self.slide = mod.DdddOcr(det=False, ocr=False, show_ad=False)
            self.extra = {}
            if (
                len(config.extra_onnx_name) == len(config.extra_charsets_name)
                and config.extra_onnx_name[0]
                and config.extra_charsets_name[0]
            ):
                config_dir = os.path.join(
                    os.path.abspath(
                        os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                    ),
                    "config",
                )
                for onnx_name, charsets_name in zip(
                    config.extra_onnx_name, config.extra_charsets_name
                ):
                    if not onnx_name or not charsets_name:
                        continue
                    try:
                        self.extra[onnx_name] = mod.DdddOcr(
                            show_ad=False,
                            import_onnx_path=os.path.join(
                                config_dir, f"{onnx_name}.onnx"
                            ),
                            charsets_path=os.path.join(
                                config_dir, f"{charsets_name}.json"
                            ),
                        )
                        logger_web_util.info(
                            "成功加载自定义Onnx模型: %s.onnx (charsets: %s.json)",
                            onnx_name,
                            charsets_name,
                        )
                    except Exception as e:  # noqa: BLE001 - 单模型失败隔离, 不影响其它
                        logger_web_util.warning(
                            "加载自定义Onnx模型失败, 已跳过该模型(不影响其它): %s.onnx, 原因: %s",
                            onnx_name,
                            e,
                        )

    def classification(self, img: bytes, old=False, extra_onnx_name=""):
        if extra_onnx_name:
            return self.extra[extra_onnx_name].classification(img)
        if old:
            return self.oldocr.classification(img)
        else:
            return self.ocr.classification(img)

    def detection(self, img: bytes):
        return self.det.detection(img)

    def slide_match(
        self, imgtarget: bytes, imgbg: bytes, comparison=False, simple_target=False
    ):
        if comparison:
            return self.slide.slide_comparison(imgtarget, imgbg)
        if imgbg:
            try:
                from libs.ml_artifacts.inference import estimate_patch_offset as _fast_patch
                fast = _fast_patch(imgbg)
                if fast is not None:
                    return {
                        "target_y": 0,
                        "target": fast["target"],
                        "x_norm": fast["x_norm"],
                        "conf": fast["conf"],
                    }
            except Exception:
                pass
        if not simple_target:
            try:
                return self.slide.slide_match(imgtarget, imgbg)
            except Exception as e:
                logger_web_handler.debug(
                    "slide_match error: %s", e, exc_info=config.traceback_print
                )
        return self.slide.slide_match(imgtarget, imgbg, simple_target=True)


# OCR 服务采用【惰性初始化】: 启动 import 阶段【不】加载 onnx 模型。
#
# 背景: 之前这里在模块 import 时就 `DdddOcrServer()`, 而其 __init__ 会同步加载
# 4 个 onnx 模型。onnxruntime 在缺少 AVX/AVX2 指令集的 CPU 上加载模型会直接触发
# SIGILL(Illegal instruction, core dumped)——这是原生崩溃, Python 的 try/except
# 根本拦不住, 会让整个进程在启动 import 阶段就死掉; 配合 docker `restart: unless-stopped`
# 表现为容器秒退 / 反复重启(本仓库 fork 启用 ddddocr 后即出现此现象)。
#
# 改造后:
#   1. 启动不再触碰 onnxruntime, 容器总能正常起来;
#   2. 首次真正用到 OCR 时才构建, 并用 try/except 兜住【Python 级】失败(模型文件缺失、
#      onnxruntime 抛异常等)→ 降级为「OCR 不可用」而非拖垮整个服务;
#   3. 对连"用一次都会 SIGILL"的老 CPU, 可设 ENABLE_DDDDOCR=false 彻底禁用, 永不加载模型。
_ddddocr_singleton: Optional[DdddOcrServer] = None
_ddddocr_init_failed = False
# [#26] onnxruntime 子进程自检结果缓存: None=未探测, True/False=已探测。
_ddddocr_probe_ok: Optional[bool] = None

# [#26] 在【子进程】里真正实例化 onnxruntime 会话并跑一次推理。
# 缺 AVX/AVX2 的 CPU 上 onnxruntime 会触发 SIGILL(Illegal instruction)——这是原生崩溃,
# Python try/except 拦不住。放进子进程后, SIGILL 只会杀死子进程(returncode 非 0),
# 主进程据此判定「本机不可用」并自动降级禁用, 而不会被一起带走。
# 1x1 PNG 仅用于驱动一次推理路径; 推理本身的 Python 级异常被吞掉(我们只关心是否原生崩溃)。
_ONNX_PROBE_CODE = (
    "import base64, ddddocr\n"
    "ocr = ddddocr.DdddOcr(show_ad=False)\n"  # 建会话 = 加载模型(SIGILL 高发点)
    "img = base64.b64decode("
    "'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M8AAAMBAQDJ/pLvAAAAAElFTkSuQmCC')\n"
    "try:\n"
    "    ocr.classification(img)\n"  # 跑一次推理(亦可能 SIGILL)
    "except Exception:\n"
    "    pass\n"
    "print('ONNX_OK')\n"
)


def _probe_onnxruntime_available() -> bool:
    """子进程探测 onnxruntime 能否真正加载/推理而不触发原生崩溃。

    返回 True 表示本机可安全使用 OCR; False 表示应降级禁用。结果带缓存, 仅探测一次。
    """
    global _ddddocr_probe_ok
    if _ddddocr_probe_ok is not None:
        return _ddddocr_probe_ok
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _ONNX_PROBE_CODE],
            capture_output=True,
            timeout=60,
        )
        _ddddocr_probe_ok = proc.returncode == 0
        if not _ddddocr_probe_ok:
            logger_web_util.warning(
                "onnxruntime 子进程自检未通过(returncode=%s), 自动降级禁用验证码 OCR。"
                "常见原因: CPU 缺少 AVX/AVX2 指令集。stderr: %s",
                proc.returncode,
                (proc.stderr or b"")[:500],
            )
    except Exception as e:  # noqa: BLE001 - 自检本身异常一律保守禁用, 不拖垮服务
        logger_web_util.warning(
            "onnxruntime 子进程自检异常, 保守降级禁用验证码 OCR: %s", e
        )
        _ddddocr_probe_ok = False
    return _ddddocr_probe_ok


async def _run_in_executor(func, *args, **kwargs):
    """[#27] 把同步阻塞调用(onnx 加载/推理)丢进线程池, 不阻塞 Tornado IOLoop。"""
    return await IOLoop.current().run_in_executor(
        None, functools.partial(func, *args, **kwargs)
    )


def get_ddddocr_server() -> Optional[DdddOcrServer]:
    """惰性获取 DdddOcrServer 单例。不可用时返回 None(调用方据此回落 HTTP 406)。

    线程安全性: Tornado 单线程事件循环内调用, 无需加锁。
    """
    global _ddddocr_singleton, _ddddocr_init_failed
    if _ddddocr_singleton is not None:
        return _ddddocr_singleton
    mod = _resolve_ddddocr()
    if (
        _ddddocr_init_failed
        or not config.enable_ddddocr
        or mod is None
        or not hasattr(mod, "DdddOcr")
    ):
        return None
    # [#26] 默认保持开启, 但先用子进程探测 onnxruntime 是否真的能加载/推理。
    # 无 AVX 的老 CPU 会自动探测失败 → 降级禁用, 可用机正常使用。
    if not _probe_onnxruntime_available():
        _ddddocr_init_failed = True
        return None
    try:
        _ddddocr_singleton = DdddOcrServer()
    except Exception as e:  # noqa: BLE001 - 任何 Python 级初始化失败都应降级, 不能拖垮服务
        _ddddocr_init_failed = True
        logger_web_util.warning(
            "DdddOCR 初始化失败, 已禁用验证码 OCR 功能(不影响框架其它功能): %s", e
        )
        return None
    return _ddddocr_singleton


def estimate_patch_offset(
    img_bytes,
    *,
    imgtarget: bytes = b"",
    width: float = 300.0,
    conf_threshold: float = 0.55,
    fallback_fn=None,
):
    """尝试轻量 ONNX 凹槽横向配准快速通道; 缺依赖/坏图像/低置信度时 100% 静默回退至 ddddocr 或外部回调。"""
    try:
        from libs.ml_artifacts.inference import estimate_patch_offset as _ml_patch
        fast = _ml_patch(img_bytes, width=width, conf_threshold=conf_threshold)
        if fast is not None:
            return fast
    except Exception:
        pass

    try:
        server = get_ddddocr_server()
        if server is not None:
            raw = img_bytes if isinstance(img_bytes, (bytes, bytearray)) else base64.b64decode(str(img_bytes))
            if imgtarget:
                return server.slide.slide_match(imgtarget, bytes(raw), simple_target=True)
            boxes = server.detection(bytes(raw))
            if boxes:
                b0 = boxes[0]
                return {
                    "target": [int(b0[0]), int(b0[1]), int(b0[2]), int(b0[3])],
                    "offset_px": round(float(b0[0]), 2),
                    "x_px": round((float(b0[0]) + float(b0[2])) * 0.5, 2),
                    "fallback": "ddddocr",
                }
    except Exception:
        pass

    if callable(fallback_fn):
        try:
            return fallback_fn(img_bytes)
        except Exception:
            return None
    return None


def estimate_rotation_angle(
    img_bytes,
    *,
    conf_threshold: float = 0.35,
    fallback_fn=None,
):
    """尝试轻量 ONNX 同心圆旋转角快速通道; 缺依赖/坏图像/低置信度时 100% 静默回退至外部回调或 None。"""
    try:
        from libs.ml_artifacts.inference import estimate_rotation_angle as _ml_rot
        fast = _ml_rot(img_bytes, conf_threshold=conf_threshold)
        if fast is not None:
            return fast
    except Exception:
        pass

    if callable(fallback_fn):
        try:
            return fallback_fn(img_bytes)
        except Exception:
            return None
    return None


async def get_img_from_url(imgurl):
    url = URL(imgurl)
    host = url.raw_host
    if url.scheme not in ("http", "https") or not host or "%" in host or url.user is not None:
        raise HTTPError(400, "图片地址必须是有效的 HTTP(S) URL")
    # Resolve once. Connect to a checked literal while preserving Host, TLS SNI and certificate checks.
    try:
        records = await asyncio.get_running_loop().getaddrinfo(host, url.port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(str(ipaddress.ip_address(row[4][0])) for row in records))
    except (OSError, ValueError) as exc:
        raise HTTPError(400, "图片域名解析失败") from exc
    if not addresses or any(resolve_blocked_reason(ip, public_only=True) for ip in addresses):
        raise HTTPError(403, "图片地址被安全策略拦截")
    global aiohttp
    if aiohttp is None:
        import aiohttp as _aio
        aiohttp = _aio
    from aiohttp import ClientConnectorError, ClientTimeout
    timeout = ClientTimeout(total=config.request_timeout, connect=config.connect_timeout)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for ip in addresses:
            origin = URL.build(scheme=url.scheme, host=ip, port=url.explicit_port)
            target = URL.build(scheme=origin.scheme, authority=origin.raw_authority,
                               path=url.raw_path, query_string=url.raw_query_string, encoded=True)
            try:
                async with session.get(
                    target, headers={"Host": url.host_port_subcomponent},
                    server_hostname=host, allow_redirects=False,
                ) as res:
                    if 300 <= res.status < 400:
                        raise HTTPError(403, "图片地址发生重定向，已拒绝")
                    return await res.read()
            except ClientConnectorError:
                if ip == addresses[-1]:
                    raise


async def get_img(
    img="",
    imgurl="",
):
    if img:
        # 判断是否为URL
        if img.startswith("http"):
            try:
                return await get_img_from_url(img)
            except Exception as e:
                logger_web_handler.debug(
                    "get_img_from_url error: %s", e, exc_info=config.traceback_print
                )
                return base64.b64decode(img)
        return base64.b64decode(img)
    elif imgurl:
        return await get_img_from_url(imgurl)
    else:
        raise HTTPError(415)


class _BaseDdddHandler(BaseHandler):
    def _parse_params(self, is_post: bool):
        if is_post and self.request.headers.get("Content-Type", "").startswith("application/json"):
            return json.loads(self.request.body)
        return None

    def _param(self, body, key, default=""):
        return body.get(key, default) if body is not None else self.get_argument(key, default)

    async def _run_endpoint(self, is_post: bool, worker_fn):
        self.evil(+1)
        server = await _run_in_executor(get_ddddocr_server)
        if not server:
            raise HTTPError(406)
        rtv = {}
        try:
            body = self._parse_params(is_post)
            rtv["Result"] = await worker_fn(server, body)
            rtv["状态"] = "OK"
        except HTTPError:
            raise
        except Exception:
            rtv["状态"] = "输入无效或处理失败"
        _write_json_rtv(self, rtv)

    @authenticated
    async def get(self):
        await self._run_endpoint(False, self._invoke)

    @authenticated
    async def post(self):
        await self._run_endpoint(True, self._invoke)


class DdddOcrHandler(_BaseDdddHandler):
    async def _invoke(self, server, body):
        img = await get_img(self._param(body, "img", ""), self._param(body, "imgurl", ""))
        return await _run_in_executor(
            server.classification,
            img,
            old=bool(strtobool(self._param(body, "old", "False"))),
            extra_onnx_name=self._param(body, "extra_onnx_name", ""),
        )


class DdddDetHandler(_BaseDdddHandler):
    async def _invoke(self, server, body):
        img = await get_img(self._param(body, "img", ""), self._param(body, "imgurl", ""))
        return await _run_in_executor(server.detection, img)


class DdddSlideHandler(_BaseDdddHandler):
    async def _invoke(self, server, body):
        imgtarget = await get_img(self._param(body, "imgtarget", ""), "")
        imgbg = await get_img(self._param(body, "imgbg", ""), "")
        return await _run_in_executor(
            server.slide_match,
            imgtarget,
            imgbg,
            comparison=bool(strtobool(self._param(body, "comparison", "False"))),
            simple_target=bool(strtobool(self._param(body, "simple_target", "False"))),
        )


handlers = [
    (r"/util/delay", UtilDelayParaHandler),
    (r"/util/delay/(\d+)", UtilDelayIntHandler),
    (r"/util/delay/(\d+\.\d+)", UtilDelayHandler),
    (r"/util/timestamp", TimeStampHandler),
    (r"/util/unicode", UniCodeHandler),
    (r"/util/urldecode", UrlDecodeHandler),
    (r"/util/gb2312", GB2312Handler),
    (r"/util/regex", UtilRegexHandler),
    (r"/util/string/replace", UtilStrReplaceHandler),
    (r"/util/rsa", UtilRSAHandler),
    (r"/util/toolbox/(\d+)", ToolboxHandler),
    (r"/util/toolbox/notepad", ToolboxNotepadHandler),
    (r"/util/toolbox/(\d+)/notepad", ToolboxNotepadHandler),
    (r"/util/toolbox/(\d+)/notepad/(\d+)", ToolboxNotepadHandler),
    (r"/util/toolbox/notepad/list", ToolboxNotepadListHandler),
    (r"/util/toolbox/(\d+)/notepad/list", ToolboxNotepadListHandler),
    (r"/util/toolbox/(\d+)/notepad/list/(\d+)", ToolboxNotepadListHandler),
    (r"/util/dddd/ocr", DdddOcrHandler),
    (r"/util/dddd/det", DdddDetHandler),
    (r"/util/dddd/slide", DdddSlideHandler),
]
