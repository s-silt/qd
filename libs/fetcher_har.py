"""Convert template steps and completed Tornado responses to HAR 1.2 entries."""

import base64
import json
import logging
import urllib.parse as urlparse
from datetime import datetime
from typing import Any

from tornado.httputil import HTTPHeaders

import config
from libs import cookie_utils, utils

logger_fetcher = logging.getLogger("QD.Http.Fetcher")


def response2har(response):
    request = response.request

    def build_headers(headers):
        result = []
        if headers and isinstance(headers, HTTPHeaders):
            for k, v in headers.get_all():
                result.append(dict(name=k, value=v))
        return result

    def build_request(request):
        url = urlparse.urlparse(request.url)
        ret = dict(
            method=request.method,
            url=request.url,
            httpVersion="HTTP/1.1",
            headers=build_headers(request.headers),
            queryString=[
                {"name": n, "value": v} for n, v in urlparse.parse_qsl(url.query)
            ],
            cookies=[
                {"name": n, "value": v}
                for n, v in urlparse.parse_qsl(request.headers.get("cookie", ""))
            ],
            headersSize=-1,
            bodySize=len(request.body) if request.body else 0,
        )
        if request.body:
            if isinstance(request.body, bytes):
                request._body = request.body.decode()  # pylint: disable=protected-access
            ret["postData"] = dict(
                mimeType=request.headers.get("content-type"),
                text=request.body,
            )
            if (
                ret["postData"]["mimeType"]
                and "application/x-www-form-urlencoded"
                in ret["postData"]["mimeType"]
            ):
                ret["postData"]["params"] = [
                    {"name": n, "value": v}
                    for n, v in urlparse.parse_qsl(request.body)
                ]
                try:
                    _ = json.dumps(ret["postData"]["params"])
                except UnicodeDecodeError as e:
                    logger_fetcher.error(
                        "params encoding error: %s",
                        e,
                        exc_info=config.traceback_print,
                    )
                    del ret["postData"]["params"]

        return ret

    def build_response(response):
        cookies = cookie_utils.CookieSession()
        cookies.extract_cookies_to_jar(response.request, response)

        encoding = utils.find_encoding(response.body, response.headers)
        if not response.headers.get("content-type"):
            response.headers["content-type"] = "text/plain"
        if "charset=" not in response.headers.get("content-type", ""):
            response.headers["content-type"] += "; charset=" + encoding

        return dict(
            status=response.code,
            statusText=response.reason,
            headers=build_headers(response.headers),
            cookies=cookies.to_json(),
            content=dict(
                size=len(response.body),
                mimeType=response.headers.get("content-type"),
                text=base64.b64encode(response.body).decode("ascii"),
                decoded=utils.decode(response.body, response.headers),
            ),
            redirectURL=response.headers.get("Location"),
            headersSize=-1,
            bodySize=-1,
        )

    entry = dict(
        startedDateTime=datetime.now().isoformat(),
        time=response.request_time,
        request=build_request(request),
        response=build_response(response),
        cache={},
        timings=response.time_info,
        connections="0",
        pageref="page_0",
    )
    if response.body and "image" in response.headers.get("content-type"):
        entry["response"]["content"]["decoded"] = base64.b64encode(
            response.body
        ).decode("ascii")
    return entry


def tpl2har(tpl) -> dict[str, Any]:
    def build_request(en):
        url = urlparse.urlparse(en["request"]["url"])
        request = dict(
            method=en["request"]["method"],
            url=en["request"]["url"],
            httpVersion="HTTP/1.1",
            headers=[
                {"name": x["name"], "value": x["value"], "checked": True}
                for x in en["request"].get("headers", [])
            ],
            queryString=[
                {"name": n, "value": v} for n, v in urlparse.parse_qsl(url.query)
            ],
            cookies=[
                {"name": x["name"], "value": x["value"], "checked": True}
                for x in en["request"].get("cookies", [])
            ],
            headersSize=-1,
            bodySize=len(en["request"].get("data"))
            if en["request"].get("data")
            else 0,
        )
        if en["request"].get("data"):
            request["postData"] = dict(
                mimeType=en["request"].get("mimeType"),
                text=en["request"].get("data"),
            )
            if (
                request["postData"]["mimeType"]
                and "application/x-www-form-urlencoded"
                in request["postData"]["mimeType"]
            ):
                params = [
                    {"name": x[0], "value": x[1]}
                    for x in urlparse.parse_qsl(en["request"]["data"], True)
                ]
                request["postData"]["params"] = params
                try:
                    _ = json.dumps(request["postData"]["params"])
                except UnicodeDecodeError as e:
                    logger_fetcher.error(
                        "params encoding error: %s",
                        e,
                        exc_info=config.traceback_print,
                    )
                    del request["postData"]["params"]
        return request

    entries = []
    for en in tpl:
        entry = dict(
            checked=True,
            startedDateTime=datetime.now().isoformat(),
            time=1,
            request=build_request(en),
            response={},
            cache={},
            timings={},
            connections="0",
            pageref="page_0",
            success_asserts=en.get("rule", {}).get("success_asserts", []),
            failed_asserts=en.get("rule", {}).get("failed_asserts", []),
            extract_variables=en.get("rule", {}).get("extract_variables", []),
        )
        if 'auth_stage' in en:
            entry['auth_stage'] = en['auth_stage']
        if en.get('rule', {}).get('allow_already_signed') is True:
            entry['allow_already_signed'] = True
        if en.get("rule", {}).get("signin_receipt") is True:
            entry["signin_receipt"] = True
        entries.append(entry)
    return dict(
        log=dict(
            creator=dict(name="binux", version="QD"),
            entries=entries,
            pages=[],
            version="1.2",
        )
    )
