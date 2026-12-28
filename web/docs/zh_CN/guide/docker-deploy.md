# Docker 部署教程（s-silt/qd fork）

> 本教程介绍如何使用 [s-silt/qd](https://github.com/s-silt/qd) 部署 QD 框架，包括 AI 签到工作台、在线浏览器和定时任务。
>
> 拿到 fork 镜像有两种方式：
> - **方式 A（推荐，免构建）**：直接用 CI 自动发布的预构建镜像 [`ghcr.io/s-silt/qd:latest`](https://github.com/s-silt/qd/pkgs/container/qd)。每次推送到 `main` 都会自动构建并推送包含本 fork 全部改动与 Playwright Chromium 支持的两阶段精简镜像（Python 3.12-slim）。
> - **方式 B（本地构建）**：用 `docker-compose.local.yml` 基于本地源码构建。主 `Dockerfile` 通过 `COPY` 打包当前目录源码，**会包含你的本地改动**；存量升级务必保留原 `AES_KEY` 与 `COOKIE_SECRET`。

## 目录

- [一、环境准备](#一环境准备)
- [二、快速部署（推荐：docker compose）](#二快速部署推荐docker-compose)
- [三、纯 Docker 命令部署](#三纯-docker-命令部署)
- [四、生产环境配置](#四生产环境配置)
  - [必改：密钥与域名](#必改密钥与域名)
  - [使用 MySQL 替代 SQLite](#使用-mysql-替代-sqlite)
  - [启用 AI 辅助签到模板生成](#启用-ai-辅助签到模板生成)
  - [启用 Playwright 自动抓包](#启用-playwright-自动抓包)
  - [Nginx 反向代理 + HTTPS](#nginx-反向代理--https)
- [五、更新 / 回滚 / 备份](#五更新--回滚--备份)
- [六、常见问题](#六常见问题)

---

## 一、环境准备

### 系统要求

| 项目 | 最低 | 推荐 |
| --- | --- | --- |
| CPU | 1 核 | 2 核 |
| 内存 | 512 MB | 2 GB+（启用 Playwright 需 2GB+） |
| 磁盘 | 2 GB | 10 GB+ |
| 系统 | 任意 Linux / macOS / Windows | Ubuntu 22.04+ / Debian 12+ |

### 安装 Docker

```bash
# Linux 一键脚本
curl -fsSL https://get.docker.com | bash
sudo systemctl enable --now docker

# 把当前用户加入 docker 组（可选，避免每次 sudo）
sudo usermod -aG docker $USER
newgrp docker

# 验证
docker --version
docker compose version   # 注意是 "docker compose"（V2），不是 docker-compose
```

> Windows / macOS 直接装 [Docker Desktop](https://www.docker.com/products/docker-desktop/)。

---

## 二、快速部署（推荐：docker compose）

### 1. 克隆 fork 仓库

```bash
git clone https://github.com/s-silt/qd.git
cd qd
```

### 2. 修改 `docker-compose.local.yml`

至少改这三行（明文密钥不能用于生产）：

```bash
# 生成随机密钥
openssl rand -hex 32   # 用作 COOKIE_SECRET
openssl rand -hex 32   # 用作 AES_KEY
```

编辑 `docker-compose.local.yml`：

```yaml
environment:
  - DOMAIN=qd.yourdomain.com           # 你的域名（不带 http/https）或 IP:PORT
  - COOKIE_SECRET=刚才生成的第一个随机串
  - AES_KEY=刚才生成的第二个随机串
```

### 3. 启动

```bash
docker compose -f docker-compose.local.yml up -d --build
```

首次构建大约 1-3 分钟（视网络），看到 `qd Started` 表示成功。

**💡 免本地构建（方式 A，推荐）**：fork 已配置 CI，每次推送 `main` 会在 GitHub Actions 上自动构建并发布镜像到 `ghcr.io/s-silt/qd:latest`。把 `docker-compose.local.yml` 里 qd 服务的 `build:` 段替换为 `image:`，即可跳过本地构建：

```yaml
services:
  qd:
    image: ghcr.io/s-silt/qd:latest   # 取代原 build: 段；其余 environment / volumes / restart 不变
```

然后 `docker compose -f docker-compose.local.yml up -d`（无需 `--build`）启动；以后升级只要：

```bash
docker compose -f docker-compose.local.yml pull && docker compose -f docker-compose.local.yml up -d
```

> 若该 GHCR 包仍为 private，拉取前先 `docker login ghcr.io`（GitHub 用户名 + 一个具 `read:packages` 权限的 PAT）；或在仓库 Packages 设置里把它改为 public。
> CI 工作流定义见 `.github/workflows/publish-ghcr-fork.yml`，可在仓库 **Actions** 页查看每次构建状态。

### 4. 访问

打开浏览器访问 `http://你的服务器IP:8923` —— 第一个注册的账号会自动设为管理员。

### 5. 查看日志

```bash
docker compose -f docker-compose.local.yml logs -f qd
# Ctrl+C 退出查看
```

启动日志中如果看到下面这类 WARNING，说明你忘了改密钥：

```
[安全] COOKIE_SECRET 未设置, 当前为默认值 'binux'。
[安全] AES_KEY 未设置, 当前为默认值 'binux'。
```

---

## 三、纯 Docker 命令部署

不想用 compose 也行：

```bash
# 1. 拉取代码
git clone https://github.com/s-silt/qd.git && cd qd

# 2. 构建镜像（若启用在线浏览器录制，加 --build-arg INSTALL_PLAYWRIGHT=1）
docker build -f Dockerfile --build-arg INSTALL_PLAYWRIGHT=1 -t s-silt/qd:local .

# 3. 启动 redis
docker run -d --name redis --restart unless-stopped \
    -v $(pwd)/redis/data:/data redis:alpine --loglevel warning

# 4. 启动 qd
docker run -d --name qd --restart unless-stopped \
    --link redis \
    -p 8923:80 \
    -v $(pwd)/config:/usr/src/app/config \
    -e DOMAIN=qd.yourdomain.com \
    -e COOKIE_SECRET=$(openssl rand -hex 32) \
    -e AES_KEY=$(openssl rand -hex 32) \
    -e REDISCLOUD_URL=redis://redis:6379 \
    --shm-size=1gb \
    s-silt/qd:local
```

> 注意：`--shm-size=1gb` 是 Playwright Chromium 需要的共享内存，不设置可能导致浏览器崩溃。
>
> 也可以跳过第 2 步的本地构建，直接把第 4 步的 `s-silt/qd:local` 换成预构建镜像 `ghcr.io/s-silt/qd:latest`（先 `docker pull ghcr.io/s-silt/qd:latest`）。

---

## 四、生产环境配置

### 必改：密钥与域名

| 变量 | 说明 | 不改的后果 |
| --- | --- | --- |
| `COOKIE_SECRET` | 用户登录态加密密钥 | 任何人能伪造登录 |
| `AES_KEY` | 数据库内 har / 环境变量加密密钥 | 加密形同虚设 |
| `DOMAIN` | 邮件链接、推送链接显示域名 | 邮件重置密码、推送链接打不开 |

### 使用 MySQL 替代 SQLite

默认 SQLite 适合个人使用；任务量大或多用户建议用 MySQL。

在 `docker-compose.local.yml` 中加入 MySQL 服务：

```yaml
services:
  qd:
    # ... 已有内容 ...
    depends_on:
      redis:
        condition: service_started
      mysql:
        condition: service_healthy  # 等 MySQL 健康检查通过(而非仅"已启动")再拉起 qd
    environment:
      - DB_TYPE=mysql
      - JAWSDB_MARIA_URL=mysql://qd:your-mysql-password@mysql:3306/qd?auth_plugin=mysql_native_password
      # ... 其他不变 ...

  mysql:
    image: mysql:8.0
    container_name: qd-mysql
    restart: unless-stopped
    environment:
      - MYSQL_ROOT_PASSWORD=root-password
      - MYSQL_DATABASE=qd
      - MYSQL_USER=qd
      - MYSQL_PASSWORD=your-mysql-password
    volumes:
      - ./mysql/data:/var/lib/mysql
    command:
      - --default-authentication-plugin=mysql_native_password
      - --character-set-server=utf8mb4
      - --collation-server=utf8mb4_unicode_ci
    healthcheck:
      test: ["CMD", "mysqladmin", "ping", "-h", "127.0.0.1", "-uqd", "-pyour-mysql-password"]
      interval: 5s
      timeout: 5s
      retries: 20  # MySQL 首次初始化较慢, 给足就绪时间
```

> QD 启动时会**自动等待并重试连接数据库**(默认最多重试 10 次、间隔递增, 约覆盖 2~3 分钟), 因此 MySQL 首次初始化较慢时 qd 会自动等其就绪后再连接, **不再需要手动 `docker compose restart qd`**。
>
> 如需调整重试行为, 可设环境变量 `DB_CONNECT_MAX_RETRY`(默认 `10`, 设为负数表示一直等到数据库就绪)与 `DB_CONNECT_RETRY_INTERVAL`(默认 `3.0` 秒, 实际等待按尝试次数线性递增, 上限 30s)。配合上面的 `healthcheck` + `depends_on: condition: service_healthy` 效果最佳。

### 启用 AI 辅助签到模板生成

取消 `docker-compose.local.yml` 里 AI 段落的注释：

```yaml
environment:
  - AI_API_KEY=sk-xxxxxxxxxxxxxxxx          # 必填
  - AI_BASE_URL=https://api.deepseek.com/v1 # 可选，默认 https://api.openai.com/v1
  - AI_MODEL=deepseek-chat                  # 可选
```

然后 `docker compose -f docker-compose.local.yml up -d --force-recreate qd`。

详细操作流程见 [AI 转换签到模板教程](./ai-sign-template.md)。

### 启用工作台在线录制

使用带 Playwright 和 Chromium 的镜像，启用单进程 Web 服务，并设置独立的 COOKIE_SECRET 和 AES_KEY。升级已有实例时保留现有密钥。

如需调整 Playwright 参数，添加以下环境变量：

```yaml
environment:
  - AI_WORKBENCH_BROWSER=true
  - PLAYWRIGHT_HEADLESS=true              # 无头模式，默认 true
  - PLAYWRIGHT_MAX_CONCURRENT=2           # 最大并发抓包数
  - PLAYWRIGHT_DEFAULT_TIMEOUT_MS=60000   # 单次抓包超时（毫秒）
  - PLAYWRIGHT_ALLOW_HOSTS=               # 域名白名单，逗号分隔
```

详细操作流程见 [在线录制](./auto-capture.md)。

### Nginx 反向代理 + HTTPS

直接暴露 8923 不安全。生产建议在前面挂 Nginx + Let's Encrypt：

```nginx
server {
    listen 443 ssl http2;
    server_name qd.yourdomain.com;

    ssl_certificate     /etc/letsencrypt/live/qd.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/qd.yourdomain.com/privkey.pem;

    client_max_body_size 50m;   # HAR 文件最大 50MB

    location / {
        proxy_pass http://127.0.0.1:8923;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade   $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 300s;
    }
}

server {
    listen 80;
    server_name qd.yourdomain.com;
    return 301 https://$host$request_uri;
}
```

注意启用 HTTPS 后建议同时设置 QD 环境变量：

```yaml
environment:
  - COOKIE_SECURE_MODE=True
  - MAIL_DOMAIN_HTTPS=True
```

---

## 五、更新 / 回滚 / 备份

### 升级前必读：数据与老 HAR 模板兼容性

本 fork 相对官方版本的所有改动 **均为后向兼容**，从老版本升级 **不会破坏任何已有 HAR 签到模板**：

| 改动 | 是否影响老模板 | 说明 |
| --- | --- | --- |
| 集中 AI 签到入口 | 否 | 新模板从 AI 签到工作台生成，已有模板继续使用 QD 执行引擎 |
| Cookie 获取页面 `/get_cookies` | 否 | 纯新增功能 |
| `worker.push_batch` N+1 重构 | 否 | 只优化查询次数，推送内容、判定逻辑、调度规则一字未改 |
| `worker.clear_log` 改批量删除 | 否 | 一次性删过期日志 vs 逐条删，结果一致 |
| `db.tasklog/task/tpl.list` kwargs 支持 list | 否 | 完全向后兼容：标量走 `=`，list 才走 `IN` |
| `run.py` 缩进修复 + 默认密钥告警 | 否 | 只影响启动流程，不碰任务执行 |
| 中文教程 | 否 | 纯文档 |

**核心未改文件**（任务执行关键路径）：

- `libs/fetcher.py` —— HTTP 请求重放引擎
- `libs/safe_eval.py` —— 变量沙箱
- `libs/cookie_utils.py` —— Cookie 会话
- `tpl` / `task` / `tasklog` 三张表的数据库 schema
- 模板里的 `har`、`env`、`variables` 字段格式

数据库与 `./config` 目录在升级时原地保留，容器重建不丢数据，老任务下次到点继续按原 HAR 重放。

### 关于密钥的特别提醒

升级到本 fork 后，启动日志可能出现：

```
[安全] COOKIE_SECRET 未设置, 当前为默认值 'binux'。
[安全] AES_KEY 未设置, 当前为默认值 'binux'。
```

遇到上述告警时，先对照升级前的运行环境、Compose 配置以及挂载的 `config/` 目录，确认实例加载了原有密钥，再继续验收。保留原 `AES_KEY` 才能解密历史任务，保留原 `COOKIE_SECRET` 才能让现有登录会话继续有效。

### 更新代码（拉取 fork 最新提交并重新构建）

```bash
cd qd
git pull
docker compose -f docker-compose.local.yml up -d --build
```

### 回滚

```bash
git log --oneline -10              # 找到要回滚到的 commit
git checkout <commit-sha>
docker compose -f docker-compose.local.yml up -d --build
```

### 备份数据

SQLite 默认部署可在运行中通过 SQLite 备份接口导出已提交数据。请在 Compose 项目目录执行，保存生成的快照并单独备份配置、上传文件和所需的 Redis 持久化数据。直接打包运行中的数据库和 WAL 文件可能漏掉已提交的任务。

```bash
snapshot="qd-$(date +%Y%m%d-%H%M%S).db"
docker compose exec -T qd python backup.py export config/database.db "config/$snapshot" &&
  mv "config/$snapshot" .
```

使用 MySQL 时，先将含有客户端连接信息的配置文件只读挂载到数据库容器的 /run/secrets/qd-client.cnf。以下示例适用于 InnoDB，导出期间应避免修改表结构。

```bash
(
  set -euo pipefail
  umask 077
  tmp=$(mktemp ./qd-mysql.XXXXXX)
  trap 'rm -f "$tmp"' EXIT
  docker exec qd-mysql mysqldump --defaults-extra-file=/run/secrets/qd-client.cnf \
    --single-transaction --no-tablespaces qd | gzip > "$tmp"
  gzip -t "$tmp"
  mv "$tmp" "qd-mysql-$(date +%Y%m%d-%H%M%S).sql.gz"
)
```

### 与上游同步

如果想把上游 [qd-today/qd](https://github.com/qd-today/qd) 的新功能合并到 fork：

```bash
git remote add upstream https://github.com/qd-today/qd.git
git fetch upstream
git merge upstream/main
# 解决冲突后
git push origin main
```

---

## 六、常见问题

### Q1：构建时卡在 `pip install` 或下载非常慢

`Dockerfile` 中 `requirements.txt` 已配置国内源加速；若宿主机网络受限：

1. 直接使用 GitHub Actions 构建发布的 `ghcr.io/s-silt/qd:latest` 免构建镜像；
2. 或在 `Dockerfile` 的 `pip install` 步骤手动追加 `-i https://mirrors.aliyun.com/pypi/simple/`。

### Q2：浏览器打不开，端口冲突

`docker compose -f docker-compose.local.yml ps` 看 qd 是否 `Up`。
端口被占用就改 `8923:80` 左侧那个 8923 为别的端口。

### Q3：日志里报 `redis connection refused`

redis 容器还没就绪时 qd 就启动了。**Redis 连接失败不会导致 qd 崩溃**(只是告警, 影响限流/队列等功能), redis 起来后 qd 会自动重连, 通常无需处理。若持续报错, 检查 `REDISCLOUD_URL` 与 redis 服务状态。

> 数据库(MySQL/SQLite)连接失败则不同——但 qd 启动时已会自动重试等待数据库就绪(见上文「使用 MySQL 替代 SQLite」), 同样不需要手动重启。

### Q4：怎么删除所有数据从头开始

```bash
docker compose -f docker-compose.local.yml down
rm -rf config redis/data mysql/data
docker compose -f docker-compose.local.yml up -d --build
```

### Q5：升级 Docker 镜像后老数据还在吗

在。所有用户数据都在宿主机的 `./config`（SQLite + 上传文件）和 `./mysql/data` / `./redis/data` 中，删容器重建不影响数据，但**必须保留原有的 `AES_KEY` 和 `COOKIE_SECRET`**。

### Q6：怎么进一步减小镜像体积

主 `Dockerfile` 已切换为 Python 3.12 两阶段精简构建，并且 `ddddocr` / Playwright / `Faker` / `Redis` 均已改造成按需懒加载；若不需要内置浏览器在线录制，构建时保持默认 `--build-arg INSTALL_PLAYWRIGHT=0` 即可跳过 Chromium 体积。

### Q7：在线录制报错 / Chromium 崩溃

1. 确保 `docker-compose.yml` 中设置了 `shm_size: 1gb`（Chromium 需要较大共享内存）
2. 检查日志：`docker compose logs qd | grep -i playwright`
3. 如果内存不足，减少 `PLAYWRIGHT_MAX_CONCURRENT` 为 1

### Q8：AI 功能不工作

1. 检查 `AI_API_KEY` 是否正确设置
2. 登录 QD，打开「AI 签到工作台」，用一次已清理敏感数据的签到 HAR 测试分析
3. 检查日志中的 AI 调用错误信息
4. 尝试更换 `AI_BASE_URL` 和 `AI_MODEL`

---

## 七、相关文档

- [HAR 抓包教程](./har-capture.md)
- [AI 签到工作台](./ai-sign-template.md)
- [在线录制](./auto-capture.md)
- [使用指南](./how-to-use.md)
- [常见问题](./faq.md)
