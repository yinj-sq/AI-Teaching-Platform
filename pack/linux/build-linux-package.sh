#!/usr/bin/env bash
# ============================================================
# AI Teaching Platform — Linux（信创）安装包构建脚本
# 产出（--out 目录）：
#   ai-teaching-platform-<版本>-<架构>.tar.gz   通用离线包
#   ai-teaching-platform_<版本>-1_<deb架构>.deb  UOS / Debian 系原生包
#   ai-teaching-platform-<版本>-1.<架构>.rpm     麒麟 / openEuler 原生包
#   SHA256SUMS-<架构>                           校验值
#
# 用法：
#   bash pack/linux/build-linux-package.sh [选项]
# 选项：
#   --arch ARCH            目标架构 x86_64|aarch64（默认按本机 uname -m）
#   --version X.Y.Z        版本号（默认读取 pack/setup.nsi 的 PRODUCT_VERSION）
#   --out DIR              产物目录（默认 dist）
#   --staging DIR          保留组装目录（CI 冒烟/排障用；默认临时目录自动清理）
#   --wheels-dir DIR       使用现成 wheel 目录（跳过下载）
#   --skip-wheels-download 不下载 wheels（仅结构验证；产物不含 wheels）
#   --no-deb / --no-rpm / --no-tar  跳过对应产物
#
# 环境变量：PIP_INDEX_URL（默认清华镜像）
# 必须：本脚本只能在 Linux 环境运行（wheel 收集的 environment marker
#       按运行环境评估，Windows 上收集会漏 Linux-only 依赖，见方案文档）。
# ============================================================
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT_NAME="$(basename "$0")"

# ---- 参数 ----
ARCH=""
VER=""
OUT_DIR="$ROOT/dist"
STAGING_DIR=""
WHEELS_DIR=""
SKIP_WHEELS=0
DO_TAR=1; DO_DEB=1; DO_RPM=1

while [ $# -gt 0 ]; do
  case "$1" in
    --arch)        ARCH="${2:?--arch 需要 x86_64|aarch64}"; shift ;;
    --version)     VER="${2:?--version 需要版本号}"; shift ;;
    --out)         OUT_DIR="${2:?--out 需要目录}"; shift ;;
    --staging)     STAGING_DIR="${2:?--staging 需要目录}"; shift ;;
    --wheels-dir)  WHEELS_DIR="${2:?--wheels-dir 需要目录}"; shift ;;
    --skip-wheels-download) SKIP_WHEELS=1 ;;
    --no-deb)      DO_DEB=0 ;;
    --no-rpm)      DO_RPM=0 ;;
    --no-tar)      DO_TAR=0 ;;
    *) echo "!! 未知参数：$1" >&2; exit 1 ;;
  esac
  shift
done

# ---- 架构 / 版本 ----
if [ -z "$ARCH" ]; then
  case "$(uname -m)" in
    x86_64|amd64)  ARCH="x86_64" ;;
    aarch64|arm64) ARCH="aarch64" ;;
    *) echo "!! 无法识别本机架构，请用 --arch 指定" >&2; exit 1 ;;
  esac
fi
case "$ARCH" in
  x86_64)  DEB_ARCH="amd64"; RPM_ARCH="x86_64"
           PLATFORMS=(manylinux_2_28_x86_64 manylinux_2_24_x86_64 manylinux_2_17_x86_64 manylinux2014_x86_64 manylinux2010_x86_64 manylinux1_x86_64) ;;
  aarch64) DEB_ARCH="arm64"; RPM_ARCH="aarch64"
           # aarch64 无 manylinux1/2010 标签，只列实际存在过的代际
           PLATFORMS=(manylinux_2_28_aarch64 manylinux_2_24_aarch64 manylinux_2_17_aarch64 manylinux2014_aarch64) ;;
  *) echo "!! 不支持的架构：$ARCH（支持 x86_64 / aarch64）" >&2; exit 1 ;;
esac

if [ -z "$VER" ]; then
  VER="$(grep -oE 'PRODUCT_VERSION "[0-9]+\.[0-9]+\.[0-9]+"' "$ROOT/pack/setup.nsi" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n1)"
fi
[ -n "$VER" ] || { echo "!! 无法确定版本号（pack/setup.nsi 或 --version）" >&2; exit 1; }

PKG_NAME="ai-teaching-platform"
TAR_TOP="${PKG_NAME}-${VER}-${ARCH}"          # tar.gz 顶层目录名
DEB_VER="${VER}-1"

# ---- 组装目录 ----
STAGE="$(mktemp -d /tmp/aitp-build.XXXXXX)"
trap 'if [ -z "$STAGING_DIR" ]; then rm -rf "$STAGE"; fi' EXIT
if [ -n "$STAGING_DIR" ]; then
  rm -rf "$STAGING_DIR"; mkdir -p "$STAGING_DIR"
  # 必须转绝对路径：rpmbuild 的 --define _topdir 传相对路径时会按
  # 根目录解析（error: File not found: /staging-xxx/...，CI 实测事故）
  STAGE="$(cd "$STAGING_DIR" && pwd)"
fi
# 校验组装目录支持 POSIX 权限：Windows 挂载盘（DrvFS 等）chmod 无效、目录恒 777，
# 会把 777 权限打进安装包（dpkg-deb 也会直接拒绝 control 目录）。
# 默认 /tmp（Linux 原生文件系统）无此问题；显式 --staging 指向挂载盘时立即报错。
chmod 755 "$STAGE" 2>/dev/null || true
if [ "$(stat -c %a "$STAGE" 2>/dev/null || echo 0)" != "755" ]; then
  echo "!! --staging 路径不支持 POSIX 权限（疑似 Windows 挂载盘，目录权限恒 777）。" >&2
  echo "   请改用 Linux 原生文件系统路径（如 /tmp/aitp-stage）或不传 --staging。" >&2
  exit 1
fi
PAYLOAD="$STAGE/payload"
mkdir -p "$PAYLOAD" "$OUT_DIR"

echo "==> [$ARCH] 版本 $VER，产物目录 $OUT_DIR（组装目录 $STAGE）"

# ------------------------------------------------------------
# 1. 收集运行代码（排除清单对齐 pack/setup.nsi，Linux 差异见注释）
# ------------------------------------------------------------
echo "==> [1/8] 收集 backend/ frontend/ docs/ ..."
collect_excludes=(
  --exclude='.git' --exclude='.claude' --exclude='.agents' --exclude='.gitignore'
  --exclude='node_modules' --exclude='__pycache__' --exclude='.pytest_cache'
  --exclude='*.pyc' --exclude='*.log' --exclude='*.gz'
  --exclude='data' --exclude='logs' --exclude='venv' --exclude='deploy'
  --exclude='1' --exclude='pack'
  --exclude='docker-compose.yml' --exclude='docker-compose.https.yml'
  --exclude='Dockerfile' --exclude='Dockerfile.sandbox' --exclude='.dockerignore'
  --exclude='nginx.conf' --exclude='nginx.https.conf'   # Compose 挂载专用，与 Windows 包一致
  --exclude='.env' --exclude='requirements-sandbox.txt' # 沙箱容器专用
  --exclude='tests' --exclude='_ui_fixture.json' --exclude='_ui_result.json'
  --exclude='_ui_shots' --exclude='settings.json' --exclude='err.txt'
  --exclude='out.txt' --exclude='_check.js' --exclude='*.nsi' --exclude='*.bat'
  --exclude='*.ico' --exclude='*.bmp' --exclude='*.exe' --exclude='app.js.broken'
  --exclude='_isolated_review_run.log'
  --exclude='屏蔽词字典.txt'                            # V6.0.0 起完整字典不随包分发
)
# 与 Windows 包差异：Linux 包保留 requirements-linux.txt / setup.sh（Linux 部署需要）
tar -C "$ROOT" "${collect_excludes[@]}" -cf - backend frontend docs 2>/dev/null | tar -C "$PAYLOAD" -xf -

# 根级文件（与 Windows 安装包根目录一致 + setup.sh）
for f in LICENSE README.md setup.sh; do
  [ -f "$ROOT/$f" ] && cp -a "$ROOT/$f" "$PAYLOAD/$f"
done
# deploy 仅含备份脚本（与 Windows 包只打 backup_mongodb.bat 同口径）
mkdir -p "$PAYLOAD/deploy"
cp -a "$ROOT/deploy/backup_mongodb.sh" "$PAYLOAD/deploy/backup_mongodb.sh"
# 安装器文件（systemd unit 等）
mkdir -p "$PAYLOAD/linux"
cp -a "$ROOT/deploy/linux/ai-teaching-backend.service" "$PAYLOAD/linux/"

# ------------------------------------------------------------
# 2. wheels（离线安装依赖）
# ------------------------------------------------------------
echo "==> [2/8] 收集依赖 wheel（$ARCH，cp311 + cp312 双 ABI）"
if [ -n "$WHEELS_DIR" ]; then
  [ -d "$WHEELS_DIR" ] || { echo "!! --wheels-dir 目录不存在：$WHEELS_DIR" >&2; exit 1; }
  cp -a "$WHEELS_DIR" "$PAYLOAD/wheels"
elif [ "$SKIP_WHEELS" = "1" ]; then
  echo "    （--skip-wheels-download：跳过，产物为结构验证用）"
else
  command -v python3 >/dev/null 2>&1 || { echo "!! 需要 python3+pip（收集 wheel 用）" >&2; exit 1; }
  # 主源默认清华镜像（国内网络）；--extra-index-url 挂官方 PyPI 兜底——
  # GitHub Actions 美国机房访问清华可能超时/被限流，失败时逐包回落到官方源
  PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
  PIP_EXTRA_INDEX="${PIP_EXTRA_INDEX_URL:-https://pypi.org/simple}"
  PLAT_ARGS=()
  for p in "${PLATFORMS[@]}"; do PLAT_ARGS+=(--platform "$p"); done
  for abi_py in "cp311:3.11" "cp312:3.12"; do
    abi="${abi_py%%:*}"; py="${abi_py##*:}"
    python3 -m pip download -r "$PAYLOAD/backend/requirements-linux.txt" \
      --only-binary=:all: "${PLAT_ARGS[@]}" \
      --python-version "$py" --implementation cp --abi "$abi" \
      -i "$PIP_INDEX" --extra-index-url "$PIP_EXTRA_INDEX" \
      -d "$PAYLOAD/wheels"
  done
  # 关键 wheel 在列校验（防 pip 平台匹配语义回归，见方案文档第五章实测教训）
  for kw in tiktoken pandas numpy uvloop; do
    ls "$PAYLOAD/wheels" | grep -q "$kw" || { echo "!! 关键依赖 $kw 的 wheel 缺失，中止" >&2; exit 1; }
  done
fi

# ------------------------------------------------------------
# 3. 前端静态资源 gzip 预压缩（兑现 nginx 模板 gzip_static on）
# ------------------------------------------------------------
echo "==> [3/8] 前端 gzip 预压缩"
find "$PAYLOAD/frontend" -type f \
  \( -name '*.js' -o -name '*.css' -o -name '*.mjs' -o -name '*.svg' \
     -o -name '*.json' -o -name '*.html' -o -name '*.txt' \) \
  -size +512c -exec gzip -kf9 {} +

# ------------------------------------------------------------
# 4. 权限规范化 + 版本文件
# ------------------------------------------------------------
echo "==> [4/8] 权限规范化与版本标记 $VER"
# 来源文件可能经 Windows 挂载拷贝（模式失真），统一收紧为标准权限
find "$PAYLOAD" -type d -exec chmod 755 {} + 2>/dev/null || true
find "$PAYLOAD" -type f -exec chmod 644 {} + 2>/dev/null || true
chmod 755 "$PAYLOAD/deploy/backup_mongodb.sh" "$PAYLOAD/setup.sh" 2>/dev/null || true
echo "$VER" > "$PAYLOAD/VERSION"

# ------------------------------------------------------------
# 5. 发布内容安全检查（不得含密钥/数据库/学生数据）
# ------------------------------------------------------------
echo "==> [5/8] 发布内容安全检查"
if find "$PAYLOAD" \( -name '.env' -o -name 'admin_credentials.txt' -o -name '*.pyc' \) | grep -q .; then
  echo "!! 组装目录含禁止发布文件：" >&2
  find "$PAYLOAD" \( -name '.env' -o -name 'admin_credentials.txt' -o -name '*.pyc' \) >&2
  exit 1
fi
[ -d "$PAYLOAD/backend/tests" ] && { echo "!! payload 含 tests 目录" >&2; exit 1; }
[ -d "$PAYLOAD/1" ] && { echo "!! payload 含历史备份目录 1/" >&2; exit 1; }
echo "    检查通过。"

# ------------------------------------------------------------
# 6. 通用离线包 tar.gz
# ------------------------------------------------------------
if [ "$DO_TAR" = "1" ]; then
  echo "==> [6/8] 打包 tar.gz"
  TAR_ROOT="$STAGE/$TAR_TOP"
  rm -rf "$TAR_ROOT"; mkdir -p "$TAR_ROOT"
  cp -a "$ROOT/deploy/linux/install.sh" "$TAR_ROOT/install.sh"
  cp -a "$ROOT/pack/linux/README-安装说明.txt" "$TAR_ROOT/README-安装说明.txt"
  cp -a "$PAYLOAD" "$TAR_ROOT/payload"
  tar -C "$STAGE" -czf "$OUT_DIR/$TAR_TOP.tar.gz" "$TAR_TOP"
fi

# ------------------------------------------------------------
# 7. 原生包 deb / rpm（安装到 /usr/lib/ai-teaching-platform，
#    postinst 调用 install.sh 完成与 tar.gz 完全一致的安装流程）
# ------------------------------------------------------------
DEB_ROOT="$STAGE/debroot"; RPM_ROOT="$STAGE/rpmbuild"
LIB_PKG="/usr/lib/ai-teaching-platform"

if [ "$DO_DEB" = "1" ]; then
  echo "==> [7/8] 打包 deb（$DEB_ARCH）"
  command -v dpkg-deb >/dev/null 2>&1 || { echo "!! 需要 dpkg-deb（Debian/Ubuntu 系系统自带）" >&2; exit 1; }
  rm -rf "$DEB_ROOT"; mkdir -p "$DEB_ROOT/DEBIAN" "$DEB_ROOT$LIB_PKG"
  chmod 755 "$DEB_ROOT" "$DEB_ROOT/DEBIAN" 2>/dev/null || true
  # 兜底：chmod 不生效的挂载（上面已拦截，此处防边角情况）→ 换 /tmp 组装
  if [ "$(stat -c %a "$DEB_ROOT/DEBIAN" 2>/dev/null || echo 0)" != "755" ]; then
    DEB_ROOT="$(mktemp -d /tmp/aitp-deb.XXXXXX)"
    mkdir -p "$DEB_ROOT/DEBIAN" "$DEB_ROOT$LIB_PKG"
  fi
  sed -e "s|@VERSION@|$DEB_VER|g" -e "s|@ARCH@|$DEB_ARCH|g" \
      "$ROOT/pack/linux/deb/control" > "$DEB_ROOT/DEBIAN/control"
  for s in postinst prerm postrm; do
    sed -e "s|@VERSION@|$VER|g" "$ROOT/pack/linux/deb/$s" > "$DEB_ROOT/DEBIAN/$s"
    chmod 755 "$DEB_ROOT/DEBIAN/$s"
  done
  cp -a "$ROOT/deploy/linux/install.sh" "$DEB_ROOT$LIB_PKG/install.sh"
  cp -a "$PAYLOAD" "$DEB_ROOT$LIB_PKG/payload"
  dpkg-deb --build --root-owner-group "$DEB_ROOT" "$OUT_DIR/${PKG_NAME}_${DEB_VER}_${DEB_ARCH}.deb"
fi

if [ "$DO_RPM" = "1" ]; then
  echo "==> [7/8] 打包 rpm（$RPM_ARCH）"
  if ! command -v rpmbuild >/dev/null 2>&1; then
    if command -v apt-get >/dev/null 2>&1 && [ "$(id -u)" = "0" ]; then
      apt-get update -qq >/dev/null 2>&1 || true
      apt-get install -y -qq rpm >/dev/null 2>&1 || { echo "!! 安装 rpm 工具失败（apt-get update && apt-get install rpm）" >&2; exit 1; }
    else
      echo "!! 需要 rpmbuild（ubuntu：sudo apt-get install rpm；或加 --no-rpm 跳过）" >&2; exit 1
    fi
  fi
  # rpmbuild 不能跨架构 --target（x86_64 主机打 aarch64 会报
  # "No compatible architectures found for build"）——aarch64 包请在
  # aarch64 主机/原生 arm64 runner 上构建（GitHub Actions 已配置）
  if [ "$(uname -m)" != "$ARCH" ] && [ "$(uname -m)" != "${ARCH//_/-}" ]; then
    echo "!! 本机架构 $(uname -m) 无法构建 $ARCH 的 rpm（rpmbuild 不支持跨架构）。" >&2
    echo "   请改用 $ARCH 主机构建，或 GitHub Actions（aarch64 job 已用原生 arm64 runner）。" >&2
    exit 1
  fi
  rm -rf "$RPM_ROOT"; mkdir -p "$RPM_ROOT"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
  BR="$RPM_ROOT/BUILDROOT/${PKG_NAME}-${VER}-1.${RPM_ARCH}"
  mkdir -p "$BR$LIB_PKG"
  cp -a "$ROOT/deploy/linux/install.sh" "$BR$LIB_PKG/install.sh"
  cp -a "$PAYLOAD" "$BR$LIB_PKG/payload"
  sed -e "s|@VERSION@|$VER|g" -e "s|@ARCH@|$RPM_ARCH|g" \
      "$ROOT/pack/linux/rpm/ai-teaching-platform.spec" > "$RPM_ROOT/SPECS/ai-teaching-platform.spec"
  rpmbuild -bb --define "_topdir $RPM_ROOT" --target "$RPM_ARCH" \
    "$RPM_ROOT/SPECS/ai-teaching-platform.spec" >/dev/null
  cp "$RPM_ROOT/RPMS/$RPM_ARCH/${PKG_NAME}-${VER}-1.${RPM_ARCH}.rpm" "$OUT_DIR/" 2>/dev/null \
    || cp "$RPM_ROOT/RPMS/${PKG_NAME}-${VER}-1.${RPM_ARCH}.rpm" "$OUT_DIR/"
fi

# ------------------------------------------------------------
# 8. 校验值
# ------------------------------------------------------------
echo "==> [8/8] SHA256 校验值"
( cd "$OUT_DIR" && sha256sum \
    "$TAR_TOP.tar.gz" \
    "${PKG_NAME}_${DEB_VER}_${DEB_ARCH}.deb" \
    "${PKG_NAME}-${VER}-1.${RPM_ARCH}.rpm" \
    2>/dev/null > "SHA256SUMS-$ARCH" || true )
cat "$OUT_DIR/SHA256SUMS-$ARCH" 2>/dev/null || true
echo
echo "构建完成 → $OUT_DIR"
ls -la "$OUT_DIR" | grep -E "$VER|SHA256"
