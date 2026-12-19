# 信创部署指南（小白版）— 麒麟 / 统信 UOS / openEuler

给国产化环境（麒麟、统信 UOS、openEuler 系统；鲲鹏 / 飞腾 / 兆芯 / 海光芯片）用的安装说明。
每个步骤都写成 **做什么 → 怎么做 → 正常应该看到什么**，照着往下做即可。
Windows 版请看 [WINDOWS_DEPLOY.md](WINDOWS_DEPLOY.md)（HTTPS、Redis、Docker 等通用细节也在那）。

> ⚠️ **先看你的芯片**（第一步就查）：`uname -m`
> - 输出 `x86_64` 或 `aarch64` → 继续往下，约 30 分钟装好；
> - 输出 `loongarch64`（龙芯）→ **先读下面这段再决定**。

## 龙芯（loongarch64）特别提醒

本平台的数据存储用的是 MongoDB，而 **MongoDB 官方不支持龙芯架构**，本版本也不支持换成
其他数据库。因此：

- 龙芯机器**装不了**本平台（数据库这一环就卡住）；
- 请改用 MongoDB 支持的 x86_64 / aarch64 机器部署，或联系项目维护者评估适配。

---

## 零、安装包方式（推荐，V6.4.1 起）

比下面的手工步骤省事得多：使用官方 Linux 安装包（通用离线包 tar.gz，或 .deb/.rpm
原生包），一条命令自动完成后文第二、三、四章的全部工作（装依赖、生成密钥、注册
systemd 服务；可选 nginx、防火墙、MongoDB）。

**做什么**：按你的架构（`uname -m` 查：x86_64 / aarch64）选对应安装包：

```bash
tar -xzf ai-teaching-platform-6.4.1-x86_64.tar.gz     # 按架构选 x86_64 / aarch64
cd ai-teaching-platform-6.4.1-*
sudo ./install.sh --with-nginx --with-mongodb          # 可选参数；直接 sudo ./install.sh 也行
```

**正常现象**：最后显示「安装完成」，浏览器打开 `http://服务器IP/` 看到登录页；
管理员账号密码在 `/opt/ai-teaching-platform/deploy/admin_credentials.txt`。

**安装器会自动做的事**：识别麒麟/UOS/openEuler → 找 Python 3.11+（找不到时联网安装）
→ 建 venv 并装依赖（**优先用包内自带 wheels 离线安装**，无需 pip 源）→ 生成密钥 →
创建 `aitp` 运行用户 → 注册并启动 systemd 服务 → 健康检查。MongoDB 缺失时只告警并
给出指引（加 `--with-mongodb` 会尝试联网从官方源自动装）。

**常用命令**：

| 干什么 | 命令 |
|---|---|
| 看状态 | `sudo ./install.sh --status` |
| 升级 | 备份后重新运行安装器（保留 `deploy/.env` 与 `data/`） |
| 卸载 | `sudo ./install.sh --uninstall --yes`（保留 `data/` 与备份，同 Windows 版） |
| 服务管理 | `sudo systemctl restart ai-teaching-backend`；日志 `sudo journalctl -u ai-teaching-backend -f` |
| 忘记密码 | `cd /opt/ai-teaching-platform/backend && sudo -u aitp ../venv/bin/python reset_admin_password.py` |

**nginx 说明**：安装器用 `docs/AI-Teaching-Platform-nossl-linux.conf` 模板生成配置
（**路径已预填，无需手工替换**）；HTTPS 换用 `-ssl-linux.conf` 模板并放证书到
`/etc/ai-teaching-platform/certs/`（文件名 fullchain.pem / privkey.pem）。

> 下面各章的手工步骤保留为**装包失败时的兜底路径**（先读第零章的安装包方式即可）。

---

## 第一章：准备环境（约 5 分钟）

### 1.1 安装系统依赖

**做什么**：先查芯片，再按你的系统类型复制一段命令到终端执行。

```bash
uname -m    # 先确认输出是 x86_64 或 aarch64
```

**麒麟 V10 / openEuler（RHEL 系列）**：

```bash
sudo dnf install -y python3.11 python3.11-devel python3.11-pip \
    gcc gcc-c++ make cmake libglvnd-glx libglib2.0 nginx
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
source "$HOME/.cargo/env"
```

**统信 UOS（Debian 系列）**：

```bash
sudo apt install -y python3.11 python3.11-venv python3.11-dev \
    build-essential cmake libgl1 libglib2.0-0 nginx
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
source "$HOME/.cargo/env"
```

**正常现象**：命令跑完没有大片红色报错即可（Rust 是给后面装 Python 依赖用的，装一次就够）。

### 1.2 安装 MongoDB（数据库）

**做什么**（鲲鹏 / 飞腾 / 兆芯 / 海光都适用）：到官网
https://www.mongodb.com/try/download/community 下载**对应架构**的安装包
（麒麟 V10 一般选 "Amazon Linux 2 (ARM 64)" 那一类）：

```bash
sudo rpm -ivh mongodb-org-server-7.0.*.aarch64.rpm    # 或对应的 x86_64 包
# V5.3 审查修复（P2）：server 包不含 shell 与备份工具，验证/备份需要它们
sudo rpm -ivh mongodb-mongosh-2.*.aarch64.rpm mongodb-database-tools-100.*.aarch64.rpm  # 包名以官方下载页为准
sudo systemctl enable --now mongod
mongosh --eval "db.version()"
```

**正常现象**：最后一条命令能输出一个版本号（如 7.0.x）= 数据库装好了。

---

## 第二章：部署平台（约 15 分钟）

### 2.1 放代码 + 一键脚本

**做什么**：把项目文件复制到 `/opt/ai-teaching-platform`（保留其中的 `data/`、`deploy/` 目录），
然后跑一键脚本：

```bash
sudo mkdir -p /opt/ai-teaching-platform
sudo chown $USER:$USER /opt/ai-teaching-platform
# 把项目文件复制进 /opt/ai-teaching-platform（用 U 盘或 scp 均可）

cd /opt/ai-teaching-platform
chmod +x setup.sh && ./setup.sh --no-start
```

> `setup.sh` 会自动挑选 Python 3.11+（可用 `AITP_PYTHON=/usr/bin/python3.11` 指定）。
> 加 `--no-start` 只做初始化（推荐，之后由 systemd 常驻）；不加则该脚本会**前台启动**
> 服务，测试完按 `Ctrl+C` 停止后再继续下文。

**脚本自动做的事**（等着就行）：建 Python 虚拟环境 → 装依赖 → 创建配置文件 →
随机生成安全密钥。跑完后初始管理员账号密码写在 `deploy/admin_credentials.txt` 里。

**正常现象**：脚本最后显示完成提示。上游 AI 密钥可以稍后登录后台再填（没填只影响 AI 功能，
不影响登录和管理）。

### 2.2 填写配置

**做什么**：`vi deploy/.env`，必改/建议改这几项：

| 配置项 | 填什么 |
|---|---|
| `MASTER_API_KEY` | 上游 AI 服务密钥；可先留空，登录后台再配 |
| `AGGREGATOR_BASE_URL` | AI 服务网址（必填），如 `https://api.deepseek.com/v1` |
| `ADMIN_PASSWORD` | ≥12 字符的强密码（必填） |
| `SECRET_KEY` | 先生成：`python3 -c "import secrets; print(secrets.token_urlsafe(48))"`，**把输出的那串字复制进来**（不要把命令本身粘进去） |
| `PUBLIC_BASE_URL` | 用户将来访问的地址：`http://内网IP` 或 `https://你的域名` |

### 2.3 试启动一下

**做什么**（若 2.1 没用 `--no-start`，服务已在前台运行，直接做下面的浏览器验证后 Ctrl+C）：

```bash
cd /opt/ai-teaching-platform/backend
../venv/bin/gunicorn -c gunicorn_conf.py main:app
```

**正常现象**：在本机浏览器打开 `http://服务器IP:8000` 能看到登录页。
看到了就按 `Ctrl+C` 停掉，继续往下（后面会用 systemd 让它永久常驻）。

### 2.4 备份脚本加执行权限

```bash
chmod +x deploy/backup_mongodb.sh    # 建议之后把它加入 /etc/cron.daily 每天自动备份
```

---

## 第三章：Nginx 反向代理（约 5 分钟）

Nginx 的作用：让用户不用输 `:8000`，直接访问 `http://服务器IP/` 就是平台。

### 3.1 复制模板并改 6 处

> **nginx 版本要求 ≥ 1.25.1**（SSL 模板使用 `http2 on;` 指令）。先执行 `nginx -v` 确认；
> 旧版（1.16/1.20/1.23）请把模板里的 `listen 443 ssl;`+`http2 on;` 改为
> `listen 443 ssl http2;`，否则 `nginx -t` 报 `unknown directive "http2"`。
> V6.4.1 起提供 **Linux 专用模板** `AI-Teaching-Platform-nossl-linux.conf` /
> `AI-Teaching-Platform-ssl-linux.conf`（路径已预填 `/opt/ai-teaching-platform/`，
> 日志已写 `/var/log/nginx/`），手工部署可直接复制使用，省去下表的路径替换；
> 安装包方式（第零章）会自动选用它们。

**做什么**：内网（HTTP）用 `docs/AI-Teaching-Platform-nossl.conf`；公网（HTTPS）用
`docs/AI-Teaching-Platform-ssl.conf`：

```bash
sudo cp docs/AI-Teaching-Platform-nossl.conf /etc/nginx/conf.d/ai-teaching.conf
sudo vi /etc/nginx/conf.d/ai-teaching.conf
```

只需改这 6 处（用查找替换）：

| 模板里原来的 | 改成 |
|---|---|
| `listen 8080` | `listen 80`（独立部署；如与别的系统共用 80 则保持 8080） |
| `server_name _` | 你的域名或服务器 IP |
| `C:/AITP/frontend/` 类路径 | `/opt/ai-teaching-platform/frontend/`（用正斜杠 `/`；**模板中共 4 处 alias/root，逐一替换**） |
| `access_log logs/aitp-access.log` | `/var/log/nginx/access.log`（不改会启动失败报 `CreateFile failed`） |
| 证书路径 `ssl_certificate` 两项 | 你的证书路径（只有 HTTPS 版需要） |
| `root` 里的 Windows 路径 | `/opt/ai-teaching-platform/frontend` |

### 3.2 启动 + 防火墙

```bash
sudo nginx -t                       # 检查配置：显示 ok 才能继续
sudo systemctl enable --now nginx   # 启动并设置开机自启
sudo nginx -s reload                # 以后改了配置用这个重载

# 放行防火墙端口（二选一，看你系统）
sudo firewall-cmd --add-port=80/tcp --permanent && sudo firewall-cmd --add-port=443/tcp --permanent && sudo firewall-cmd --reload   # 麒麟 / openEuler
sudo ufw allow 80/tcp && sudo ufw allow 443/tcp                                                                                    # UOS
```

**正常现象**：浏览器打开 `http://服务器IP/`（不带端口号）能看到登录页。

> 可选提速（每次更新前端文件后跑一次）——预压缩静态资源，兑现模板的 gzip_static：
> `sudo find /opt/ai-teaching-platform/frontend -type f \( -name '*.js' -o -name '*.css' -o -name '*.mjs' -o -name '*.svg' -o -name '*.json' -o -name '*.html' -o -name '*.txt' \) -size +512c -exec gzip -kf9 {} +`
> （`-f` 必须保留：不加会提示已存在且不覆盖，旧 .gz 会继续被 nginx 发送）

---

## 第四章：注册成系统服务（开机自启、崩溃自动重启）

### 4.1 创建服务文件

**做什么**：

```bash
sudo vi /etc/systemd/system/ai-teaching-backend.service
```

把下面整段粘贴进去（⚠️ 服务文件里 `#` 注释必须单独占一行，不能写在命令后面）：

```ini
[Unit]
Description=AI Teaching Platform Backend
After=network.target mongod.service

[Service]
Type=simple
User=root
WorkingDirectory=/opt/ai-teaching-platform/backend
ExecStart=/opt/ai-teaching-platform/venv/bin/gunicorn -c gunicorn_conf.py main:app
Restart=on-failure
RestartSec=5
Environment=PATH=/opt/ai-teaching-platform/venv/bin:/usr/local/bin:/usr/bin:/bin

# 协作默认关闭：单进程模式（无需 Redis）
Environment=COLLAB_MODE=single

[Install]
WantedBy=multi-user.target
```

### 4.2 启动并验证

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ai-teaching-backend
sudo systemctl status ai-teaching-backend    # 看到 active (running) 即成功
curl http://127.0.0.1:8000/api/health        # 显示 {"status":"ok"}
curl -I http://127.0.0.1/                    # 显示 200（说明经过 nginx 也通了）
```

三个都正常 = 部署完成。然后登录后台（用 `deploy/admin_credentials.txt` 里的账号密码）：
「系统配置」填上游密钥 → 「模型管理」启用模型 → 「班级管理」建班发邀请码，学生就能用了。

### 4.3 学生多了要不要多开进程？（可选）

记住 3 行规则（和 Windows 版完全一样）：

```text
默认 1 个进程（COLLAB_MODE=single），不需要 Redis，一个教室够用。
开了"协作编程"但没装 Redis：保持 1 个进程。
装了 Redis（REDIS_ENABLED=1）+ 协作：可改 multi，开 4 或 6 个进程。
```

调整方法：`sudo systemctl edit ai-teaching-backend`，填入（注意同样不能行内注释）：

```ini
[Service]
Environment=COLLAB_MODE=multi
Environment=WEB_CONCURRENCY=4
```

---

## 第五章：日常维护速查

```bash
sudo systemctl restart ai-teaching-backend    # 重启后端（改配置后执行）
sudo journalctl -u ai-teaching-backend -f     # 实时看日志（Ctrl+C 退出）
sudo journalctl -u ai-teaching-backend -n 100 --no-pager   # 看最近 100 行日志
sudo nginx -s reload                          # 重载 nginx
mongodump --db ai_classroom --out /backup/$(date +%Y%m%d)  # 备份数据库
```

**升级新版本**：先备份（上面最后一条）→ 覆盖新代码到 `/opt/ai-teaching-platform`
（**保留 `deploy/` 和 `data/` 目录**；建议先删除旧 `docs/`，新版已移除的文档不会自动消失）
→ **重装依赖**（V5.3.0 起新增了 websockets 等，V6.4.1 继续依赖）：
`./venv/bin/pip install -r backend/requirements-linux.txt -i https://pypi.tuna.tsinghua.edu.cn/simple`
→ `sudo systemctl restart ai-teaching-backend`。

**忘记管理员密码**：`cd backend && ../venv/bin/python reset_admin_password.py`，按提示操作。

---

## 常见问题

| 现象 | 处理 |
|---|---|
| 装 Python 依赖时报 SSL 错误（麒麟 V10） | `sudo dnf install -y ca-certificates` 后重试；仍失败可临时用清华镜像：`pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn <包名>` |
| 启动报 `No module named 'uvicorn.workers'` | `./venv/bin/pip install "uvicorn[standard]"` 后重启服务 |
| nginx 启动报 `[emerg] CreateFile failed` | 配置文件里还有 Windows 相对路径（`logs/...`）没改成 `/var/log/nginx/...`（见 3.1） |
| 管理后台总览出现红条"代码沙箱无 OS 级隔离" | 说明当前是本地降级沙箱；局域网教学可接受，**公网部署请改用 Docker 方式**（见 [WINDOWS_DEPLOY.md](WINDOWS_DEPLOY.md) 的 Docker 一节） |
| 龙芯机器 numpy 装不上 | 龙芯请改用官方源 `pip install -i https://pypi.loongnix.cn/simple numpy`；但按文首提醒，仍建议换 x86_64/aarch64 机器 |

> 说明：本平台的 Windows 版已充分实测；信创环境的 systemd、防火墙与各芯片的依赖包
> 需要在你的目标机器上按本文实际验证一遍再上线。

## 附：信创 Linux 的 Docker 部署（Linux 命令版）

Windows 文档的 Docker 小节是 PowerShell 写法；Linux 等价步骤：

```bash
mkdir -p deploy/certs
cp backend/.env.example deploy/.env
./venv/bin/python backend/ensure_env_secrets.py --allow-unconfigured-upstream  # 生成随机密钥
chown 1000:1000 deploy/.env && chmod 600 deploy/.env   # 容器内以 uid 1000 运行
docker compose --env-file deploy/.env up -d --build
# HTTPS：证书放 deploy/certs/，.env 里填 PUBLIC_BASE_URL，然后：
# docker compose --env-file deploy/.env -f docker-compose.yml -f docker-compose.https.yml up -d --build
# Redis 多进程：先把 deploy/.env 的 REDIS_ENABLED 改为 1，再：
# docker compose --profile redis --env-file deploy/.env up -d
```
