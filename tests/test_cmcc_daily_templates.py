import json
from datetime import datetime, timezone, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from tornado.httpclient import HTTPResponse
from tornado.httputil import HTTPHeaders

from libs.fetcher import Fetcher
from libs.signin_receipt import site_signin_receipt

URL = 'https://m.mcloud.139.com/ycloud/signin/page/infoV3?client=out'
ASSET = Path(__file__).resolve().parents[1] / 'templates/cmcc-mcloud-checkin-status.json'


def row(**changes):
    day = datetime.now(timezone(timedelta(hours=8))).day
    return dict({'d': day, 'currentMonth': 1, 't': True, 's': True}, **changes)


def body(*rows, code=0):
    return json.dumps({'code': code, 'result': {'cal': rows}}).encode()


@pytest.mark.parametrize('payload,outcome', [
    (lambda: body(row()), 'already_signed'), (lambda: body(row(s=1)), 'already_signed'),
    (lambda: body(row(s=False)), 'failed'), (lambda: body(row(currentMonth=0)), 'failed'),
    (lambda: body(row(d=row()['d'] - 1)), 'failed'), (lambda: body(row(), row()), 'failed'),
    (lambda: body(row(s=False), row(t=False, d=0)), 'failed'),
    (lambda: body(row(), code=500), 'failed'), (lambda: body(row(), code=False), 'failed'),
    (lambda: body(row(s='true')), 'failed'), (lambda: b'{}', 'failed'), (lambda: b'<html>login</html>', 'failed'),
])
def test_structured_receipt(payload, outcome):
    response = SimpleNamespace(code=200, headers={'Content-Type': 'application/json'}, body=payload())
    assert site_signin_receipt(response, URL)['outcome'] == outcome


@pytest.mark.parametrize('legacy,payload,success,phrase', [
    (False, lambda: body(row()), True, '未执行签到或领奖'),
    (False, lambda: body(row(t=False), row(s=False)), False, ''),
    (False, lambda: b'{"code":90001,"msg":"\\u672a\\u767b\\u5f55"}'.decode('unicode_escape').encode(), False, '登录'),
    (False, lambda: body(row(), code=500), False, ''),
    (False, lambda: body(row(d=0)), False, '未取得'),
    (True, lambda: body(row(s=False), row(t=False)), False, ''),
    (True, lambda: body(row(s=False)), False, ''),
    (True, lambda: body(row(), code=90001), False, ''),
])
async def test_import_and_execute(monkeypatch, legacy, payload, success, phrase):
    import config
    monkeypatch.setattr(config, 'require_success_assert', True)
    steps = json.loads(ASSET.read_text(encoding='utf-8'))
    (step,) = steps
    (entry,) = Fetcher.tpl2har(steps)['log']['entries']
    assert entry['signin_receipt'] is True
    assert entry['request']['url'] == URL
    if legacy:
        del step['rule']['signin_receipt']
    fetcher = Fetcher()
    seen = []

    async def respond(req):
        seen.append((req.method, req.url, req.headers.get('jwtToken'), req.headers.get('Cookie')))
        return HTTPResponse(req, 200, headers=HTTPHeaders({'Content-Type': 'application/json'}),
                            buffer=BytesIO(payload()), request_time=0.001)

    monkeypatch.setattr(fetcher, 'client', SimpleNamespace(fetch=respond))
    result = await fetcher.fetch(dict(step, env={'session': [], 'variables': {'jwtToken': 'offline-session'}}))
    assert seen == [('GET', URL, 'offline-session', None)]
    assert result['success'] is success
    log = result['env']['variables'].get('__log__') or result['msg']
    assert phrase in log
    assert 'offline-session' not in log
