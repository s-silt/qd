#!/usr/bin/env python
# -*- encoding: utf-8 -*-
# vim: set et sw=4 ts=4 sts=4 ff=unix fenc=utf8:
# Author: Binux<i@binux.me>
#         http://binux.me
# Created on 2014-08-09 11:39:25
# pylint: disable=broad-exception-raised

import base64
import datetime
import json
import os
import re
import sqlite3
import time
import traceback

from Crypto.Hash import MD5
from tornado import gen, iostream
from tornado.web import authenticated

import config
from db import TaskState as Task
from libs import mcrypto as crypto
from libs.funcs import Pusher
from libs.signin_workbench import validate_script
from web.handlers.base import BaseHandler, logger_web_handler

try:
    import aiofiles
    AIO_IMPORT = True
except ImportError:
    AIO_IMPORT = False


def tostr(s):
    if isinstance(s, (bytes, bytearray)):
        try:
            return s.decode()
        except Exception as e:
            logger_web_handler.debug('decode error: %s', e, exc_info=config.traceback_print)
            return s
    return s


_PUSHER_SPEC = (
    # (env_key, db_field, label, empty_msg, pusher_method)
    ("barkurl", "barkurl", "Bark", "BarkUrl 未填写完整", "send2bark"),
    ("skey", "skey", "S酱", "Sendkey 未填写完整", "send2s"),
    ("wxpusher_token", "wxpusher", "WxPusher", "WxPusher 未填写完整", "send2wxpusher"),
    ("qywx_token", "qywx_token", "企业微信 Pusher", "企业微信 未填写完整", "qywx_pusher_send"),
    ("tg_token", "tg_token", "Tg Bot", "Tg Bot 未填写完整", "send2tg"),
    ("dingding_token", "dingding_token", "DingDing Bot", "DingDing Bot 未填写完整", "send2dingding"),
    ("qywx_webhook", "qywx_webhook", "企业微信 Webhook", "", "qywx_webhook_send"),
)

_NOTICE_BITS = (
    ("autopush_fail", 0x001),
    ("autopush_succ", 0x002),
    ("handpush_fail", 0x004),
    ("handpush_succ", 0x008),
    ("wxpushersw", 0x010),
    ("schansw", 0x020),
    ("barksw", 0x040),
    ("mailpushersw", 0x080),
    ("cuspushersw", 0x100),
    ("qywxpushersw", 0x200),
    ("tgpushersw", 0x400),
    ("dingdingpushersw", 0x800),
    ("qywxwebhooksw", 0x1000),
)


class UserRegPush(BaseHandler):
    @authenticated
    async def get(self, userid):
        userid = self.check_self_or_admin(userid)
        await self.render('user_register_pusher.html', userid=userid)

    @authenticated
    async def post(self, userid):
        userid = self.check_self_or_admin(userid)
        env = json.loads(self.get_body_arguments('env')[0])
        is_reg = self.get_body_argument('func') == "reg"
        logs = []
        try:
            if is_reg:
                async with self.db.transaction() as sql_session:
                    for env_key, db_field, label, empty_msg, _ in _PUSHER_SPEC:
                        val = env.get(env_key, "")
                        if val:
                            if env_key == "barkurl" and not val.endswith('/'):
                                val = val + '/'
                            await self.db.user.mod(userid, **{db_field: val}, sql_session=sql_session)
                            saved = (await self.db.user.get(userid, fields=(db_field,), sql_session=sql_session))[db_field]
                            logs.append(f"注册 {label} {'成功' if saved == val else '失败'}")
                        elif empty_msg:
                            logs.append(empty_msg)
            else:
                pusher = Pusher(self.db)
                now_str = datetime.datetime.now().strftime('%y-%m-%d %H:%M:%S')
                for env_key, _, label, empty_msg, method_name in _PUSHER_SPEC:
                    val = env.get(env_key, "")
                    if val:
                        fn = getattr(pusher, method_name)
                        if method_name == "send2wxpusher":
                            res = await fn(str(val), f"{now_str} 发送测试")
                        else:
                            res = await fn(val, f"正在测试{label}", f"{now_str} 发送测试")
                        if res == 'True':
                            logs.append(f"{label} 已推送, 请检查是否收到")
                        elif env_key == "barkurl":
                            logs.append("Bark 推送失败, 失败原因: {r}")
                        else:
                            logs.append(f"{label} 推送失败, 失败原因: {res}")
                    elif empty_msg:
                        logs.append(empty_msg)
        except Exception as e:
            action = "register" if is_reg else "test"
            logger_web_handler.error('UserID: %s %s Pusher_info failed! Reason: %s', userid or '-1', action, str(e), exc_info=config.traceback_print)
            await self.render('tpl_run_failed.html', log=str(e))
            return

        log = "\r\n".join(logs) + ("\r\n" if logs else "")
        await self.render('utils_run_result.html', log=log, title='设置成功', flg='success')


class UserRegPushSw(BaseHandler):
    @authenticated
    async def get(self, userid):
        userid = self.check_self_or_admin(userid)
        tasks = await self.db.task.list(userid, fields=('id', 'tplid', 'note', 'disabled', 'ctime', 'pushsw'), limit=None)
        for task in tasks:
            task['tpl'] = await self.db.tpl.get(task['tplid'], fields=('id', 'userid', 'sitename', 'siteurl', 'banner', 'note'))
            task['pushsw'] = json.loads(task['pushsw'])
        user_row = await self.db.user.get(userid, fields=('noticeflg', 'push_batch', 'logtime'))
        push_batch = json.loads(user_row['push_batch'])
        push_batch['time'] = time.strftime("%H:%M:%S", time.localtime(int(push_batch['time'])))
        notice_bits = user_row['noticeflg']
        flg = {name: bool(notice_bits & mask) for name, mask in _NOTICE_BITS}
        logtime = json.loads(user_row['logtime'])
        logtime.setdefault('schanEN', False)
        logtime.setdefault('WXPEn', False)
        logtime.setdefault('ErrTolerateCnt', 0)

        await self.render('user_register_pushsw.html', userid=userid, flg=flg, tasks=tasks, logtime=logtime, push_batch=push_batch)

    @authenticated
    async def post(self, userid):
        userid = self.check_self_or_admin(userid)
        try:
            async with self.db.transaction() as sql_session:
                tasks = await self.db.task.list(userid, fields=('id', 'tplid', 'note', 'disabled', 'ctime', 'pushsw'), limit=None, sql_session=sql_session)
                task_by_id = {}
                for task in tasks:
                    task['tpl'] = await self.db.tpl.get(task['tplid'], fields=('id', 'userid', 'sitename', 'siteurl', 'banner', 'note'), sql_session=sql_session)
                    task['pushsw'] = json.loads(task['pushsw'])
                    task['pushsw']["logen"] = False
                    task['pushsw']["pushen"] = False
                    task_by_id[task["id"]] = task

                temp = await self.db.user.get(userid, fields=('noticeflg', 'push_batch', 'logtime'), sql_session=sql_session)
                env = json.loads(self.get_body_arguments('env')[0])

                logtime = json.loads(temp['logtime'])
                err_tol = int(env['ErrTolerateCnt'])
                if logtime.get('ErrTolerateCnt', 0) != err_tol:
                    logtime['ErrTolerateCnt'] = err_tol
                    await self.db.user.mod(userid, logtime=json.dumps(logtime), sql_session=sql_session)

                push_batch = json.loads(temp['push_batch'])
                push_batch["sw"] = env.get("push_batch_sw") == "on"
                if env.get("push_batch_value"):
                    today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
                    push_batch["time"] = time.mktime(time.strptime(today + env["push_batch_value"], "%Y-%m-%d%H:%M:%S"))
                push_batch["delta"] = int(env["push_batch_delta"]) if env.get("push_batch_delta") else 86400
                await self.db.user.mod(userid, push_batch=json.dumps(push_batch), sql_session=sql_session)

                flg = 0
                for name, mask in _NOTICE_BITS:
                    if name in env:
                        flg |= mask

                for key in env:
                    for match in re.findall(r"(.+?)pushen", key):
                        tid = int(match)
                        if tid in task_by_id:
                            task_by_id[tid]['pushsw']["pushen"] = True

                await self.db.user.mod(userid, noticeflg=flg, sql_session=sql_session)
                for task in tasks:
                    await self.db.task.mod(task["id"], pushsw=json.dumps(task['pushsw']), sql_session=sql_session)

        except Exception as e:
            logger_web_handler.error('UserID: %s modify Push_settings failed! Reason: %s', userid or '-1', str(e), exc_info=config.traceback_print)
            await self.render('tpl_run_failed.html', log=str(e))
            return
        await self.render('utils_run_result.html', log="设置完成", title='设置成功', flg='success')


class UserManagerHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        flg = self.get_argument("flg", '')
        title = self.get_argument("title", '')
        log = self.get_argument("log", '')
        users = []
        # 管理员判定必须基于当前登录用户 (self.current_user), 不能信任 URL 中的 userid,
        # 否则任意已登录用户访问 /user/<adminid>/manage 即可拖走全量邮箱/IP。
        current = self.current_user
        adminflg = bool(current and current.get('isadmin'))
        if adminflg:
            for user in await self.db.user.list(fields=('id', 'status', 'role', 'ctime', 'email', 'atime', 'email_verified', 'aip')):
                if user['email_verified'] == 0:
                    user['email_verified'] = False
                else:
                    user['email_verified'] = True
                users.append(user)

        await self.render("user_manage.html", users=users, userid=userid, adminflg=adminflg, flg=flg, title=title, log=log)
        return

    @authenticated
    async def post(self, userid):
        try:
            async with self.db.transaction() as sql_session:
                user = await self.db.user.get(userid, fields=('role',), sql_session=sql_session)
                if user and user['role'] == "admin":
                    envs = {}
                    for k, _ in self.request.body_arguments.items():
                        envs[k] = self.get_body_argument(k)
                    mail = envs['adminmail']
                    pwd = envs['adminpwd']
                    if await self.db.user.challenge_md5(mail, pwd, sql_session=sql_session):
                        target_users = []
                        for key, value in envs.items():
                            if value == "on":
                                target_users.append(key)

                        for sub_user in target_users:
                            if await self.db.user.get(sub_user, fields=('role',), sql_session=sql_session) != 'admin':
                                if 'banbtn' in envs:
                                    await self.db.user.mod(sub_user, status='Disable', sql_session=sql_session)
                                    for task in await self.db.task.list(sub_user, fields=('id',), limit=None, sql_session=sql_session):
                                        await self.db.task.mod(task['id'], disabled=True, sql_session=sql_session)

                                if 'activatebtn' in envs:
                                    await self.db.user.mod(sub_user, status='Enable', sql_session=sql_session)
                                    for task in await self.db.task.list(sub_user, fields=('id',), limit=None, sql_session=sql_session):
                                        await self.db.task.mod(task['id'], disabled=False, sql_session=sql_session)

                                if 'verifybtn' in envs:
                                    await self.db.user.mod(sub_user, email_verified=True, mtime=time.time(), sql_session=sql_session)

                                if 'delbtn' in envs:
                                    for task in await self.db.task.list(sub_user, fields=('id',), limit=None, sql_session=sql_session):
                                        await self.db.task.delete(task['id'], sql_session=sql_session)
                                        logs = await self.db.tasklog.list(taskid=task['id'], fields=('id',), sql_session=sql_session)
                                        for log in logs:
                                            await self.db.tasklog.delete(log['id'], sql_session=sql_session)

                                    for tpl in await self.db.tpl.list(fields=('id', 'userid'), limit=None, sql_session=sql_session):
                                        if tpl['userid'] == int(sub_user):
                                            await self.db.tpl.delete(tpl['id'], sql_session=sql_session)

                                    for notepad in await self.db.notepad.list(fields=('userid', 'notepadid'), limit=None, userid=sub_user, sql_session=sql_session):
                                        await self.db.notepad.delete(sub_user, notepad['notepadid'], sql_session=sql_session)

                                    await self.db.user.delete(sub_user, sql_session=sql_session)
                    else:
                        raise Exception("账号/密码错误")
                else:
                    raise Exception("非管理员，不可操作")
        except Exception as e:
            if str(e).find('get user need id or email') > -1:
                e = '请输入用户名/密码'
            await self.render('utils_run_result.html', log=str(e), title='设置失败', flg='danger')
            logger_web_handler.error('UserID: %s manage User failed! Reason: %s', userid or '-1', str(e), exc_info=config.traceback_print)
            return
        await self.render('utils_run_result.html', title='操作成功', flg='success')
        return


class UserDBHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        adminflg = False
        user = await self.db.user.get(userid, fields=('role',))
        if user and user['role'] == "admin":
            adminflg = True
        await self.render("DB_manage.html", userid=userid, adminflg=adminflg)
        return

    @authenticated
    async def post(self, userid):
        def backup_progress(status, remaining, total):
            logger_web_handler.info('Sqlite_Backup:(%s) Copied %s of %s pages...', status, total - remaining, total)

        def restore_progress(status, remaining, total):
            logger_web_handler.info('Sqlite_Restore:(%s) Copied %s of %s pages...', status, total - remaining, total)
        try:
            async with self.db.transaction() as sql_session:
                user = await self.db.user.get(userid, fields=('role', 'email'), sql_session=sql_session)
                envs = {}
                for k, _ in self.request.body_arguments.items():
                    envs[k] = self.get_body_argument(k)
                mail = envs['adminmail']
                pwd = envs['adminpwd']
                now = datetime.datetime.now().strftime('%Y-%m-%d_%H-%M-%S')

                if user and await self.db.user.challenge_md5(mail, pwd, sql_session=sql_session) and (user['email'] == mail):
                    if 'backupbtn' in envs:
                        if user['role'] == "admin":
                            if config.db_type != "sqlite3":
                                raise Exception("抱歉，暂不支持通过本页面备份MySQL数据！ﾍ(;´Д｀ﾍ)")
                            filename = config.sqlite3.path
                            savename = f"database_{now}.db"
                            if not AIO_IMPORT:
                                raise Exception("更新容器后请先重启容器!")

                            conn_src = sqlite3.connect(filename, check_same_thread=False)
                            conn_target = sqlite3.connect(savename, check_same_thread=False)

                            conn_src.backup(conn_target, progress=backup_progress)
                            conn_target.commit()
                            conn_src.close()
                            conn_target.close()
                            try:
                                self.set_header('Content-Type', 'application/octet-stream; charset=UTF-8')
                                self.set_header('Content-Disposition', ('attachment; filename=' + savename).encode('utf-8'))
                                content_length = os.stat(savename).st_size
                                self.set_header("Content-Length", content_length)

                                async with aiofiles.open(savename, 'rb') as f:
                                    self.set_header('Content-Type', 'application/octet-stream')
                                    self.set_header('Content-Disposition', ('attachment; filename=' + savename).encode('utf-8'))

                                    chunk_size = 1024 * 1024 * 1  # 1MB
                                    while True:
                                        chunk = await f.read(chunk_size)
                                        if not chunk:
                                            break
                                        try:
                                            self.write(chunk)  # write the chunk to response
                                            await self.flush()  # send the chunk to client
                                        except iostream.StreamClosedError as e:
                                            # this means the client has closed the connection
                                            # so break the loop
                                            raise Exception("Stream closed") from e
                                        finally:
                                            # deleting the chunk is very important because
                                            # if many clients are downloading files at the
                                            # same time, the chunks in memory will keep
                                            # increasing and will eat up the RAM
                                            del chunk
                                await self.finish()
                            finally:
                                await gen.sleep(3)
                                os.remove(savename)
                        else:
                            raise Exception("管理员才能备份数据库")

                    if 'backuptplsbtn' in envs:
                        tpls = []
                        for tpl in await self.db.tpl.list(userid=userid, fields=('id', 'siteurl', 'sitename', 'banner', 'note', 'fork', '_groups', 'har', 'tpl', 'variables', 'init_env', 'lock', 'browser'), limit=None, sql_session=sql_session):
                            if tpl.pop('lock') and tpl['_groups'] == Task.BROWSER_GROUP:
                                continue
                            tpl['tpl'] = await self.db.user.decrypt(userid, tpl['tpl'], sql_session=sql_session)
                            tpl['har'] = await self.db.user.decrypt(userid, tpl['har'], sql_session=sql_session) if tpl['har'] else None
                            tpls.append(tpl)

                        tasks = []
                        for task in await self.db.task.list(userid, fields=('id', 'tplid', 'retry_count', 'retry_interval', 'note', 'disabled', '_groups', 'init_env', 'env', 'ontimeflg', 'ontime', 'pushsw', 'newontime'), limit=None, browser_state=0, sql_session=sql_session):
                            task['init_env'] = await self.db.user.decrypt(userid, task['init_env'], sql_session=sql_session)
                            task['env'] = await self.db.user.decrypt(userid, task['env'], sql_session=sql_session) if task['env'] else None
                            tasks.append(task)

                        backupdata = {}
                        backupdata['tpls'] = tpls
                        backupdata['tasks'] = tasks
                        savename = f"{user['email']}_{now}.json"
                        if not AIO_IMPORT:
                            raise Exception("更新容器后请先重启容器!")
                        async with aiofiles.open(savename, 'w', encoding='utf-8') as fp:
                            await fp.write(json.dumps(backupdata, ensure_ascii=False, indent=4))
                            fp.close()
                        self.set_header('Content-Type', 'application/octet-stream; charset=UTF-8')
                        self.set_header('Content-Disposition', ('attachment; filename=' + savename).encode('utf-8'))
                        async with aiofiles.open(savename, 'rb') as f:
                            chunk_size = 1024 * 1024 * 1  # 1MB
                            while True:
                                data = await f.read(chunk_size)
                                if not data:
                                    break
                                self.write(data)
                                await self.flush()
                        os.remove(savename)
                        await self.finish()
                        return

                    if 'recoverytplsbtn' in envs:
                        if 'recfile' in self.request.files:
                            envs['recfile'] = self.request.files['recfile'][0]['body']
                            if envs['recfile'][:6] == b'SQLite':
                                if user['role'] != "admin":
                                    raise Exception("管理员才能操作数据库")
                                db_dir = os.path.dirname(config.sqlite3.path)
                                db_restore = os.path.join(db_dir, 'database_restore.db')
                                with open(db_restore, 'wb') as f:
                                    f.write(envs['recfile'])
                                db_backup = os.path.join(db_dir, 'database_backup.db')
                                db_now = os.path.join(db_dir, 'database.db')
                                # 先备份 database.db 到 database_backup.db
                                conn_src = sqlite3.connect(db_now, check_same_thread=False)
                                conn_target = sqlite3.connect(db_backup, check_same_thread=False)

                                conn_src.backup(conn_target, progress=backup_progress)
                                conn_target.commit()
                                conn_src.close()
                                conn_target.close()

                                # 再还原 database_restore.db 到 database.db
                                conn_src = sqlite3.connect(db_restore, check_same_thread=False)
                                conn_target = sqlite3.connect(db_now, check_same_thread=False)

                                conn_src.backup(conn_target, progress=restore_progress)
                                conn_target.commit()
                                conn_src.close()
                                conn_target.close()
                                await self.render('utils_run_result.html', log="恢复完成, 请务必重启QD程序或容器!!!\r\nPS: 原始 database.db 文件已备份为 database_backup.db 文件!!!\r\n如还原失败, 请手动恢复 database_backup.db 文件!!!", title='设置成功', flg='success')
                                # raise Exception("抱歉，暂不支持通过本页面还原SQLite3数据库文件！(╥╯^╰╥)")
                                return
                            else:
                                try:
                                    tpls = json.loads(envs['recfile'])['tpls']
                                    tasks = json.loads(envs['recfile'])['tasks']
                                except Exception as e:
                                    raise Exception("抱歉，暂不支持通过本页面还原该备份文件！(ノ￣▽￣) \\r\\n \
                                    请确认该文件来自于该页面\"备份\"按钮 (๑*◡*๑)。") from e
                            browser_templates = set()
                            for newtpl in tpls:
                                userid2 = int(userid)
                                browser = newtpl.get('browser') is True or newtpl.get('browser') == 1
                                if browser:
                                    validate_script(newtpl['tpl'])
                                har = await self.db.user.encrypt(userid2, newtpl['har'], sql_session=sql_session) if not browser else None
                                tpl = await self.db.user.encrypt(userid2, newtpl['tpl'], sql_session=sql_session)
                                variables = newtpl['variables']
                                init_env = newtpl.get('init_env', "{}")
                                newid = await self.db.tpl.add(userid2, har, tpl, variables, init_env=init_env, sql_session=sql_session, browser=browser)
                                if browser:
                                    browser_templates.add(newid)
                                await self.db.tpl.mod(newid, fork=newtpl['fork'],
                                                      siteurl=newtpl['siteurl'],
                                                      sitename=newtpl['sitename'],
                                                      note=newtpl['note'],
                                                      _groups='备份还原',
                                                      banner=newtpl['banner'],
                                                      sql_session=sql_session
                                                      )
                                for task in tasks:
                                    if task['tplid'] == newtpl['id']:
                                        task['tplid'] = newid

                            for newtask in tasks:
                                if newtask['tplid'] in browser_templates:
                                    continue
                                userid2 = int(userid)
                                newtask['init_env'] = await self.db.user.encrypt(userid2, newtask['init_env'], sql_session=sql_session)
                                newtask['env'] = await self.db.user.encrypt(userid2, newtask['env'], sql_session=sql_session)
                                newtask['retry_count'] = newtask.get('retry_count', config.task_max_retry_count)
                                newtask['retry_interval'] = newtask.get('retry_interval')
                                taskid = await self.db.task.add(newtask['tplid'], userid, newtask['env'], sql_session=sql_session)
                                await self.db.task.mod(taskid, disabled=newtask['disabled'],
                                                       init_env=newtask['init_env'],
                                                       session=None,
                                                       retry_count=newtask['retry_count'],
                                                       retry_interval=newtask['retry_interval'],
                                                       note=newtask['note'],
                                                       _groups='备份还原',
                                                       ontimeflg=newtask['ontimeflg'],
                                                       ontime=newtask['ontime'],
                                                       pushsw=newtask['pushsw'],
                                                       newontime=newtask['newontime'],
                                                       sql_session=sql_session
                                                       )
                            await self.render('utils_run_result.html', log="设置完成", title='设置成功', flg='success')
                            return
                        else:
                            raise Exception("请上传文件")
                else:
                    raise Exception("账号/密码错误")
        except Exception as e:
            if config.traceback_print:
                traceback.print_exc()
            if str(e).find('get user need id or email') > -1:
                e = '请输入用户名/密码'
            self.set_status(400)
            self.set_header('Error-Message', base64.b64encode(str(e).encode('utf-8')))
            await self.render('utils_run_result.html', log=str(e), title='设置失败', flg='danger')
            logger_web_handler.error('UserID: %s backup or restore Database failed! Reason: %s', userid or '-1', str(e))
            return
        return


class UserPushShowPvar(BaseHandler):
    @authenticated
    async def post(self, userid):
        try:
            user = await self.db.user.get(userid, fields=('role', 'email'))
            envs = {}
            for k, _ in self.request.body_arguments.items():
                envs[k] = self.get_body_argument(k)
            mail = envs['adminmail']
            pwd = envs['adminpwd']
            if await self.db.user.challenge_md5(mail, pwd) and (user['email'] == mail):
                key = await self.db.user.get(userid, fields=("barkurl", 'skey', 'wxpusher', 'qywx_token', 'tg_token', 'dingding_token', 'qywx_webhook'))
                log = f"""BarkUrl 前值：{key['barkurl']}\r\nSendkey 前值：{key['skey']}\r\nWxPusher 前值：{key['wxpusher']}\r\n企业微信 Pusher 前值：{key['qywx_token']}\r\nTg Bot 前值：{key['tg_token']}\r\nDingDing Bot 前值：{key['dingding_token']}\r\n企业微信 WebHook 前值: {key['qywx_webhook']}"""

                await self.render('utils_run_result.html', log=log, title='设置成功', flg='success')
                return
            raise Exception("账号/密码错误")
        except Exception as e:
            if config.traceback_print:
                traceback.print_exc()
            if str(e).find('get user need id or email') > -1:
                e = '请输入用户名/密码'
            await self.render('tpl_run_failed.html', log=str(e))
            logger_web_handler.error('UserID: %s show Push_settings failed! Reason: %s', userid or '-1', str(e))
            return


class CustomPusherHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        userid = self.check_self_or_admin(userid)
        diypusher = (await self.db.user.get(userid, fields=('diypusher',)))['diypusher']
        diypusher = json.loads(diypusher) if (diypusher != '') else {'mode': 'GET'}
        await self.render('user_register_cus_pusher.html', userid=userid, diypusher=diypusher)
        return

    @authenticated
    async def post(self, userid):
        userid = self.check_self_or_admin(userid)
        try:
            envs = {}
            for k, _ in self.request.body_arguments.items():
                envs[k] = self.get_body_argument(k)
            req = Pusher(self.db)
            log = ''
            now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            tmp = await req.cus_pusher_send(envs , '推送测试', now)
            if 'True' == tmp:
                if envs['btn'] == 'regbtn':
                    await self.db.user.mod(userid, diypusher=json.dumps(envs))
            else:
                raise Exception(tmp)

            log = '运行成功，请检查是否收到推送'
        except Exception as e:
            if config.traceback_print:
                traceback.print_exc()
            if str(e).find('get user need id or email') > -1:
                e = '请输入用户名/密码'
            await self.render('utils_run_result.html', log=str(e), title='设置失败', flg='danger')
            logger_web_handler.error('UserID: %s register or tes Cus_Pusher failed! Reason: %s', userid or '-1', str(e))
            return

        await self.render('utils_run_result.html', log=log, title='设置成功', flg='success')
        return


class UserSetNewPWDHandler(BaseHandler):
    @authenticated
    async def get(self, userid):
        userid = self.check_self_or_admin(userid)
        email = (await self.db.user.get(userid, fields=('email',)))['email']
        await self.render('user_setnewpwd.html', userid=userid, usermail=email)
        return

    @authenticated
    async def post(self, userid):
        try:
            log = '设置成功'
            envs = {}
            for k, _ in self.request.body_arguments.items():
                envs[k] = self.get_body_argument(k)

            async with self.db.transaction() as sql_session:
                adminuser = await self.db.user.get(email=envs['adminmail'], fields=('role', 'email'), sql_session=sql_session)
                new_pwd = envs['newpwd']
                if await self.db.user.challenge_md5(envs['adminmail'], envs['adminpwd'], sql_session=sql_session) and (adminuser['role'] == 'admin'):
                    if len(new_pwd) >= 6:
                        await self.db.user.mod(userid, password=new_pwd, sql_session=sql_session)
                        user = await self.db.user.get(userid, fields=('email', 'password', 'password_md5'), sql_session=sql_session)
                        hash = MD5.new()
                        hash.update(new_pwd.encode('utf-8'))
                        tmp = crypto.password_hash(hash.hexdigest(), await self.db.user.decrypt(userid, user['password'], sql_session=sql_session))
                        if user['password_md5'] != tmp:
                            await self.db.user.mod(userid, password_md5=tmp, sql_session=sql_session)
                        if not await self.db.user.challenge(envs['usermail'], new_pwd, sql_session=sql_session):
                            raise Exception('修改失败')
                    else:
                        raise Exception('密码长度要大于6位')
                else:
                    raise Exception('管理员用户名/密码错误')
        except Exception as e:
            logger_web_handler.error('UserID: %s set New_Password failed! Reason: %s', userid or '-1', str(e), exc_info=config.traceback_print)
            await self.render('utils_run_result.html', log=str(e), title='设置失败', flg='danger')
            return

        await self.render('utils_run_result.html', log=log, title='设置成功', flg='success')
        return


handlers = [
    (r'/user/(\d+)/pushsw', UserRegPushSw),
    (r'/user/(\d+)/regpush', UserRegPush),
    (r'/user/(\d+)/UserPushShowPvar', UserPushShowPvar),
    (r'/user/(\d+)/manage', UserManagerHandler),
    (r'/user/(\d+)/database', UserDBHandler),
    (r'/util/custom/(\d+)/pusher', CustomPusherHandler),
    (r'/user/(\d+)/setnewpwd', UserSetNewPWDHandler),
]
