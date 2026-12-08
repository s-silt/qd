"""Run bundled check-ins through Fetcher, substituting only the HTTP transport."""
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from tornado.httpclient import HTTPResponse
from tornado.httputil import HTTPHeaders

from libs.fetcher import Fetcher


TEMPLATES = Path(__file__).resolve().parents[1] / 'templates'


def steps(site):
    return json.loads((TEMPLATES / f'{site}-signin.json').read_text(encoding='utf-8'))


def response(req, reply):
    status, body = reply if isinstance(reply, tuple) else (200, reply)
    if isinstance(body, dict):
        mime, body = 'application/json', json.dumps(body, ensure_ascii=False)
    else:
        mime = 'text/html'
    return HTTPResponse(req, status, headers=HTTPHeaders({'Content-Type': mime + '; charset=utf-8'}),
                        buffer=BytesIO(body.encode()), request_time=0.001)


def offline_fetcher(monkeypatch, replies, seen):
    async def respond(req):
        seen.append(req)
        return response(req, replies[len(seen) - 1])

    fetcher = Fetcher()
    monkeypatch.setattr(fetcher, 'client', SimpleNamespace(fetch=respond))
    return fetcher
