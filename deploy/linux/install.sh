#!/usr/bin/env bash
# ============================================================
# AI Teaching Platform — Linux（信创）安装器
# 适用：麒麟 V10 / 统信 UOS / openEuler（x86_64 / aarch64）
#
# 模式：
#   install.sh                 全新安装（已装过则自动走升级流程）
#   install.sh --upgrade       强制升级（保留 deploy/.env 与 data/）
#   install.sh --uninstall     卸载（需确认；保留 data/ 与备份，与 Windows 版一致）
#   install.sh --status        查看服务与健康状态
#
# 常用选项：
#   --yes                无人值守（卸载时跳过确认）
#   --no-start           只安装不启动服务
#   --no-systemd         不注册系统服务（容器/CI 冒烟用）
#   --offline            禁止联网（系统包安装跳过；依赖只用包内 wheels）
#   --with-nginx         安装/配置 nginx 反向代理（默认端口 80）
#   --nginx-port PORT    自定义 nginx 端口（默认 80）
#   --with-firewall      配置防火墙放行（firewalld 或 ufw）
#   --with-mongodb       尝试联网安装 MongoDB 7.0（失败只告警，不阻断）
#   --install-dir DIR    安装目录（默认 /opt/ai-teaching-platform）
#   --python PATH        指定 Python 3.11+（默认自动查找）
#
# 环境变量：
#   AITP_INSTALL_DIR / AITP_PYTHON / PIP_INDEX_URL
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VERSION_FALLBACK="6.4.1"
SERVICE_NAME="ai-teaching-backend"
RUNTIME_USER="aitp"
DEFAULT_INSTALL_DIR="/opt/ai-teaching-platform"
INSTALL_CONF="/etc/ai-teaching-platform/install.conf"
SYSTEMD_UNIT="/etc/systemd/system/${SERVICE_NAME}.service"
NGINX_CONF="/etc/nginx/conf.d/ai-teaching.conf"
LOG_FILE="/var/log/ai-teaching-install.log"
MIN_GLIBC="2.28"          # 包内 wheels 按 manylinux_2_28 收集（麒麟V10/UOS1070/openEuler22.03+ 均满足）

# ---- 全局状态 ----
MODE="install"
UPGRADE=0
INSTALL_DIR="${AITP_INSTALL_DIR:-$DEFAULT_INSTALL_DIR}"
PYTHON_BIN="${AITP_PYTHON:-}"
OS_FAMILY=""              # rhel / debian
OS_PRETTY=""
ASSUME_YES=0
NO_START=0
NO_SYSTEMD=0
OFFLINE=0
WITH_NGINX=0
NGINX_PORT=80
WITH_FIREWALL=0
WITH_MONGODB=0
WHEELS_DIR=""
PKG_INSTALL_ALLOWED=1     # 0=不允许联网装系统包

# ---- 日志 ----
# 仅当可写 /var/log（root）时落盘；非 root 场景（--status 普通用户查看）不重定向，
# 避免 tee 失败导致管道破裂（SIGPIPE）误伤脚本。
if [ -w /var/log ]; then
  exec > >(tee -a "$LOG_FILE") 2>&1
fi

info()  { echo "[信息] $*"; }
warn()  { echo "[警告] $*" >&2; }
die()   { echo "[错误] $*" >&2; exit 1; }

usage() {
  cat <<'EOF'
用法：install.sh [模式] [选项]

模式：
  （默认）        全新安装；检测到已有安装则自动按升级流程执行
  --upgrade       强制升级（保留 deploy/.env 与 data/）
  --uninstall     卸载（需确认；保留 data/ 与备份）
  --status        查看服务与健康状态

选项：
  --yes                无人值守（卸载时跳过确认）
  --no-start           只安装不启动服务
  --no-systemd         不注册系统服务（容器/CI 冒烟用）
  --offline            禁止联网（系统包安装跳过；依赖只用包内 wheels）
  --with-nginx         安装/配置 nginx 反向代理（默认端口 80）
  --nginx-port PORT    自定义 nginx 端口（默认 80）
  --with-firewall      配置防火墙放行（firewalld 或 ufw）
  --with-mongodb       尝试联网安装 MongoDB 7.0（失败只告警，不阻断）
  --install-dir DIR    安装目录（默认 /opt/ai-teaching-platform）
  --python PATH        指定 Python 3.11+（默认自动查找）

环境变量：AITP_INSTALL_DIR / AITP_PYTHON / PIP_INDEX_URL
EOF
  exit 0
}

# ------------------------------------------------------------
# 参数解析
# ------------------------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    --upgrade)     MODE="upgrade"; UPGRADE=1 ;;
    --uninstall)   MODE="uninstall" ;;
    --status)      MODE="status" ;;
    --yes|-y)      ASSUME_YES=1 ;;
    --no-start)    NO_START=1 ;;
    --no-systemd)  NO_SYSTEMD=1 ;;
    --offline)     OFFLINE=1; PKG_INSTALL_ALLOWED=0 ;;
    --with-nginx)  WITH_NGINX=1 ;;
    --nginx-port)  NGINX_PORT="${2:?--nginx-port 需要端口号}"; shift ;;
    --with-firewall) WITH_FIREWALL=1 ;;
    --with-mongodb)  WITH_MONGODB=1 ;;
    --install-dir) INSTALL_DIR="${2:?--install-dir 需要目录}"; shift ;;
    --python)      PYTHON_BIN="${2:?--python 需要解释器路径}"; shift ;;
    --help|-h)     usage ;;
    *) die "未知参数：$1（--help 查看用法）" ;;
  esac
  shift
done

# ------------------------------------------------------------
# 系统探测
# ------------------------------------------------------------
detect_os() {
  if [ -f /etc/os-release ]; then
    . /etc/os-release
    OS_PRETTY="${PRETTY_NAME:-$ID}"
    case "${ID_LIKE:-$ID}" in
      *rhel*|*fedora*|*centos*|*suse*) OS_FAMILY="rhel" ;;
      *debian*|*ubuntu*)               OS_FAMILY="debian" ;;
      *) case "$ID" in
           kylin|openkylin|openEuler|anolis|uos|deepin) OS_FAMILY="rhel" ;;
           *) OS_FAMILY="" ;;
         esac ;;
    esac
  fi
  # UOS/深度属于 Debian 系；openEuler/麒麟属于 RHEL 系
  case "${ID:-}" in
    uos|deepin) OS_FAMILY="debian" ;;
    openEuler|anolis|kylin|openkylin|neokylin|centos|rhel) OS_FAMILY="rhel" ;;
  esac
  if [ -z "$OS_FAMILY" ]; then
    if command -v dnf >/dev/null 2>&1; then OS_FAMILY="rhel"
    elif command -v apt-get >/dev/null 2>&1; then OS_FAMILY="debian"
    else
      warn "无法识别发行版（$OS_PRETTY）。系统包安装步骤将被跳过，请手工准备 Python 3.11+ 与依赖。"
    fi
  fi
  info "系统：${OS_PRETTY:-未知}（${OS_FAMILY:-未知} 系），架构：$(uname -m)"
}

arch_check() {
  local a
  a="$(uname -m)"
  case "$a" in
    x86_64|aarch64) return 0 ;;
    loongarch64) die "检测到龙芯架构（loongarch64）：MongoDB 官方不支持龙芯，本平台无法部署。请改用 x86_64 / aarch64 机器（详见 docs/信创_DEPLOY.md 开头说明）。" ;;
    *) warn "非预期架构：$a（支持的架构为 x86_64 / aarch64）。继续安装，若依赖安装失败请换架构。" ;;
  esac
}

glibc_check() {
  local v
  v="$(ldd --version 2>/dev/null | head -n1 | grep -oE '[0-9]+\.[0-9]+' | head -n1 || true)"
  [ -n "$v" ] || return 0
  if [ "$(printf '%s\n%s\n' "$MIN_GLIBC" "$v" | sort -V | head -n1)" != "$MIN_GLIBC" ]; then
    die "glibc 版本过低（$v < $MIN_GLIBC）：包内依赖 wheel（manylinux_2_28）无法运行。请升级系统或改用 Docker 部署方式。"
  fi
}

# ------------------------------------------------------------
# 包管理封装（联网；OFFLINE 或不可用时跳过）
# ------------------------------------------------------------
pkg_install() { # $@ = 包名...
  [ "$PKG_INSTALL_ALLOWED" = "1" ] || return 1
  [ -n "$OS_FAMILY" ] || return 1
  if [ "$OS_FAMILY" = "rhel" ]; then
    command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1 || return 1
    if command -v dnf >/dev/null 2>&1; then dnf install -y "$@"
    else yum install -y "$@"; fi
  else
    command -v apt-get >/dev/null 2>&1 || return 1
    apt-get update -y >/dev/null 2>&1 || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"
  fi
}

# ------------------------------------------------------------
# Python 3.11+ 查找（找不到且允许联网时尝试安装）
# ------------------------------------------------------------
find_python() {
  local cand found=""
  if [ -n "$PYTHON_BIN" ]; then
    if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then
      die "指定的 $PYTHON_BIN 不是 Python 3.11+。"
    fi
    info "使用指定 Python：$PYTHON_BIN（$("$PYTHON_BIN" -V 2>&1)）"
    return 0
  fi
  for cand in python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1 && \
       "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then
      found="$cand"; break
    fi
  done
  if [ -z "$found" ] && [ "$PKG_INSTALL_ALLOWED" = "1" ] && [ -n "$OS_FAMILY" ]; then
    warn "未找到 Python 3.11+，尝试通过系统包安装（$OS_FAMILY 系）..."
    if [ "$OS_FAMILY" = "rhel" ]; then
      if pkg_install python3.11 python3.11-devel python3.11-pip 2>/dev/null; then
        found="python3.11"
      fi
    else
      if pkg_install python3.11 python3.11-venv python3.11-dev 2>/dev/null; then
        found="python3.11"
      fi
    fi
  fi
  if [ -z "$found" ]; then
    die "未找到可用的 Python 3.11+。请先安装 python3.11（麒麟/openEuler：dnf install -y python3.11 python3.11-devel python3.11-pip；UOS：apt install -y python3.11 python3.11-venv python3.11-dev），或用 --python 指定路径后重试。"
  fi
  PYTHON_BIN="$(command -v "$found")"
  info "使用 Python：$PYTHON_BIN（$("$PYTHON_BIN" -V 2>&1)）"
}

# ------------------------------------------------------------
# 运行用户
# ------------------------------------------------------------
ensure_runtime_user() {
  if id "$RUNTIME_USER" >/dev/null 2>&1; then
    info "运行用户 $RUNTIME_USER 已存在。"
    return 0
  fi
  useradd --system --shell /usr/sbin/nologin --home-dir "$INSTALL_DIR" "$RUNTIME_USER" 2>/dev/null \
    || useradd -r -s /usr/sbin/nologin -d "$INSTALL_DIR" "$RUNTIME_USER" \
    || die "创建系统用户 $RUNTIME_USER 失败。"
  info "已创建运行用户 $RUNTIME_USER。"
}

# ------------------------------------------------------------
# 依赖安装（venv + wheels 离线优先、在线兜底）
# ------------------------------------------------------------
find_wheels_dir() {
  [ -n "$WHEELS_DIR" ] && return 0
  for d in "$INSTALL_DIR/wheels" "$SCRIPT_DIR/payload/wheels" "$SCRIPT_DIR/wheels"; do
    if [ -d "$d" ] && [ -n "$(find "$d" -maxdepth 1 -name '*.whl' -print -quit 2>/dev/null)" ]; then
      WHEELS_DIR="$d"
      info "发现离线 wheel 目录：$WHEELS_DIR"
      return 0
    fi
  done
  WHEELS_DIR=""
}

pip_install_requirements() { # 返回 0=成功
  local reqs="$INSTALL_DIR/backend/requirements-linux.txt"
  if [ -n "$WHEELS_DIR" ]; then
    info "离线安装依赖（--no-index --find-links $WHEELS_DIR）..."
    if "$INSTALL_DIR/venv/bin/pip" install --no-index --find-links "$WHEELS_DIR" -r "$reqs"; then
      return 0
    fi
    warn "离线安装失败（wheel 不完整？），尝试在线安装..."
  fi
  if [ "$OFFLINE" = "1" ]; then
    return 1
  fi
  local idx="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
  "$INSTALL_DIR/venv/bin/pip" install -r "$reqs" -i "$idx"
}

# ------------------------------------------------------------
# 配置初始化（.env + 密钥，幂等）
# ------------------------------------------------------------
init_env() {
  if [ ! -f "$INSTALL_DIR/deploy/.env" ]; then
    info "创建 deploy/.env（模板拷贝）..."
    cp "$INSTALL_DIR/backend/.env.example" "$INSTALL_DIR/deploy/.env"
  else
    info "deploy/.env 已存在，保留现有配置。"
  fi
  chmod 600 "$INSTALL_DIR/deploy/.env"
  if ! "$INSTALL_DIR/venv/bin/python" "$INSTALL_DIR/backend/ensure_env_secrets.py" --allow-unconfigured-upstream; then
    die "配置初始化失败（ensure_env_secrets.py 退出码非 0），不会启动服务。"
  fi
  chmod 600 "$INSTALL_DIR/deploy/.env" 2>/dev/null || true
  [ -f "$INSTALL_DIR/deploy/admin_credentials.txt" ] && chmod 600 "$INSTALL_DIR/deploy/admin_credentials.txt" || true
}

# ------------------------------------------------------------
# systemd 服务
# ------------------------------------------------------------
systemd_available() {
  [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1
}

install_service() {
  sed -e "s|@INSTALL_DIR@|$INSTALL_DIR|g" \
      "$INSTALL_DIR/deploy/linux/ai-teaching-backend.service" > "$SYSTEMD_UNIT"
  info "已写入 $SYSTEMD_UNIT"
  systemctl daemon-reload
  if [ "$NO_START" = "1" ]; then
    systemctl enable "$SERVICE_NAME" || warn "systemctl enable 失败（可稍后手动执行）"
    info "已注册服务（--no-start，未启动）。启动：sudo systemctl start $SERVICE_NAME"
    return 0
  fi
  systemctl enable --now "$SERVICE_NAME" || die "服务启动失败：请查看 sudo journalctl -u $SERVICE_NAME -n 50 排查。"
}

# ------------------------------------------------------------
# MongoDB 检测与（可选）联网安装
# ------------------------------------------------------------
mongo_ok() {
  if command -v mongosh >/dev/null 2>&1; then
    mongosh --quiet --eval 'db.version()' >/dev/null 2>&1 && return 0
  elif command -v mongo >/dev/null 2>&1; then
    mongo --quiet --eval 'db.version()' >/dev/null 2>&1 && return 0
  fi
  (exec 3<>/dev/tcp/127.0.0.1/27017) 2>/dev/null && return 0
  return 1
}

install_mongodb() {
  # 尽力而为：联网从官方源安装；任何一步失败都回落到手工指引
  local ok=0
  if [ "$OS_FAMILY" = "rhel" ]; then
    local arch base
    arch="$(uname -m)"
    if [ "$arch" = "aarch64" ]; then base="https://repo.mongodb.org/yum/amazon/2/mongodb-org/7.0/aarch64/"
    else base="https://repo.mongodb.org/yum/redhat/8/mongodb-org/7.0/x86_64/"; fi
    cat > /etc/yum.repos.d/mongodb-org-7.0.repo <<EOF
[mongodb-org-7.0]
name=MongoDB Repository
baseurl=$base
gpgcheck=1
enabled=1
gpgkey=https://www.mongodb.org/static/pgp/server-7.0.asc
EOF
    if pkg_install mongodb-org-server mongodb-mongosh mongodb-database-tools; then ok=1; fi
  elif [ "$OS_FAMILY" = "debian" ]; then
    local codename key="server-7.0"
    if [ -f /etc/debian_version ]; then
      local dv; dv="$(cat /etc/debian_version | grep -oE '^[0-9]+' || true)"
      case "$dv" in
        12) codename="bookworm" ;;
        11) codename="bullseye" ;;
        10) codename="buster"; key="server-6.0" ;;
        *)  codename="bookworm"; warn "/etc/debian_version=$dv 未识别，按 bookworm 尝试 MongoDB 7.0。" ;;
      esac
    else
      codename="bookworm"
    fi
    if command -v wget >/dev/null 2>&1 && command -v gpg >/dev/null 2>&1; then
      wget -qO- "https://www.mongodb.org/static/pgp/${key}.asc" \
        | gpg --dearmor -o "/usr/share/keyrings/mongodb-${key}.gpg" 2>/dev/null \
        && echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-${key}.gpg ] https://repo.mongodb.org/apt/debian ${codename}/mongodb-org/7.0 main" \
             > /etc/apt/sources.list.d/mongodb-org-7.0.list \
        && if pkg_install mongodb-org-server mongodb-mongosh mongodb-database-tools; then ok=1; fi
    fi
  fi
  if [ "$ok" = "1" ]; then
    systemctl enable --now mongod 2>/dev/null || service mongod start 2>/dev/null || true
    sleep 3
    mongo_ok && { info "MongoDB 已安装并启动。"; return 0; }
  fi
  warn "MongoDB 自动安装未成功。请手工安装后再启动平台（安装方法见 docs/信创_DEPLOY.md 1.2 节）。"
  return 1
}

# ------------------------------------------------------------
# nginx 反向代理（可选）
# ------------------------------------------------------------
setup_nginx() {
  local src="$INSTALL_DIR/docs/AI-Teaching-Platform-nossl-linux.conf"
  [ -f "$src" ] || { warn "未找到 nginx Linux 模板，跳过。"; return 1; }
  if ! command -v nginx >/dev/null 2>&1; then
    if [ "$PKG_INSTALL_ALLOWED" = "1" ] && pkg_install nginx; then
      info "已安装 nginx。"
    else
      warn "未检测到 nginx 且无法自动安装：跳过反向代理（直接访问 http://服务器IP:8000）。"
      return 1
    fi
  fi
  local bak; bak="$(mktemp)"
  [ -f "$NGINX_CONF" ] && cp -a "$NGINX_CONF" "$bak"
  sed -e "s|listen 80;|listen ${NGINX_PORT};|g" \
      -e "s|/opt/ai-teaching-platform|$INSTALL_DIR|g" \
      "$src" > "$NGINX_CONF"
  if nginx -t 2>/dev/null; then
    systemctl enable --now nginx 2>/dev/null || service nginx restart 2>/dev/null || nginx -s reload 2>/dev/null || true
    info "nginx 已配置：访问 http://服务器IP:${NGINX_PORT}/（HTTPS 模板见 docs/AI-Teaching-Platform-ssl-linux.conf）。"
    return 0
  fi
  warn "nginx -t 校验失败：已回滚配置。原因通常是与其他站点配置冲突（duplicate zone=api / upstream backend），请手工对照 docs/AI-Teaching-Platform-nossl-linux.conf 调整。"
  [ -s "$bak" ] && cp -a "$bak" "$NGINX_CONF"
  rm -f "$bak"
  return 1
}

# ------------------------------------------------------------
# 防火墙（可选）
# ------------------------------------------------------------
setup_firewall() {
  local p
  if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active firewalld >/dev/null 2>&1; then
    for p in 80 443; do firewall-cmd --permanent --add-port=${p}/tcp >/dev/null 2>&1 || true; done
    firewall-cmd --reload >/dev/null 2>&1 || true
    info "firewalld：已放行 80/443。"
  elif command -v ufw >/dev/null 2>&1; then
    ufw allow 80/tcp >/dev/null 2>&1 || true
    ufw allow 443/tcp >/dev/null 2>&1 || true
    info "ufw：已放行 80/443。"
  else
    warn "未找到 firewalld/ufw，请手工放行端口（麒麟/openEuler：firewall-cmd --add-port=80/tcp --permanent && firewall-cmd --reload）。"
  fi
}

# ------------------------------------------------------------
# 健康检查
# ------------------------------------------------------------
health_check() {
  # HEALTH_RETRIES 环境变量可缩短等待（--status 用 3 次 ≈ 6 秒快速失败）
  local max="${HEALTH_RETRIES:-30}" i out=""
  for i in $(seq 1 "$max"); do
    if command -v curl >/dev/null 2>&1; then
      out="$(curl -fsS --max-time 3 http://127.0.0.1:8000/api/health 2>/dev/null || true)"
    else
      out="$("$PYTHON_BIN" -c 'import urllib.request,sys; print(urllib.request.urlopen("http://127.0.0.1:8000/api/health", timeout=3).read().decode())' 2>/dev/null || true)"
    fi
    case "$out" in
      *'"status":"ok"'*|*'"status": "ok"'*) info "健康检查通过：$out"; return 0 ;;
    esac
    sleep 2
  done
  warn "健康检查未通过（60 秒内 http://127.0.0.1:8000/api/health 无 ok 响应）。"
  warn "排查：sudo journalctl -u $SERVICE_NAME -n 100；配置文件：$INSTALL_DIR/deploy/.env；日志：$INSTALL_DIR/logs/"
  return 1
}

# ------------------------------------------------------------
# 目录/属主收尾
# ------------------------------------------------------------
finalize_dirs() {
  mkdir -p "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$INSTALL_DIR/deploy"
  # 运行用户可写：deploy（.env 后台保存）、data（学生网盘/作业附件）、logs、venv
  chown -R "$RUNTIME_USER:$RUNTIME_USER" \
    "$INSTALL_DIR/deploy" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$INSTALL_DIR/venv"
  # 清除升级遗留的过期字节码，防止删除的模块仍被导入
  find "$INSTALL_DIR/backend" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
  find "$INSTALL_DIR/backend" -name '*.pyc' -delete 2>/dev/null || true
}

# ------------------------------------------------------------
# 记录安装信息（卸载/升级/状态模式读取）
# ------------------------------------------------------------
write_install_conf() {
  local ver; ver="$(cat "$SCRIPT_DIR/payload/VERSION" 2>/dev/null || echo "$VERSION_FALLBACK")"
  mkdir -p "$(dirname "$INSTALL_CONF")"
  cat > "$INSTALL_CONF" <<EOF
INSTALL_DIR=$INSTALL_DIR
VERSION=$ver
EOF
}

read_install_conf() {
  INSTALL_DIR="$DEFAULT_INSTALL_DIR"
  if [ -f "$INSTALL_CONF" ]; then
    # shellcheck disable=SC1090
    . "$INSTALL_CONF"
  elif [ -f "$DEFAULT_INSTALL_DIR/backend/main.py" ]; then
    INSTALL_DIR="$DEFAULT_INSTALL_DIR"
  fi
}

# ------------------------------------------------------------
# 安装 / 升级
# ------------------------------------------------------------
do_install() {
  [ "$(id -u)" = "0" ] || die "需要 root 权限（安装到 $INSTALL_DIR、创建系统用户与服务）。请用：sudo bash install.sh（+ 原参数）"
  detect_os
  arch_check
  glibc_check

  local payload="$SCRIPT_DIR/payload"
  [ -f "$payload/backend/main.py" ] || die "未找到 $payload/backend/main.py：请从安装包目录运行本脚本（包结构：install.sh + payload/）。"

  # 已装过 → 升级
  if [ "$UPGRADE" = "0" ] && [ -f "$INSTALL_DIR/backend/main.py" ]; then
    UPGRADE=1
    info "检测到已有安装（$INSTALL_DIR），按升级流程执行（保留 deploy/.env 与 data/）。"
  fi

  if [ "$UPGRADE" = "1" ]; then
    warn "升级前请先备份：sudo $INSTALL_DIR/deploy/backup_mongodb.sh"
    if systemd_available && [ -f "$SYSTEMD_UNIT" ]; then
      systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    fi
  fi

  mkdir -p "$INSTALL_DIR" "$INSTALL_DIR/deploy" "$INSTALL_DIR/data" "$INSTALL_DIR/logs"

  # --- 代码 ---
  for item in backend frontend; do
    rm -rf "$INSTALL_DIR/$item"
    cp -a "$payload/$item" "$INSTALL_DIR/$item"
  done
  # docs：升级时整目录替换（旧版已移除的文档不残留，与 Windows 版口径一致）
  rm -rf "$INSTALL_DIR/docs"
  cp -a "$payload/docs" "$INSTALL_DIR/docs"
  # deploy/linux/（systemd unit 等安装器文件）与 deploy/backup_mongodb.sh；
  # deploy 其余内容（.env/凭据/备份/证书）保留
  rm -rf "$INSTALL_DIR/deploy/linux"
  if [ -d "$payload/linux" ]; then
    cp -a "$payload/linux" "$INSTALL_DIR/deploy/linux"
  fi
  # 安装器自复制：deb postrm / rpm %postun 在包文件删除后才执行卸载，
  # 必须依赖安装目录内的副本（/usr/lib 下的原文件届时已不存在）
  if [ -f "${BASH_SOURCE[0]:-$0}" ]; then
    cp -a "${BASH_SOURCE[0]:-$0}" "$INSTALL_DIR/deploy/linux/install.sh"
    chmod 755 "$INSTALL_DIR/deploy/linux/install.sh"
  fi
  if [ -d "$payload/deploy" ]; then
    cp -a "$payload/deploy/." "$INSTALL_DIR/deploy/"
  fi
  # 根级文件（LICENSE / README.md / setup.sh 等）
  for f in LICENSE README.md setup.sh; do
    [ -f "$payload/$f" ] && cp -a "$payload/$f" "$INSTALL_DIR/$f" || true
  done
  # wheels：就地保存，供以后离线升级使用
  if [ -d "$payload/wheels" ]; then
    rm -rf "$INSTALL_DIR/wheels"
    cp -a "$payload/wheels" "$INSTALL_DIR/wheels"
  fi

  # --- Python 与 venv ---
  find_python
  if [ -d "$INSTALL_DIR/venv" ]; then
    if ! "$INSTALL_DIR/venv/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then
      warn "现有 venv 的 Python 低于 3.11，重建 venv。"
      rm -rf "$INSTALL_DIR/venv"
    fi
  fi
  if [ ! -d "$INSTALL_DIR/venv" ]; then
    info "创建虚拟环境（$("$PYTHON_BIN" -V 2>&1)）..."
    "$PYTHON_BIN" -m venv "$INSTALL_DIR/venv" || \
      die "venv 创建失败。UOS/Debian 系请确认已安装 python3.11-venv；RHEL 系确认已安装 python3.11（含 venv 模块）。"
  fi

  # --- 依赖 ---
  find_wheels_dir
  if ! pip_install_requirements; then
    die "依赖安装失败。离线模式请确认 wheels/ 目录完整；在线模式请检查网络与 PIP_INDEX_URL。"
  fi

  # --- 系统库（matplotlib 等运行需要）---
  if [ "$PKG_INSTALL_ALLOWED" = "1" ] && [ -n "$OS_FAMILY" ]; then
    if [ "$OS_FAMILY" = "rhel" ]; then
      if ! ldconfig -p 2>/dev/null | grep -q 'libGL.so' || ! ldconfig -p 2>/dev/null | grep -q 'libglib-2.0.so'; then
        info "安装图形运行库（libGL/libglib，matplotlib 需要）..."
        pkg_install libglvnd-glx glib2 2>/dev/null || warn "系统库安装失败（不影响服务启动，matplotlib 绘图可能报错，可稍后手工安装）。"
      fi
    else
      if ! ldconfig -p 2>/dev/null | grep -q 'libGL.so' || ! ldconfig -p 2>/dev/null | grep -q 'libglib-2.0.so'; then
        info "安装图形运行库（libgl1/libglib2.0-0，matplotlib 需要）..."
        pkg_install libgl1 libglib2.0-0 2>/dev/null || warn "系统库安装失败（不影响服务启动，matplotlib 绘图可能报错，可稍后手工安装）。"
      fi
    fi
  fi

  # --- 配置与密钥 ---
  init_env
  ensure_runtime_user
  finalize_dirs

  # --- MongoDB ---
  if mongo_ok; then
    info "MongoDB 连接正常。"
  else
    if [ "$WITH_MONGODB" = "1" ]; then
      warn "未检测到 MongoDB，尝试联网安装..."
      install_mongodb || true
    fi
    if ! mongo_ok; then
      warn "MongoDB 不可用（127.0.0.1:27017 连接失败）。"
      warn "平台服务启动后登录会报数据库错误；请先安装并启动 MongoDB 再重启服务："
      warn "  sudo systemctl restart $SERVICE_NAME"
      warn "安装方法：docs/信创_DEPLOY.md 1.2 节，或重新运行本安装器加 --with-mongodb。"
    fi
  fi

  # --- systemd ---
  if [ "$NO_SYSTEMD" = "1" ]; then
    info "跳过 systemd 注册（--no-systemd）。手工启动：cd $INSTALL_DIR/backend && ../venv/bin/gunicorn -c gunicorn_conf.py main:app"
  elif systemd_available; then
    install_service
  else
    warn "当前环境无 systemd（容器？）：跳过服务注册。手工启动：cd $INSTALL_DIR/backend && ../venv/bin/gunicorn -c gunicorn_conf.py main:app"
  fi

  # --- 健康检查（仅服务已启动时）---
  if [ "$NO_START" = "0" ] && [ "$NO_SYSTEMD" = "0" ] && systemd_available; then
    health_check || true
  fi

  # --- nginx / 防火墙 ---
  [ "$WITH_NGINX" = "1" ] && setup_nginx || true
  [ "$WITH_FIREWALL" = "1" ] && setup_firewall || true

  write_install_conf

  local ver; ver="$(cat "$SCRIPT_DIR/payload/VERSION" 2>/dev/null || echo "$VERSION_FALLBACK")"
  echo
  echo "============================================================"
  echo " 安装完成（版本 $ver，$([ "$UPGRADE" = "1" ] && echo 升级 || echo 全新安装)）"
  echo "   安装目录：$INSTALL_DIR"
  echo "   访问地址：http://<服务器IP>$([ "$WITH_NGINX" = "1" ] && echo "" || echo ":8000")/"
  echo "   管理员账号：cat $INSTALL_DIR/deploy/admin_credentials.txt"
  echo "   服务状态：sudo systemctl status $SERVICE_NAME"
  echo "   查看日志：sudo journalctl -u $SERVICE_NAME -f ；$INSTALL_DIR/logs/"
  echo "   下一步：登录后台 → 系统配置填上游 AI 密钥 → 模型管理启用模型 → 建班发邀请码"
  echo "   沙箱说明：当前为本地降级沙箱（局域网教学可接受；公网请用 Docker 容器沙箱，见 WINDOWS_DEPLOY.md）"
  echo "============================================================"
}

# ------------------------------------------------------------
# 卸载
# ------------------------------------------------------------
do_uninstall() {
  [ "$(id -u)" = "0" ] || die "需要 root 权限。请用：sudo $0 --uninstall"
  read_install_conf
  if [ ! -d "$INSTALL_DIR/backend" ] && [ ! -f "$SYSTEMD_UNIT" ]; then
    die "未发现安装（$INSTALL_DIR）。"
  fi
  if [ "$ASSUME_YES" = "0" ]; then
    echo "即将卸载：停止并删除服务、删除 $INSTALL_DIR 的程序与配置（含 API 密钥）。"
    echo "保留：data/（学生网盘、作业附件）、MongoDB 业务库、deploy/backups/ 备份（移出安装目录）。"
    printf "确认卸载？输入 yes 继续："
    read -r ans </dev/tty || die "无法读取确认输入。无人值守请使用：install.sh --uninstall --yes"
    [ "$ans" = "yes" ] || die "已取消。"
  fi

  if systemd_available && [ -f "$SYSTEMD_UNIT" ]; then
    systemctl stop "$SERVICE_NAME" 2>/dev/null || true
    systemctl disable "$SERVICE_NAME" 2>/dev/null || true
    rm -f "$SYSTEMD_UNIT"
    systemctl daemon-reload
    info "服务已停止并移除。"
  fi

  # nginx 配置仅删除安装器生成的（带 marker）
  if [ -f "$NGINX_CONF" ] && grep -q 'ai-teaching-platform-installer' "$NGINX_CONF"; then
    rm -f "$NGINX_CONF"
    nginx -s reload 2>/dev/null || true
    info "已移除 nginx 配置 $NGINX_CONF。"
  fi

  # 备份目录移出安装目录后整体删除
  local backups_out=""
  if [ -d "$INSTALL_DIR/deploy/backups" ] && [ -n "$(ls -A "$INSTALL_DIR/deploy/backups" 2>/dev/null)" ]; then
    backups_out="${INSTALL_DIR}.backups.$(date +%Y%m%d%H%M%S)"
    mv "$INSTALL_DIR/deploy/backups" "$backups_out"
    info "历史备份已移出：$backups_out"
  fi

  find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 ! -name data -exec rm -rf {} +
  info "已删除程序与配置；data/ 保留在 $INSTALL_DIR/data（如需彻底删除请手工执行 rm -rf）。"
  info "运行用户 $RUNTIME_USER 保留未删除（如确认无其他用途可 userdel $RUNTIME_USER）。"
  rm -f "$INSTALL_CONF"
  rmdir "$(dirname "$INSTALL_CONF")" 2>/dev/null || true
  echo "卸载完成。"
}

# ------------------------------------------------------------
# 状态
# ------------------------------------------------------------
do_status() {
  read_install_conf
  echo "安装目录：$INSTALL_DIR"
  if [ -f "$INSTALL_CONF" ]; then
    echo "版本：$(grep '^VERSION=' "$INSTALL_CONF" 2>/dev/null | cut -d= -f2 || echo 未知)"
  fi
  if systemd_available && [ -f "$SYSTEMD_UNIT" ]; then
    systemctl is-active "$SERVICE_NAME" >/dev/null 2>&1 \
      && echo "服务：运行中" || echo "服务：未运行"
  else
    echo "服务：未注册 systemd"
  fi
  HEALTH_RETRIES=3 health_check >/dev/null 2>&1 && echo "健康检查：ok" || echo "健康检查：失败（或服务未启动）"
  mongo_ok && echo "MongoDB：连接正常" || echo "MongoDB：连接失败（127.0.0.1:27017）"
  echo "配置文件：$INSTALL_DIR/deploy/.env"
  [ -f "$INSTALL_DIR/deploy/admin_credentials.txt" ] && echo "管理员凭据：$INSTALL_DIR/deploy/admin_credentials.txt"
  echo
  echo "常用命令："
  echo "  重启：sudo systemctl restart $SERVICE_NAME"
  echo "  日志：sudo journalctl -u $SERVICE_NAME -f"
  echo "  备份：sudo $INSTALL_DIR/deploy/backup_mongodb.sh"
  echo "  升级：重新运行安装器；卸载：安装器 --uninstall --yes"
}

# ------------------------------------------------------------
# 入口
# ------------------------------------------------------------
case "$MODE" in
  install|upgrade) do_install ;;
  uninstall)       do_uninstall ;;
  status)          do_status ;;
  *)               die "未知模式：$MODE" ;;
esac
