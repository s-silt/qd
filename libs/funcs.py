#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# pylint: disable=broad-exception-raised
import datetime
import json
import os
import random
import time
import traceback

from typing import Any
from tornado import gen

import config
from db import DB
from libs import utils
from libs.log import Log

logger_funcs = Log('QD.Http.Funcs').getlogger()


class Pusher:
    def __init__(self, db: DB, sql_session=None):
        self.db = db
        self.sql_session = sql_session

    async def judge_res(self, res: Any):
        if res.status == 200:
            return "True"
        text = await res.text()
        if text:
            _json = {}
            try:
                _json = json.loads(text)
            except Exception as e:
                logger_funcs.debug(e, exc_info=config.traceback_print)
            if _json:
                raise Exception(_json)
            raise Exception(text)
        if res.reason:
            raise Exception(f'Reason: {res.reason}')
        raise Exception(f'status code: {res.status}')

    async def _send_http(self, method: str, url: str, *, headers=None, json_body=None, data=None, proxy=None, parse_json=False):
        import aiohttp
        timeout = aiohttp.ClientTimeout(connect=config.connect_timeout, total=config.request_timeout)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            req_fn = session.get if method == 'GET' else session.post
            kwargs = {'ssl': False}
            if proxy:
                kwargs['proxy'] = proxy
            if json_body is not None:
                kwargs['json'] = json_body
            elif data is not None:
                kwargs['data'] = data
            async with req_fn(url, **kwargs) as res:
                status = await self.judge_res(res)
                if parse_json:
                    return status, await res.json()
                return status

    async def pusher(self, userid, pushsw, flg, title, content):
        sql_session = self.sql_session
        notice = await self.db.user.get(
            userid,
            fields=('skey', 'barkurl', 'noticeflg', 'wxpusher', 'qywx_token', 'tg_token', 'dingding_token', 'qywx_webhook', 'diypusher'),
            sql_session=sql_session,
        )
        if notice['noticeflg'] & flg == 0 or not pushsw.get('pushen'):
            return

        user = await self.db.user.get(userid, fields=('id', 'email', 'email_verified', 'nickname'), sql_session=sql_session)
        diypusher = json.loads(notice['diypusher']) if notice['diypusher'] != '' else ''
        flags = notice['noticeflg']

        async def _noop(*_a, **_kw):
            return None

        channels = [
            ("bark", self.send2bark(notice['barkurl'], title, content) if (flags & 0x40) else _noop()),
            ("server酱", self.send2s(notice['skey'], title, content) if (flags & 0x20) else _noop()),
            ("wxpusher", self.send2wxpusher(notice['wxpusher'], title + "  " + content) if (flags & 0x10) else _noop()),
            ("mail", self.sendmail(user['email'], title, content, sql_session=sql_session) if (flags & 0x80) else _noop()),
            ("diy", self.cus_pusher_send(diypusher, title, content) if (flags & 0x100) else _noop()),
            ("企业微信应用", self.qywx_pusher_send(notice['qywx_token'], title, content) if (flags & 0x200) else _noop()),
            ("telegram", self.send2tg(notice['tg_token'], title, content) if (flags & 0x400) else _noop()),
            ("钉钉", self.send2dingding(notice['dingding_token'], title, content) if (flags & 0x800) else _noop()),
            ("企业微信webhook", self.qywx_webhook_send(notice['qywx_webhook'], title, content) if (flags & 0x1000) else _noop()),
        ]
        results = await gen.convert_yielded([c[1] for c in channels])
        for (name, _), res in zip(channels, results):
            if isinstance(res, Exception) or res == "False":
                logger_funcs.warning("推送渠道 %s 发送失败或未配置(userid=%s): %s", name, userid, res)

    async def send2bark(self, barklink, title, content):
        try:
            link = barklink if barklink[-1] == '/' else barklink + '/'
            return await self._send_http('POST', link, json_body={"title": title, "body": content.replace('\\r\\n', '\n')})
        except Exception as e:
            logger_funcs.error('Sent to Bark error: %s', e, exc_info=config.traceback_print)
            return e

    async def send2s(self, skey: str, title: str, content: str):
        if skey == "":
            return 'False'
        try:
            link = f"https://sctapi.ftqq.com/{skey.replace('.send', '')}.send"
            return await self._send_http('POST', link, json_body={'text': title, 'desp': content.replace('\\r\\n', '\n\n')})
        except Exception as e:
            logger_funcs.error('Sent to ServerChan error: %s', e, exc_info=config.traceback_print)
            return e

    async def send2tg(self, tg_token, title, content):
        tmp = tg_token.split(';')
        if len(tmp) < 2 or not tmp[0] or not tmp[1]:
            return 'False'
        token, chat_id = tmp[0], tmp[1]
        tg_host = tmp[2] if len(tmp) >= 3 else ''
        proxy = tmp[3] if len(tmp) >= 4 else ''
        pic = tmp[4] if len(tmp) >= 5 else ''
        try:
            if not tg_host:
                link = f'https://api.telegram.org/bot{token}/sendMessage'
            else:
                if not tg_host.endswith('/'):
                    tg_host += '/'
                scheme = '' if ('http://' in tg_host or 'https://' in tg_host) else 'https://'
                link = f'{scheme}{tg_host}bot{token}/sendMessage'
            picurl = config.push_pic if pic == '' else pic
            title_sp = title.split(' ')
            if len(title_sp) >= 3:
                title1 = title_sp[1].split('-')
                if len(title1) == 2:
                    title1[0] = '#' + title1[0] + ' '
                title_sp[1] = '-'.join(title1)
            title = ' '.join(title_sp)
            body = content.replace('\\r\\n', '\n')
            d = {
                'chat_id': str(chat_id),
                'text': f'<b>{title}</b>\n{body}\n------<a href="{picurl}">QD提醒</a>------',
                'disable_web_page_preview': 'true',
                'parse_mode': 'HTML',
            }
            return await self._send_http('POST', link, json_body=d, proxy=proxy or None)
        except Exception as e:
            logger_funcs.error('Sent to Telegram error: %s', e, exc_info=config.traceback_print)
            return e

    async def send2dingding(self, dingding_token, title, content):
        tmp = dingding_token.split(';')
        token = tmp[0]
        pic = tmp[1] if len(tmp) >= 2 else ''
        if not token:
            return 'False'
        try:
            link = f"https://oapi.dingtalk.com/robot/send?access_token={token}"
            picurl = config.push_pic if pic == '' else pic
            body = content.replace('\\r\\n', '\n\n > ')
            d = {"msgtype": "markdown", "markdown": {"title": title, "text": f"![QD]({picurl})\n #### {title}\n > {body}"}}
            r, payload = await self._send_http('POST', link, json_body=d, parse_json=True)
            if payload.get('errcode', '') != 0:
                raise Exception(payload)
            return r
        except Exception as e:
            logger_funcs.error('Sent to DingDing error: %s', e, exc_info=config.traceback_print)
            return e

    async def send2wxpusher(self, wxpusher, content):
        temp = wxpusher.split(";")
        wxpusher_token, wxpusher_uid = (temp[0], temp[1]) if len(temp) >= 2 else ("", "")
        if not wxpusher_token or not wxpusher_uid:
            return Exception("参数不完整! ")
        try:
            d = {"appToken": wxpusher_token, "content": content.replace('\\r\\n', '\n'), "contentType": 3, "uids": [wxpusher_uid]}
            r, payload = await self._send_http('POST', "http://wxpusher.zjiecode.com/api/send/message", json_body=d, parse_json=True)
            if not payload.get('success', True):
                raise Exception(payload)
            return r
        except Exception as e:
            logger_funcs.error('Sent to WxPusher error: %s', e, exc_info=config.traceback_print)
            return e

    async def cus_pusher_send(self, diypusher, t, log):
        try:
            log = log.replace('"', '\\"').replace('\\\\"', '\\"')
            curltmp = diypusher['curl'].format(log=log, t=t)
            headerstmp = json.loads(diypusher['headers'].replace('{log}', log).replace("{t}", t)) if diypusher['headers'] else {}
            if diypusher['mode'] == 'POST':
                post_data_tmp = diypusher['postData'].replace('{log}', log).replace("{t}", t)
                headerstmp.pop('content-type', '')
                headerstmp.pop('Content-Type', '')
                if diypusher['postMethod'] == 'x-www-form-urlencoded':
                    headerstmp['Content-Type'] = "application/x-www-form-urlencoded; charset=UTF-8"
                    if post_data_tmp != '':
                        try:
                            post_data_tmp = json.loads(post_data_tmp)
                        except Exception as e:
                            logger_funcs.debug(e, exc_info=config.traceback_print)
                            if isinstance(post_data_tmp, str):
                                post_data_tmp = post_data_tmp.encode('utf-8')
                    return await self._send_http('POST', curltmp, headers=headerstmp, data=post_data_tmp)
                headerstmp['Content-Type'] = "application/json; charset=UTF-8"
                body = json.loads(post_data_tmp) if post_data_tmp != '' else post_data_tmp
                return await self._send_http('POST', curltmp, headers=headerstmp, json_body=body)
            if diypusher['mode'] == 'GET':
                return await self._send_http('GET', curltmp, headers=headerstmp)
            raise Exception('模式未选择')
        except Exception as e:
            logger_funcs.error('Sent to Cus_Pusher error: %s', e, exc_info=config.traceback_print)
            return e

    async def get_access_token(self, qywx: dict):
        import aiohttp
        access_url = f"{qywx['代理']}cgi-bin/gettoken?corpid={qywx['企业ID']}&corpsecret={qywx['应用密钥']}"
        timeout = aiohttp.ClientTimeout(connect=config.connect_timeout, total=config.request_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(access_url, ssl=False) as res:
                return await res.json()

    async def get_short_time_media(self, pic_url, access_token, qywx_proxy):
        import aiohttp
        timeout = aiohttp.ClientTimeout(connect=config.connect_timeout, total=config.request_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if pic_url == config.push_pic:
                img_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'web', 'static', 'img', 'push_pic.png')
                with open(img_path, 'rb') as f:
                    img = f.read()
            else:
                async with session.get(pic_url, ssl=False) as res:
                    img = await res.read()
            url = f'{qywx_proxy}cgi-bin/media/upload?access_token={access_token}&type=image'
            async with session.post(url, data={'image': img}, ssl=False) as res:
                await self.judge_res(res)
                payload = await res.json()
                if payload.get('errcode', 0) > 0:
                    raise Exception(payload.get('errmsg', ''))
                return payload['media_id']

    async def qywx_pusher_send(self, qywx_token, title: str, log: str):
        try:
            tmp = qywx_token.split(';')
            if len(tmp) < 3:
                raise Exception('企业微信Pusher获取AccessToken失败或参数不完整!')
            proxy = tmp[4] if len(tmp) >= 5 else 'https://qyapi.weixin.qq.com/'
            if not proxy.endswith('/'):
                proxy += '/'
            if not proxy.startswith('http'):
                proxy = ('https://' if proxy == 'qyapi.weixin.qq.com/' else 'http://') + proxy
            qywx = {'企业ID': tmp[0], '应用ID': tmp[1], '应用密钥': tmp[2], '图片': tmp[3] if len(tmp) >= 4 else '', '代理': proxy}
            token_res = await self.get_access_token(qywx)
            if not (token_res.get('access_token') and token_res.get('errmsg') == 'ok'):
                raise Exception("企业微信Pusher获取AccessToken失败或参数不完整! ")
            access_token = token_res["access_token"]
            pic_url = config.push_pic if qywx['图片'] == '' else qywx['图片']
            media_id = (
                await self.get_short_time_media(pic_url, access_token, proxy)
                if (utils.url_match_with_limit(pic_url) or utils.domain_match(pic_url.split('/')[0]))
                else pic_url
            )
            post_data = {
                "touser": "@all", "toparty": "@all", "totag": "@all", "msgtype": "mpnews",
                "agentid": qywx['应用ID'],
                "mpnews": {"articles": [{"title": title, "digest": log.replace("\\r\\n", "\n"), "content": log.replace("\\r\\n", "<br>"), "author": "QD框架", "content_source_url": config.domain, "thumb_media_id": media_id}]},
                "safe": 0, "enable_id_trans": 0, "enable_duplicate_check": 0, "duplicate_check_interval": 1800,
            }
            _, payload = await self._send_http('POST', f"{proxy}cgi-bin/message/send?access_token={access_token}", json_body=post_data, parse_json=True)
            if payload.get('errmsg', '') == 'ok' and payload.get('errcode', 0) == 0:
                return 'True'
            if payload.get('errmsg', ''):
                raise Exception(payload['errmsg'])
            return 'True'
        except Exception as e:
            logger_funcs.error('Sent to QYWX Pusher error: %s', e, exc_info=config.traceback_print)
            return e

    async def qywx_webhook_send(self, qywx_webhook, title: str, log: str):
        try:
            tmp = qywx_webhook.split(';')
            if not tmp or not tmp[0]:
                raise Exception('企业微信WebHook获取AccessToken失败或参数不完整!')
            post_data = {"msgtype": "text", "text": {"content": f"{title}\n{log.replace('\\r\\n', '\n')}"}}
            _, payload = await self._send_http('POST', f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={tmp[0]}", json_body=post_data, parse_json=True)
            if payload.get('errmsg', '') == 'ok' and payload.get('errcode', 0) == 0:
                return 'True'
            if payload.get('errmsg', ''):
                raise Exception(payload['errmsg'])
            return 'True'
        except Exception as e:
            logger_funcs.error('Sent to QYWX WebHook error: %s', e, exc_info=config.traceback_print)
            return e

    async def sendmail(self, email, title, content: str, sql_session=None):
        if not config.domain:
            logger_funcs.error('Send mail error: 请配置框架域名 domain, 以启用邮箱推送功能!')
            return Exception('请配置框架域名 domain, 以启用邮箱推送功能!')
        user = await self.db.user.get(email=email, fields=('id', 'email', 'email_verified', 'nickname'), sql_session=sql_session)
        if user['email'] and user['email_verified']:
            try:
                await utils.send_mail(to=email, subject=f"在网站{config.domain} {title}", text=content.replace('\\r\\n', '\n'), shark=True)
            except Exception as e:
                logger_funcs.error('Send mail error: %r', e, exc_info=config.traceback_print)
        else:
            logger_funcs.error('Send mail error: 邮箱未验证或邮箱不存在!, email: %s', email)


class Cal:
    def cal_next_ts(self, envs):
        r = {"r": "True"}
        try:
            if envs['mode'] == 'ontime':
                t = f"{envs['date']} {envs['time']}"
            elif envs['mode'] == 'cron':
                import croniter
                t = croniter.croniter(envs['cron_val'], datetime.datetime.now()).get_next(datetime.datetime).strftime("%Y-%m-%d %H:%M:%S")
            else:
                raise Exception('参数错误')

            ts = int(time.mktime(datetime.datetime.strptime(t, "%Y-%m-%d %H:%M:%S").timetuple()))
            if envs.get('randsw') and envs.get('sw'):
                ts += random.randint(int(envs['tz1']), int(envs['tz2']))
            if 'cron_sec' in envs:
                ts += 0 if envs['cron_sec'] == '' else int(envs['cron_sec'])
            r['ts'] = ts
        except Exception as e:
            r['r'] = e
            logger_funcs.error('Calculate Next Timestamp error: %s', r['r'], exc_info=config.traceback_print)
        return r
