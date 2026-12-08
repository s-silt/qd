"""Offline compatibility checks for shipped templates and an explicitly configured subscription."""

import base64
import json
import os
import re
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tornado.httpclient import HTTPResponse
from tornado.httputil import HTTPHeaders

from db import DB
from libs.fetcher import Fetcher
from worker import BaseWorker


TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
SHIPPED = sorted(path.name for path in TEMPLATES.glob("*.json"))
# Responses are supplied at the HTTP transport boundary; rules, rendering and
# variable extraction run in the same worker/Fetcher path as a scheduled task.
RESPONSES = {
    "linkai-signin.json": (
        '{"token":"offline-token"}',
        '{"message":"签到成功"}',
    ),
    "nodeseek-signin.json": ('{"success":true,"gain":3,"current":8,"message":"签到成功"}',),
    "right-enshan-signin.json": (
        '<input name="formhash" value="abc123">',
        '{"status":1,"message":"签到成功"}',
    ),
}


def bundled(name):
    path = TEMPLATES / name
    assert path.is_file(), f"Required shipped asset is missing: {path}"
    return path


def read_steps(name):
    steps = json.loads(bundled(name).read_text(encoding="utf-8"))
    assert isinstance(steps, list) and steps, name
    return steps


def selected_steps(har):
    """Recover the editor's checked fields to compare request/rule semantics."""
    result = []
    for entry in har["log"]["entries"]:
        if not entry.get("checked"):
            continue
        req = entry["request"]
        request = {"method": req["method"], "url": req["url"]}
        for field in ("headers", "cookies"):
            request[field] = [
                {"name": item["name"], "value": item["value"]}
                for item in req.get(field, []) if item.get("checked")
            ]
        if req.get("postData"):
            request.update(data=req["postData"]["text"], mimeType=req["postData"].get("mimeType"))
        rule = {key: entry.get(key) or [] for key in ("success_asserts", "failed_asserts", "extract_variables")}
        rule.update({key: True for key in ("signin_receipt", "allow_already_signed") if entry.get(key) is True})
        result.append({"request": request, "rule": rule})
    return result


def assert_roundtrip(steps):
    restored = selected_steps(Fetcher.tpl2har(steps))
    assert len(restored) == len(steps) > 0
    for src, dst in zip(steps, restored):
        for key in ("method", "url"):
            assert dst["request"][key] == src["request"][key]
        for key in ("headers", "cookies"):
            assert dst["request"][key] == [
                {"name": item["name"], "value": item["value"]} for item in src["request"].get(key, [])
            ]
        if src["request"].get("data"):
            assert dst["request"]["data"] == src["request"]["data"]
            assert dst["request"]["mimeType"] == src["request"].get("mimeType")
        for key in ("success_asserts", "failed_asserts", "extract_variables"):
            assert dst["rule"][key] == (src["rule"].get(key) or [])
        for key in ("signin_receipt", "allow_already_signed"):
            assert (dst["rule"].get(key) is True) == (src["rule"].get(key) is True)


def test_shipped_template_manifest():
    readme = bundled("README.md").read_text(encoding="utf-8")
    links = re.findall(r'\]\((\.\.?/[^)#]+)(?:#[^)]*)?\)', readme)
    assert {link[2:] for link in links if link.startswith("./") and link.endswith(".json")} == set(SHIPPED)
    for link in links:
        assert (TEMPLATES / link).is_file(), link


@pytest.mark.parametrize("name", SHIPPED)
def test_template_har_roundtrip(name):
    assert_roundtrip(read_steps(name))


@pytest.mark.parametrize("name", RESPONSES)
async def test_worker_executes_official_template_offline(monkeypatch, name):
    steps = read_steps(name)
    decrypt = AsyncMock(return_value=steps)
    monkeypatch.setattr(DB, 'user', SimpleNamespace(decrypt=decrypt))
    worker = BaseWorker(DB())
    seen = []
    bodies = RESPONSES[name]

    async def respond(req):
        body = bodies[len(seen)].encode()
        seen.append(req)
        return HTTPResponse(
            req, 200, headers=HTTPHeaders({"Content-Type": "text/plain; charset=utf-8"}),
            buffer=BytesIO(body), request_time=0.001,
        )

    monkeypatch.setattr(worker.fetcher, 'client', SimpleNamespace(fetch=respond))
    env = {"variables": {"cookie": "sample=value", "username": "sample", "password": "local only"}, "session": []}
    if name == 'linkai-signin.json':
        # Ordinary template variables do not authorize its explicit password login.
        with pytest.raises(ValueError, match='未授权'):
            await worker._execute_har_signin(
                {'userid': 3}, {'id': 11, 'userid': 3, 'tpl': b'offline-fixture'}, env, sql_session=None,
            )
        assert not seen
        env['allow_relogin'] = True  # Task owner's runtime setting, outside variables.
    result = await worker._execute_har_signin(
        {"userid": 3}, {"id": 11, "userid": 3, "tpl": b"offline-fixture"}, env, sql_session=None,
    )
    decrypt.assert_awaited_once_with(3, b"offline-fixture", sql_session=None)
    assert [req.method for req in seen] == [step["request"]["method"] for step in steps]
    assert [req.url for req in seen] == [step["request"]["url"] for step in steps]
    assert result["variables"]["__log__"] == "签到成功"
    if name == "linkai-signin.json":
        assert seen[1].headers["Authorization"] == "Bearer offline-token"
    elif name == "right-enshan-signin.json":
        assert seen[1].body == b"formhash=abc123"
    else:
        assert (result["variables"]["ns_gain"], result["variables"]["ns_current"]) == ("3", "8")


# The bundled assets are always required. Developers can additionally validate
# every entry from a full checkout of the upstream subscription using this flag.
if os.environ.get("QD_OFFICIAL_TEMPLATES_DIR"):
    def test_configured_subscription_checkout():
        root = Path(os.environ["QD_OFFICIAL_TEMPLATES_DIR"])
        idx = root / "tpls_history.json"
        assert idx.is_file(), f"Configured subscription index missing: {idx}"
        history = json.loads(idx.read_text(encoding="utf-8"))
        assert "version" in history and history["har"]
        for name, meta in history["har"].items():
            assert {"name", "filename", "version", "date", "content"} <= meta.keys(), name
            if meta["content"]:
                source = base64.b64decode(meta["content"])
            else:
                path = root / meta["filename"]
                assert path.is_file(), f"Subscription template missing: {path}"
                source = path.read_bytes()
            template = json.loads(source)
            if isinstance(template, dict):
                template = selected_steps(template)
            assert_roundtrip(template)
