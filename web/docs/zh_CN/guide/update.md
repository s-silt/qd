# 更新方法

> [!CAUTION]
> **操作前请务必备份数据库与配置文件（尤其是 `config/` 目录以及 `.env` / `docker-compose*.yml`）！**
> 升级已有实例时，**必须保留原有的 `AES_KEY` 和 `COOKIE_SECRET`**，否则数据库内已加密的任务环境变量与历史 Cookie 将无法解密。
> 更新完成后请刷新或清理浏览器缓存，以加载最新前端资源（`web/static/css/app.css` 与 ESM 脚本）。

## 方式一：GHCR 预构建镜像更新（推荐）

适用于使用 `ghcr.io/s-silt/qd:latest` 部署的场景（含 PVE Docker / Compose）：

```bash
# 1. 进入部署目录并先备份 config 数据
cd /path/to/qd
tar -czf qd-config-backup-$(date +%F).tar.gz config/

# 2. 使用现有部署中指向 ghcr.io/s-silt/qd 的 Compose 文件和服务名
docker compose pull qd
docker compose up -d --no-deps qd
```

## 方式二：本地源码重构构建（`docker-compose.local.yml`）

```bash
cd /path/to/qd
tar -czf qd-config-backup-$(date +%F).tar.gz config/

git fetch origin
git pull --ff-only origin main
docker compose -f docker-compose.local.yml up -d --build
```

> 如需在自建镜像中内置 Playwright Chromium 供在线浏览器录制使用，构建时可传入参数：
> `docker compose -f docker-compose.local.yml build --build-arg INSTALL_PLAYWRIGHT=1 && docker compose -f docker-compose.local.yml up -d`

## 方式三：源码直接部署更新（非 Docker / PVE LXC 原生 Python）

```bash
cd /path/to/qd
cp -a config/ config.bak.$(date +%F)

git pull --ff-only origin main
pip install -r requirements.txt
# 重启你的 systemd / supervisor / run.py 守护进程
systemctl restart qd
```
