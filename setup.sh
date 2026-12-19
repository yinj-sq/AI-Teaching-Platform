#!/usr/bin/env bash
# Linux / macOS one-click initialization and startup script.
# Production mode: gunicorn -c gunicorn_conf.py main:app（默认，COLLAB_MODE=single → 1 worker）
# Development mode: python -m uvicorn main:app --reload（开发时手动使用）
set -e
cd "$(dirname "$0")"

# ── 参数解析（--no-start / --offline；可组合）──
# V6.4.1 信创打包：--offline 用包内 wheels 目录离线装依赖（pip --no-index），
# 跳过 pip 自升级；wheel 目录默认 payload/wheels（AITP_WHEELS_DIR 可覆盖）。
NO_START=0
OFFLINE=0
for arg in "$@"; do
  case "$arg" in
    --no-start) NO_START=1 ;;
    --offline)  OFFLINE=1 ;;
    *) echo "!! 未知参数：$arg（支持 --no-start / --offline）" >&2; exit 1 ;;
  esac
done

# V5.3 审查修复（P1）：必须使用 Python 3.11+——依赖（numpy/pandas 等）已要求
# >=3.11，而麒麟/UOS 默认 python3 常见为 3.7/3.8，直接用会装依赖失败。
PYTHON_BIN="${AITP_PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
  for cand in python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1 && \
       "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      PYTHON_BIN="$cand"
      break
    fi
  done
fi
if [ -z "$PYTHON_BIN" ]; then
  echo "!! 需要 Python 3.11 或更高版本（未找到可用的 python3.11/python3.12）" >&2
  echo "   请先安装 python3.11 后重试，或用 AITP_PYTHON=/path/to/python3.11 ./setup.sh" >&2
  exit 1
fi
echo "==> Creating virtual environment ($($PYTHON_BIN -V 2>&1), $PYTHON_BIN)"
[ -d venv ] || "$PYTHON_BIN" -m venv venv
source venv/bin/activate
# 已存在 venv 时同样校验版本（旧 venv 可能是 3.7/3.8 创建）
if ! python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  echo "!! 现有 venv 的 Python 版本低于 3.11（$(python -V 2>&1)），请删除 venv 目录后重跑本脚本" >&2
  exit 1
fi

echo "==> Installing dependencies"
# 审查 P2：pip 源可用 PIP_INDEX_URL 覆盖（非中国大陆网络环境默认清华镜像不可达）
PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
if [ "$OFFLINE" = "1" ]; then
  # 离线模式：只用包内 wheels（不升级 pip，不访问网络）
  WHEELS_DIR="${AITP_WHEELS_DIR:-payload/wheels}"
  if [ ! -d "$WHEELS_DIR" ] || [ -z "$(find "$WHEELS_DIR" -maxdepth 1 -name '*.whl' -print -quit 2>/dev/null)" ]; then
    echo "!! 离线模式需要 wheel 目录：$WHEELS_DIR（可用 AITP_WHEELS_DIR 指定）" >&2
    exit 1
  fi
  pip install --no-index --find-links "$WHEELS_DIR" -r backend/requirements-linux.txt
else
  pip install --upgrade pip -i "$PIP_INDEX"
  # 生产依赖清单：requirements-linux.txt 在 requirements.txt 基础上追加 gunicorn
  pip install -r backend/requirements-linux.txt -i "$PIP_INDEX"
fi

mkdir -p deploy/certs
if [ ! -f deploy/certs/README.md ]; then
  cat > deploy/certs/README.md <<'EOF'
Put HTTPS certificates here when using `docker-compose.https.yml`:

- `fullchain.pem`
- `privkey.pem`

For LAN HTTPS with an IP address, the certificate must include that IP in SAN.
EOF
fi

if [ ! -f deploy/.env ]; then
  echo "==> Copy backend/.env.example -> deploy/.env"
  cp backend/.env.example deploy/.env
fi

# V5.1.1：与 Windows 安装路径（install.bat / start.bat / 安装包）对齐——自动生成
# SECRET_KEY / ADMIN_PASSWORD / SANDBOX_AUTH / MONGO_ROOT_PASSWORD（幂等：已填写
# 的值一律不覆盖）；管理员凭据写入 deploy/admin_credentials.txt。
# 管理员/JWT等身份密钥自动生成；上游API Key允许启动后从后台配置。
# 终审七批（P1）：无头环境不打开编辑器，避免无人值守安装挂起。
chmod 600 deploy/.env
set +e
python backend/ensure_env_secrets.py --allow-unconfigured-upstream
secrets_rc=$?
set -e
if [ "$secrets_rc" -ne 0 ]; then
  echo "!! 配置初始化失败，退出码 $secrets_rc；不会启动服务。" >&2
  exit 1
fi

# 终审九批（P2-1）：cp 默认 umask（通常 022）产出 644 全局可读——真实生产密钥
# 落盘即收紧为 600（仅属主读写），与 Windows pack/install.bat 的创建期
# icacls 收紧策略对齐；无条件执行，对已存在的历史文件一并无害收紧
if [ -f deploy/.env ]; then
  chmod 600 deploy/.env
fi

mkdir -p data

# V5.3 审查修复（P1）：--no-start 只初始化不启动——文档推荐用 systemd 常驻，
# 原脚本 exec gunicorn 前台阻塞，按文档再启 systemd 会端口冲突
if [ "$NO_START" = "1" ]; then
  echo "==> 初始化完成（--no-start，未启动服务）。"
  echo "    生产环境请用 systemd 启动：sudo systemctl start ai-teaching-backend"
  exit 0
fi
echo "==> Starting service  http://127.0.0.1:8000（前台运行，Ctrl+C 停止；生产请用 --no-start + systemd）"
cd backend
# Production mode（默认）：gunicorn + Uvicorn worker。
# COLLAB_MODE=single（默认）→ 1 worker，协作状态在内存；日志轮转见 gunicorn_conf.py。
# 高并发多 worker：deploy/.env 设 COLLAB_MODE=multi 并配置 Redis（REDIS_ENABLED=1）后再调 WEB_CONCURRENCY。
exec gunicorn -c gunicorn_conf.py main:app
# Development mode（开发时手动使用，勿用于生产）：python -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload
