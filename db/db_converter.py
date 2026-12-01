#! /usr/bin/env python
# -*- coding: utf-8 -*-
# vim:fenc=utf-8
#
# Copyright © 2016 Binux <roy@binux.me>

import json
import re
import warnings
from typing import Optional

import aiosqlite
from jinja2.nodes import Filter, Name
from sqlalchemy import update

import config
from db import DB, Site, Task, Tpl, User
from libs import mcrypto as crypto
from libs.fetcher import Fetcher
from libs.log import Log

logger_db_converter = Log("QD.DB.Converter").getlogger()

_DEFAULT_REPOS_JSON = '{"repos":[{"reponame":"default","repourl":"https://github.com/qd-today/templates","repobranch":"master","repoacc":false}], "lastupdate":0}'


class DBconverter:
    def __init__(self, path=None):
        self.path = config.sqlite3.path if path is None else path
        self.db = None

    async def convert_new_type(self, db: Optional[DB] = None):
        self.db = db if db else DB()
        exec_shell = self.db._execute  # pylint: disable=protected-access
        update_shell = self.db._update  # pylint: disable=protected-access
        autokey = "AUTOINCREMENT" if config.db_type == "sqlite3" else "AUTO_INCREMENT"

        async def _ensure_user_indexes(sql_session=None):
            tbl = self.db.user.__tablename__
            for col in ("email", "nickname"):
                if config.db_type == "sqlite3":
                    await exec_shell(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS `ix_{tbl}_{col}` ON {tbl} ({col})",
                        sql_session=sql_session,
                    )
                else:
                    try:
                        await exec_shell(
                            f"ALTER TABLE `{tbl}` ADD UNIQUE INDEX `ix_{tbl}_{col}` ({col})",
                            sql_session=sql_session,
                        )
                    except Exception as e:
                        logger_db_converter.debug(e)

        async def _rebuild_table(name: str, create_sql: str, cols_sql: str, old_cols_sql: Optional[str] = None):
            async with self.db.transaction() as sql_session:
                await exec_shell(f"ALTER TABLE `{name}` RENAME TO `{name}old`", sql_session=sql_session)
                await exec_shell(create_sql, sql_session=sql_session)
                await exec_shell(
                    f"INSERT INTO `{name}` SELECT {old_cols_sql or cols_sql} FROM `{name}old` ",
                    sql_session=sql_session,
                )
                await exec_shell(f"DROP TABLE `{name}old` ", sql_session=sql_session)
                if name == "user":
                    await _ensure_user_indexes(sql_session=sql_session)

        async def _convert_task(group_with_underline: bool):
            cols = "`id`,`tplid`,`userid`,`disabled`,`init_env`,`env`,`session`,`retry_count`,`retry_interval`,`last_success`,`last_failed`,`success_count`,`failed_count`,`last_failed_count`,`next`,`note`,`ctime`,`mtime`,`ontimeflg`,`ontime`,{grp},`pushsw`,`newontime`"
            await _rebuild_table(
                "task",
                f"""CREATE TABLE IF NOT EXISTS `task` (
                `id` INTEGER PRIMARY KEY {autokey},`tplid` INT UNSIGNED NOT NULL,`userid` INT UNSIGNED NOT NULL,
                `disabled` TINYINT NOT NULL DEFAULT 0,`init_env` BLOB NULL,`env` BLOB NULL,`session` BLOB NULL,
                `retry_count` INT NOT NULL DEFAULT 8,`retry_interval` INT UNSIGNED NULL,`last_success` INT UNSIGNED NULL,
                `last_failed` INT UNSIGNED NULL,`success_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,`last_failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `next` INT UNSIGNED NULL DEFAULT NULL,`note` VARCHAR(256) NULL,`ctime` INT UNSIGNED NOT NULL,
                `mtime` INT UNSIGNED NOT NULL,`ontimeflg` INT UNSIGNED NOT NULL DEFAULT 0,
                `ontime` VARCHAR(256) NOT NULL DEFAULT '00:10:00',`_groups` VARCHAR(256) NOT NULL DEFAULT 'None',
                `pushsw` VARCHAR(128) NOT NULL DEFAULT '{{"logen":false,"pushen":true}}',
                `newontime` VARCHAR(256) NOT NULL DEFAULT '{{"sw":false,"time":"00:10:10","randsw":false,"tz1":0,"tz2":0}}');""",
                cols.format(grp="`_groups`"),
                cols.format(grp="`_groups`" if group_with_underline else "`groups`"),
            )

        async def _convert_tpl(group_with_underline: bool):
            cols = "`id`,`userid`,`siteurl`,`sitename`,`banner`,`disabled`,`public`,`lock`,`fork`,`har`,`tpl`,`variables`,`interval`,`note`,`success_count`,`failed_count`,`last_success`,`ctime`,`mtime`,`atime`,`tplurl`,`updateable`,{grp}"
            await _rebuild_table(
                "tpl",
                f"""CREATE TABLE IF NOT EXISTS `tpl` (
                `id` INTEGER NOT NULL PRIMARY KEY {autokey},`userid` INT UNSIGNED NULL,`siteurl` VARCHAR(256) NULL,
                `sitename` VARCHAR(128) NULL,`banner` VARCHAR(1024) NULL,`disabled` TINYINT NOT NULL DEFAULT 0,
                `public` TINYINT NOT NULL DEFAULT 0,`lock` TINYINT NOT NULL DEFAULT 0,`fork` INT UNSIGNED NULL,
                `har` MEDIUMBLOB NULL,`tpl` MEDIUMBLOB NULL,`variables` TEXT NULL,`interval` INT UNSIGNED NULL,
                `note` VARCHAR(1024) NULL,`success_count` INT UNSIGNED NOT NULL DEFAULT 0,
                `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,`last_success` INT UNSIGNED NULL,
                `ctime` INT UNSIGNED NOT NULL,`mtime` INT UNSIGNED NOT NULL,`atime` INT UNSIGNED NOT NULL,
                `tplurl` VARCHAR(1024) NULL DEFAULT '',`updateable` INT UNSIGNED NOT NULL DEFAULT 0,
                `_groups` VARCHAR(256) NOT NULL DEFAULT 'None');""",
                cols.format(grp="`_groups`"),
                cols.format(grp="`_groups`" if group_with_underline else "`groups`"),
            )

        async def _convert_user():
            cols = "`id`,`email`,`email_verified`,`password`,`password_md5`,`userkey`,`nickname`,`role`,`ctime`,`mtime`,`atime`,`cip`,`mip`,`aip`,`skey`,`barkurl`,`wxpusher`,`noticeflg`,`logtime`,`status`,`diypusher`,`qywx_token`,`qywx_webhook`,`tg_token`,`dingding_token`,`push_batch`"
            await _rebuild_table(
                "user",
                f"""CREATE TABLE IF NOT EXISTS `user` (
                `id` INTEGER NOT NULL PRIMARY KEY {autokey},`email` VARCHAR(256) NOT NULL,
                `email_verified` TINYINT NOT NULL DEFAULT 0,`password` VARBINARY(128) NOT NULL,
                `password_md5` VARBINARY(128) NOT NULL DEFAULT '',`userkey` VARBINARY(128) NOT NULL,
                `nickname` VARCHAR(64) NULL,`role` VARCHAR(128) NULL,`ctime` INT UNSIGNED NOT NULL,
                `mtime` INT UNSIGNED NOT NULL,`atime` INT UNSIGNED NOT NULL,`cip` VARBINARY(16) NOT NULL,
                `mip` VARBINARY(16) NOT NULL,`aip` VARBINARY(16) NOT NULL,`skey` VARCHAR(128) NOT NULL DEFAULT '',
                `barkurl` VARCHAR(128) NOT NULL DEFAULT '',`wxpusher` VARCHAR(128) NOT NULL DEFAULT '',
                `noticeflg` INT UNSIGNED NOT NULL DEFAULT 1,
                `logtime` VARCHAR(1024) NOT NULL DEFAULT '{{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}}',
                `status` VARCHAR(1024) NOT NULL DEFAULT 'Enable',`diypusher` VARCHAR(1024) NOT NULL DEFAULT '',
                `qywx_token` VARCHAR(1024) NOT NULL DEFAULT '',`qywx_webhook` VARCHAR(1024) NOT NULL DEFAULT '',
                `tg_token` VARCHAR(1024) NOT NULL DEFAULT '',`dingding_token` VARCHAR(1024) NOT NULL DEFAULT '',
                `push_batch` VARCHAR(1024) NOT NULL DEFAULT '{{"sw":false,"time":0,"delta":86400}}');""",
                cols,
            )

        async def _ensure_column(tbl_obj, col: str, ddl: str, strict: bool = False):
            try:
                await tbl_obj.list(limit=1, fields=(col,))
            except Exception as exc:
                if strict and col not in str(exc):
                    raise
                logger_db_converter.debug(exc)
                await exec_shell(ddl)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            for stmt in (
                f"""CREATE TABLE IF NOT EXISTS `user` (
                    `id` INTEGER NOT NULL PRIMARY KEY {autokey},`email` VARCHAR(256) NOT NULL,
                    `email_verified` TINYINT NOT NULL DEFAULT 0,`password` VARBINARY(128) NOT NULL,
                    `password_md5` VARBINARY(128) NOT NULL DEFAULT '',`userkey` VARBINARY(128) NOT NULL,
                    `nickname` VARCHAR(64) NULL,`role` VARCHAR(128) NULL,`ctime` INT UNSIGNED NOT NULL,
                    `mtime` INT UNSIGNED NOT NULL,`atime` INT UNSIGNED NOT NULL,`cip` VARBINARY(16) NOT NULL,
                    `mip` VARBINARY(16) NOT NULL,`aip` VARBINARY(16) NOT NULL,`skey` VARCHAR(128) NOT NULL DEFAULT '',
                    `barkurl` VARCHAR(128) NOT NULL DEFAULT '',`wxpusher` VARCHAR(128) NOT NULL DEFAULT '',
                    `noticeflg` INT UNSIGNED NOT NULL DEFAULT 1,
                    `logtime` VARCHAR(1024) NOT NULL DEFAULT '{{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}}',
                    `status` VARCHAR(1024) NOT NULL DEFAULT 'Enable',`diypusher` VARCHAR(1024) NOT NULL DEFAULT '',
                    `qywx_token` VARCHAR(1024) NOT NULL DEFAULT '',`qywx_webhook` VARCHAR(1024) NOT NULL DEFAULT '',
                    `tg_token` VARCHAR(1024) NOT NULL DEFAULT '',`dingding_token` VARCHAR(1024) NOT NULL DEFAULT '',
                    `push_batch` VARCHAR(1024) NOT NULL DEFAULT '{{"sw":false,"time":0,"delta":86400}}');""",
                f"""CREATE TABLE IF NOT EXISTS `tpl` (
                    `id` INTEGER NOT NULL PRIMARY KEY {autokey},`userid` INT UNSIGNED NULL,`siteurl` VARCHAR(256) NULL,
                    `sitename` VARCHAR(128) NULL,`banner` VARCHAR(1024) NULL,`disabled` TINYINT NOT NULL DEFAULT 0,
                    `public` TINYINT NOT NULL DEFAULT 0,`lock` TINYINT NOT NULL DEFAULT 0,`browser` TINYINT NOT NULL DEFAULT 0,
                    `fork` INT UNSIGNED NULL,`har` MEDIUMBLOB NULL,`tpl` MEDIUMBLOB NULL,`variables` TEXT NULL,
                    `interval` INT UNSIGNED NULL,`note` VARCHAR(1024) NULL,`success_count` INT UNSIGNED NOT NULL DEFAULT 0,
                    `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,`last_success` INT UNSIGNED NULL,
                    `ctime` INT UNSIGNED NOT NULL,`mtime` INT UNSIGNED NOT NULL,`atime` INT UNSIGNED NOT NULL,
                    `tplurl` VARCHAR(1024) NULL DEFAULT '',`updateable` INT UNSIGNED NOT NULL DEFAULT 0,
                    `_groups` VARCHAR(256) NOT NULL DEFAULT 'None',`init_env` TEXT NULL);""",
                f"""CREATE TABLE IF NOT EXISTS `task` (
                    `id` INTEGER PRIMARY KEY {autokey},`tplid` INT UNSIGNED NOT NULL,`userid` INT UNSIGNED NOT NULL,
                    `disabled` TINYINT NOT NULL DEFAULT 0,`init_env` BLOB NULL,`env` BLOB NULL,`session` BLOB NULL,
                    `retry_count` INT NOT NULL DEFAULT 8,`retry_interval` INT UNSIGNED NULL,`last_success` INT UNSIGNED NULL,
                    `last_failed` INT UNSIGNED NULL,`success_count` INT UNSIGNED NOT NULL DEFAULT 0,
                    `failed_count` INT UNSIGNED NOT NULL DEFAULT 0,`last_failed_count` INT UNSIGNED NOT NULL DEFAULT 0,
                    `next` INT UNSIGNED NULL DEFAULT NULL,`note` VARCHAR(256) NULL,`ctime` INT UNSIGNED NOT NULL,
                    `mtime` INT UNSIGNED NOT NULL,`ontimeflg` INT UNSIGNED NOT NULL DEFAULT 0,
                    `ontime` VARCHAR(256) NOT NULL DEFAULT '00:10:00',`_groups` VARCHAR(256) NOT NULL DEFAULT 'None',
                    `pushsw` VARCHAR(128) NOT NULL DEFAULT '{{"logen":false,"pushen":true}}',
                    `newontime` VARCHAR(256) NOT NULL DEFAULT '{{"sw":false,"time":"00:10:10","randsw":false,"tz1":0,"tz2":0}}',
                    `browser_state` INTEGER NOT NULL DEFAULT 0,`browser_session` MEDIUMBLOB NULL);""",
                f"CREATE TABLE IF NOT EXISTS `tasklog` (`id` INTEGER NOT NULL PRIMARY KEY {autokey},`taskid` INT UNSIGNED NOT NULL,`success` TINYINT NOT NULL,`ctime` INT UNSIGNED NOT NULL,`msg` TEXT NULL);",
                f"CREATE TABLE IF NOT EXISTS `push_request` (`id` INTEGER NOT NULL PRIMARY KEY {autokey},`from_tplid` INT UNSIGNED NOT NULL,`from_userid` INT UNSIGNED NOT NULL,`to_tplid` INT UNSIGNED NULL,`to_userid` INT UNSIGNED NULL,`status` TINYINT NOT NULL DEFAULT 0,`msg` VARCHAR(1024) NULL,`ctime` INT UNSIGNED NOT NULL,`mtime` INT UNSIGNED NOT NULL,`atime` INT UNSIGNED NOT NULL);",
                f"CREATE TABLE IF NOT EXISTS `site` (`id` INTEGER NOT NULL PRIMARY KEY {autokey},`regEn` INT UNSIGNED NOT NULL DEFAULT 1,`MustVerifyEmailEn` INT UNSIGNED NOT NULL DEFAULT 0,`logDay` INT UNSIGNED NOT NULL DEFAULT 365,`repos` TEXT NOT NULL);",
                f"CREATE TABLE IF NOT EXISTS `pubtpl` (`id` INTEGER NOT NULL PRIMARY KEY {autokey},`name` TEXT,`author` TEXT,`comments` TEXT,`content` TEXT,`filename` TEXT,`date` TEXT,`version` TEXT,`url` TEXT,`update` TEXT,`reponame` TEXT,`repourl` TEXT,`repoacc` TEXT,`repobranch` TEXT,`commenturl` TEXT);",
                f"CREATE TABLE IF NOT EXISTS `notepad` (`id` INTEGER NOT NULL PRIMARY KEY {autokey},`userid` INTEGER NOT NULL,`notepadid` INTEGER NOT NULL,`content` TEXT NULL);",
            ):
                await exec_shell(stmt)

        await _ensure_user_indexes()

        for tbl_obj, col, ddl in (
            (self.db.task, "retry_count", "ALTER TABLE `task` ADD `retry_count` INT NOT NULL DEFAULT 8 "),
            (self.db.task, "retry_interval", "ALTER TABLE `task` ADD `retry_interval` INT UNSIGNED NULL "),
            (self.db.task, "ontimeflg", "ALTER TABLE `task` ADD `ontimeflg` INT UNSIGNED NOT NULL DEFAULT 0 "),
            (self.db.task, "ontime", "ALTER TABLE `task` ADD `ontime` VARCHAR(256) NOT NULL DEFAULT '00:10:00' "),
            (self.db.user, "skey", "ALTER TABLE `user` ADD `skey` VARBINARY(128) NOT NULL DEFAULT '' "),
            (self.db.user, "barkurl", "ALTER TABLE `user` ADD `barkurl` VARBINARY(128) NOT NULL DEFAULT '' "),
            (self.db.user, "wxpusher", "ALTER TABLE `user` ADD `wxpusher` VARBINARY(128) NOT NULL DEFAULT '' "),
            (self.db.user, "noticeflg", "ALTER TABLE `user` ADD `noticeflg` INT UNSIGNED NOT NULL DEFAULT 1 "),
            (self.db.user, "push_batch", 'ALTER TABLE `user` ADD `push_batch` VARBINARY(1024) NOT NULL DEFAULT \'{"sw":false,"time":0,"delta":86400}\' '),
            (self.db.tpl, "tplurl", "ALTER TABLE `tpl` ADD `tplurl` VARCHAR(1024) NULL DEFAULT '' "),
            (self.db.tpl, "updateable", "ALTER TABLE `tpl` ADD `updateable` INT UNSIGNED NOT NULL DEFAULT 0 "),
            (self.db.task, "pushsw", 'ALTER TABLE `task` ADD `pushsw` VARBINARY(128) NOT NULL DEFAULT \'{"logen":false,"pushen":true}\' '),
            (self.db.task, "newontime", 'ALTER TABLE `task` ADD `newontime` VARBINARY(256) NOT NULL DEFAULT \'{"sw":false,"time":"00:10:10","randsw":false,"tz1":0,"tz2":0 }\' '),
            (self.db.user, "logtime", 'ALTER TABLE `user` ADD `logtime` VARBINARY(128) NOT NULL DEFAULT \'{"en":false,"time":"20:00:00","ts":0,"schanEn":false,"WXPEn":false}\' '),
            (self.db.user, "status", "ALTER TABLE `user` ADD `status` VARBINARY(1024) NOT NULL DEFAULT 'Enable' "),
        ):
            await _ensure_column(tbl_obj, col, ddl)

        for user in await self.db.user.list(fields=("id", "push_batch")):
            push_batch_i = json.loads(user["push_batch"])
            if not push_batch_i.get("delta"):
                push_batch_i["delta"] = 86400
                await self.db.user.mod(user["id"], push_batch=json.dumps(push_batch_i))

        try:
            temp = await self.db.site.get("1", fields=("regEn",))
            if not temp:
                raise ValueError("missing site row 1")
        except Exception as e:
            logger_db_converter.debug(e)
            await self.db.site._insert(Site(regEn=1, repos=_DEFAULT_REPOS_JSON))  # pylint: disable=protected-access

        try:
            await self.db.site.get("1", fields=("MustVerifyEmailEn",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell("ALTER TABLE `site` ADD `MustVerifyEmailEn` INT UNSIGNED NOT NULL DEFAULT 0 ")

        for tbl_obj, fn in ((self.db.task, _convert_task), (self.db.tpl, _convert_tpl)):
            try:
                if await tbl_obj.list(limit=1, fields=("`groups`",)):
                    await fn(group_with_underline=False)
            except Exception as e:
                logger_db_converter.debug(e)

        await _ensure_column(self.db.task, "_groups", "ALTER TABLE `task` ADD `_groups` VARCHAR(256) NOT NULL DEFAULT 'None' ")
        await _ensure_column(self.db.tpl, "_groups", "ALTER TABLE `tpl` ADD `_groups` VARCHAR(256) NOT NULL DEFAULT 'None' ")

        try:
            tmp = (await self.db.site.get("1", fields=("logDay",)))["logDay"]
        except Exception as e:
            logger_db_converter.debug(e)
            if "no such column" in str(e) or "has no attribute" in str(e):
                await exec_shell("ALTER TABLE `site` ADD `logDay` INT UNSIGNED NOT NULL DEFAULT 365 ")
            else:
                site_ak = "" if config.db_type == "sqlite3" else "AUTO_INCREMENT"
                await exec_shell(f"""CREATE TABLE IF NOT EXISTS `newsite` (
                    `id` INTEGER NOT NULL PRIMARY KEY {site_ak},`regEn` INT UNSIGNED NOT NULL DEFAULT 1,
                    `MustVerifyEmailEn` INT UNSIGNED NOT NULL DEFAULT 0,`logDay` INT UNSIGNED NOT NULL DEFAULT 365);""")
                await exec_shell("INSERT INTO `newsite` SELECT id,regEn,MustVerifyEmailEn,LogDay FROM `site`")
                await exec_shell("DROP TABLE `site`")
                await exec_shell("CREATE TABLE `site` as select * from `newsite`")
                await exec_shell("DROP TABLE `newsite`")

        for col in ("diypusher", "qywx_token", "qywx_webhook", "tg_token", "dingding_token"):
            await _ensure_column(self.db.user, col, f"ALTER TABLE `user` ADD `{col}` VARCHAR(1024) NOT NULL DEFAULT '' ")

        if config.db_type == "sqlite3":
            async with aiosqlite.connect(self.path) as conn:
                conn.text_factory = bytes
                for table, model, columns in (
                    ("user", User, ("password", "userkey", "password_md5")),
                    ("task", Task, ("init_env", "env", "session")),
                    ("tpl", Tpl, ("har", "tpl")),
                ):
                    async with conn.execute(f"SELECT id, {', '.join(columns)} FROM {table}") as cursor:
                        rows = await cursor.fetchall()
                    for row in rows:
                        await update_shell(update(model).where(model.id == row[0]).values(**dict(zip(columns, row[1:]))))

        try:
            await self.db.user.list(limit=1, fields=("password_md5",))
        except Exception as e:
            logger_db_converter.debug(e)
            try:
                await exec_shell("ALTER TABLE `user` ADD `password_md5` VARBINARY(128) NOT NULL DEFAULT '' ")
            except Exception as e2:
                logger_db_converter.debug(e2)

        try:
            for user in await self.db.user.list(fields=("id", "password_md5")):
                if isinstance(user["password_md5"], str) and re.match(r"^[a-z0-9]{32}$", user["password_md5"]):
                    pw = (await self.db.user.get(user["id"], fields=("password",)))["password"]
                    await self.db.user.mod(
                        user["id"],
                        password_md5=crypto.password_hash(user["password_md5"], await self.db.user.decrypt(user["id"], pw)),
                    )
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.user.list(limit=1, fields=("notepad",))
            for user in await self.db.user.list(fields=("id", "notepad")):
                await self.db.notepad.add(dict(userid=user["id"], notepadid=1, content=user["notepad"]))
            await _convert_user()
        except Exception as e:
            if "has no attribute 'notepad'" not in str(e) and "no such column" not in str(e):
                logger_db_converter.debug(e)
                raise

        try:
            await self.db.user.list(limit=1, fields=("cip", "mip", "aip"))
            cip_is_num = False
            for row in await self.db.user.list(fields=("id", "cip")):
                cip = row["cip"]
                if len(cip) > 16:
                    cip = b""
                    await self.db.user.mod(id=row["id"], cip=cip)
                if str.isdigit(str(cip)):
                    cip_is_num = True
            if cip_is_num:
                await _convert_user()
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.site.get("1", fields=("repos",))
        except Exception as e:
            logger_db_converter.debug(e)
            if config.db_type == "sqlite3":
                await exec_shell(f"ALTER TABLE `site` ADD `repos` TEXT NOT NULL DEFAULT '{_DEFAULT_REPOS_JSON}' ")
            else:
                await exec_shell("ALTER TABLE `site` ADD `repos` TEXT ")
                await exec_shell(f"UPDATE `site` SET `repos` = '{_DEFAULT_REPOS_JSON}' WHERE `site`.`id` = 1 ")

        try:
            if not (await self.db.site.get("1", fields=("repos",)))["repos"]:
                await exec_shell(f"UPDATE `site` SET `repos` = '{_DEFAULT_REPOS_JSON}' WHERE `site`.`id` = 1 ")
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            repo = await self.db.site.get("1", fields=("repos",))
            if isinstance(repo, dict) and isinstance(repo.get("repos"), str) and "qiandao-today/templates" in repo["repos"]:
                async with self.db.transaction() as sql_session:
                    for item in json.loads(repo["repos"])["repos"]:
                        if "qiandao-today/templates" in item["repourl"]:
                            pubtpls = await self.db.pubtpl.list(reponame=item["reponame"], fields=("id",), sql_session=sql_session)
                            for pubtpl in pubtpls:
                                await self.db.pubtpl.delete(pubtpl["id"], sql_session=sql_session)
                    await self.db.site.mod(1, repos=repo["repos"].replace("qiandao-today/templates", "qd-today/templates"), sql_session=sql_session)
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.pubtpl.list(limit=1, fields=("commenturl",))
        except Exception as e:
            logger_db_converter.debug(e)
            if config.db_type == "sqlite3":
                await exec_shell("ALTER TABLE `pubtpl` ADD `commenturl` TEXT NOT NULL DEFAULT ''; ")
            else:
                await exec_shell("ALTER TABLE `pubtpl` ADD `commenturl` TEXT ")
                await exec_shell("UPDATE `pubtpl` SET `commenturl` = '' WHERE 1=1 ")

        try:
            await _convert_user()
        except Exception as e:
            logger_db_converter.debug(e)

        await _ensure_column(self.db.task, "browser_state", "ALTER TABLE `task` ADD `browser_state` INTEGER NOT NULL DEFAULT 0", strict=True)
        await _ensure_column(self.db.task, "browser_session", "ALTER TABLE `task` ADD `browser_session` MEDIUMBLOB NULL", strict=True)
        await _ensure_column(self.db.tpl, "browser", "ALTER TABLE `tpl` ADD `browser` TINYINT NOT NULL DEFAULT 0", strict=True)

        # Workbench v1 saved the script in the task and created a locked, empty template.
        async with self.db.transaction() as sql_session:
            templates = await self.db.tpl.list(fields=("id", "userid"), browser=0, lock=True, _groups=Task.BROWSER_GROUP, sql_session=sql_session)
            owners = {t["id"]: t["userid"] for t in templates}
            if owners:
                tasks = await self.db.task.list(
                    fields=("tplid", "userid", "init_env"), limit=None, tplid=list(owners),
                    browser_state=(Task.BROWSER_READY, Task.BROWSER_VERIFY), sql_session=sql_session,
                )
                for task in tasks:
                    tplid, owner = task["tplid"], task["userid"]
                    if owners.get(tplid) != owner or not task["init_env"]:
                        continue
                    try:
                        env = await self.db.user.decrypt(owner, task["init_env"], sql_session=sql_session)
                    except self.db.user.UserDBException:
                        logger_db_converter.warning("无法读取旧浏览器模板 %s 的任务脚本", tplid)
                        continue
                    if isinstance(env, dict) and isinstance(env.get("_qd_browser"), dict):
                        script = await self.db.user.encrypt(owner, env["_qd_browser"], sql_session=sql_session)
                        await self.db.tpl.mod(tplid, tpl=script, browser=True, lock=False, sql_session=sql_session)
                        owners.pop(tplid)

        try:
            # deepcode ignore change_to_is: use "is" will cause error
            if (await update_shell(update(Tpl).where(Tpl.userid.is_(None)).where(Tpl.public == 0).values(public=1))) > 0:
                await _convert_tpl(group_with_underline=True)
        except Exception as e:
            logger_db_converter.debug(e)

        try:
            await self.db.tpl.list(limit=1, fields=("init_env",))
        except Exception as e:
            logger_db_converter.debug(e)
            await exec_shell("ALTER TABLE `tpl` ADD `init_env` TEXT NULL ")
            env = Fetcher().jinja_env
            async with self.db.transaction() as sql_session:
                for tpl in await self.db.tpl.list(fields=("id", "userid", "tpl", "variables", "init_env"), sql_session=sql_session):
                    if not tpl["init_env"]:
                        variables = json.loads(tpl["variables"] or "[]")
                        init_env = {}
                        if variables:
                            _tpl = await self.db.user.decrypt(0 if not tpl["userid"] else tpl["userid"], tpl["tpl"], sql_session=sql_session)
                            try:
                                for x in env.parse(_tpl).find_all(Filter):
                                    if x.name == "default" and isinstance(x.node, Name) and len(x.args) > 0 and x.node.name in variables and x.node.name not in init_env:
                                        try:
                                            init_env[x.node.name] = x.args[0].as_const()
                                        except Exception as err:
                                            logger_db_converter.debug("Convert init_env error: %s", err, exc_info=True)
                            except Exception as err:
                                logger_db_converter.debug("Convert init_env error: %s", err, exc_info=True)
                        await self.db.tpl.mod(tpl["id"], init_env=json.dumps(init_env), sql_session=sql_session)
