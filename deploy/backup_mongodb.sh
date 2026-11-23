#!/usr/bin/env bash
# ============================================================
# AI Teaching Platform - MongoDB 备份（Linux / Docker 容器版）
# 支持两种模式：
#   模式 A（Docker 容器，推荐 compose 部署）：在 apigate-mongodb 容器内执行
#     mongodump，再将结果 docker cp 到宿主机。
#   模式 B（本地 mongodump）：宿主机安装了 MongoDB Database Tools 时直接用。
#   MODE 环境变量可强制指定：MODE=docker 或 MODE=local；未指定时自动检测
#   （有 docker 且 apigate-mongodb 容器运行中 → docker 模式，否则 local）。
#
# 认证：
#   1) URI 方式（推荐，含凭据）：
#        MONGODB_URI="mongodb://ai_classroom:密码@127.0.0.1:27017/?authSource=admin" \
#          ./backup_mongodb.sh
#      或第一个参数直接传 URI： ./backup_mongodb.sh "mongodb://user:pass@host:27017/?authSource=admin"
#   2) 账号密码方式：MONGODB_USERNAME / MONGODB_PASSWORD（另配 MONGODB_AUTH_DB，默认 admin）
#   都不传时按无认证 localhost 处理（本地未开认证时可用，如 setup.sh 裸机部署）。
#
# 保留期：KEEP_DAYS 环境变量可调，默认 30 天，过期备份自动删除。
# 产物：deploy/backups/<时间戳>/mongo_<时间戳>/  +  data_<时间戳>.tar.gz
#
# cron 调用示例（每日 02:30，使用 Docker Compose 带认证的 MongoDB）：
#   30 2 * * * MONGODB_URI="mongodb://ai_classroom:密码@127.0.0.1:27017/?authSource=admin" \
#     /opt/ai-teaching-platform/deploy/backup_mongodb.sh >> /opt/ai-teaching-platform/logs/backup.log 2>&1
# 注意：URI 中的 127.0.0.1 仅适用于 docker exec 主路径（在 mongodb 容器内执行，
# 容器自身回环即 MongoDB）；降级路径（一次性工具容器）时 127.0.0.1 指向工具容器
# 自身回环会连接失败，脚本会自动把 URI 主机改写为 compose 网络服务名 mongodb。
# 若连接串密码含特殊字符，可将 MONGODB_URI 写入 /root/.backup_mongodb.env（chmod 600）
#   并在 cron 中先 source： 30 2 * * * . /root/.backup_mongodb.env && /opt/.../backup_mongodb.sh
# ============================================================
set -u
# 终审十七批（P3）：下方空数组展开统一用 ${arr[@]+${arr[@]}} 写法——
# bash < 4.4（CentOS 7 / 部分信创系统）对 set -u 下空数组 "${arr[@]}"
# 直接报 unbound variable，无认证备份链路整体失败。

PROJ_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BACKUP_DIR="${PROJ_DIR}/deploy/backups"
DB_NAME="${DB_NAME:-ai_classroom}"
KEEP_DAYS="${KEEP_DAYS:-30}"
MONGO_CONTAINER="${MONGO_CONTAINER:-apigate-mongodb}"
# 数据卷所在容器（学生网盘/作业附件/PPT 数据挂载于 /app/data，见 docker-compose.yml app_data 卷）
BACKEND_CONTAINER="${BACKEND_CONTAINER:-apigate-backend}"
# 终审修复：一次性 Database Tools 容器镜像提为可配置变量——latest 随上游漂移
# （行为可能变化甚至不可用）。
# 终审十八批（P2）：默认值锁定具体 tag（mongo:8.0 配套的 100.10.x 工具线）——
# 原默认 latest 与脚本自身"建议锁 patch"的注释相悖，上游漂移即备份链路整体
# 失效（备份是数据安全最后防线）。升级时 docker pull 确认新 tag 存在后替换。
TOOLS_IMAGE="${TOOLS_IMAGE:-mongodb/mongodb-database-tools:ubuntu100.10.2}"

# ---- 连接参数：命令行参数（URI）> MONGODB_URI > MONGODB_USERNAME/PASSWORD > 无认证 ----
URI="${1:-${MONGODB_URI:-}}"
AUTH_ARGS=()
if [ -z "$URI" ] && [ -n "${MONGODB_USERNAME:-}" ]; then
  AUTH_ARGS=(--username "$MONGODB_USERNAME" --password "${MONGODB_PASSWORD:-}")
  AUTH_ARGS+=(--authenticationDatabase "${MONGODB_AUTH_DB:-admin}")
elif [ -z "$URI" ]; then
  echo "[警告] 未提供 MONGODB_URI/账号密码；若 MongoDB 已开启认证，备份将失败。" >&2
fi
URI_ARGS=()
[ -n "$URI" ] && URI_ARGS=(--uri "$URI")

# ---- 模式选择 ----
MODE="${MODE:-auto}"
if [ "$MODE" = "auto" ]; then
  if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$MONGO_CONTAINER"; then
    MODE="docker"
  else
    MODE="local"
  fi
fi

# ---- 时间戳与输出目录（秒级，避免同分钟重复备份相互覆盖）----
STAMP="$(date +%Y%m%d_%H%M%S)"
OUT="${BACKUP_DIR}/${STAMP}"
mkdir -p "$OUT"

run_mongodump() { # $@ = mongodump 额外参数
  if [ "$MODE" = "docker" ]; then
    if docker exec "$MONGO_CONTAINER" mongodump --version >/dev/null 2>&1; then
      # 容器内 mongodump（旧版镜像自带 Database Tools），输出到容器 /tmp/dump_tmp
      # 后拷出。终审九批（P3）：此前用容器根目录 /dump_tmp——mongo 官方镜像
      # entrypoint 以 gosu 降权后的 mongodb 用户运行容器，/ 为 root 属主 0755，
      # 用户无法 mkdir → 该分支恒失败（仅旧镜像可达，但修复使此路径真正可用）
      docker exec "$MONGO_CONTAINER" mongodump "${URI_ARGS[@]+${URI_ARGS[@]}}" "${AUTH_ARGS[@]+${AUTH_ARGS[@]}}" \
        --db "$DB_NAME" --out /tmp/dump_tmp || return 1
      # 终审修复（P2）：docker cp 目标目录需预先创建（部分 docker 版本对不存在的
      # 目录直接报错）
      mkdir -p "$OUT/mongo_$STAMP"
      docker cp "$MONGO_CONTAINER:/tmp/dump_tmp/." "$OUT/mongo_$STAMP/" && \
        docker exec "$MONGO_CONTAINER" rm -rf /tmp/dump_tmp
    else
      # 审查 P1：官方 mongo:8 镜像自 2026 年 2 月起不再内置 mongodump（浮动标签
      # 会拉到新镜像），容器内执行静默失败=唯一备份链路失效。降级为一次性
      # mongodb-database-tools 容器：挂载宿主机备份目录直写，经 compose 内部
      # 网络连接（URI 中的 mongodb:27017 服务名可解析，无需暴露宿主机端口）。
      # V4.4.7 修复：工具容器内 127.0.0.1/localhost 指工具容器自身回环，连不上
      # MongoDB——把 URI 主机名改写为 compose 网络服务名 mongodb 再直连。
      echo "[警告] 容器内未找到 mongodump（官方 mongo 镜像已移除 Database Tools），" >&2
      echo "        改用一次性工具容器 $TOOLS_IMAGE（首次将拉取镜像）..." >&2
      local net
      net="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' \
        "$MONGO_CONTAINER" 2>/dev/null | awk '{print $1}')"
      if [ -z "$net" ]; then
        echo "[错误] 无法确定 $MONGO_CONTAINER 所在网络。" >&2
        return 1
      fi
      # 降级路径专用连接参数：URI 主机改写（如 127.0.0.1/localhost → mongodb）；
      # 未传 URI（账号密码方式）时保持 AUTH_ARGS 直连不变。
      local tool_uri_args=()
      if [ -n "$URI" ]; then
        tool_uri_args=(--uri "$(printf '%s' "$URI" | sed -E 's#^((mongodb|mongodb\+srv)://)([^@/]*@)?[^:/?]+#\1\3mongodb#')")
      fi
      mkdir -p "$OUT/mongo_$STAMP"
      docker run --rm --network "$net" \
        -v "$OUT/mongo_$STAMP:/dump_tmp" \
        "$TOOLS_IMAGE" \
        mongodump "${tool_uri_args[@]+${tool_uri_args[@]}}" "${AUTH_ARGS[@]+${AUTH_ARGS[@]}}" --db "$DB_NAME" --out /dump_tmp || return 1
    fi
  else
    command -v mongodump >/dev/null 2>&1 || {
      echo "[错误] 未找到 mongodump。请安装 mongodb-database-tools，或使用 MODE=docker。" >&2
      return 1
    }
    mongodump "${URI_ARGS[@]+${URI_ARGS[@]}}" "${AUTH_ARGS[@]+${AUTH_ARGS[@]}}" --db "$DB_NAME" --out "$OUT/mongo_$STAMP"
  fi
}

echo "[1/3] 备份 MongoDB 数据库 $DB_NAME（模式：$MODE）..."
if ! run_mongodump; then
  echo "[错误] mongodump 执行失败。检查：MongoDB 是否运行、URI/账号密码是否正确、$MONGO_CONTAINER 容器是否存在。" >&2
  exit 1
fi

echo "[2/3] 备份用户上传文件（data/）..."
if [ "$MODE" = "docker" ]; then
  # Docker 模式：data 卷（学生网盘/作业附件/PPT 数据）通过容器内路径导出
  #（裸机模式备份的是宿主机 $PROJ_DIR/data，Docker 下该目录在 app_data 卷内，
  #  宿主机不可见，须经 docker cp 从容器 /app/data 拷出）
  if docker cp "$BACKEND_CONTAINER:/app/data" "$OUT/data_$STAMP" && \
     tar -C "$OUT" -czf "$OUT/data_$STAMP.tar.gz" "data_$STAMP" && \
     rm -rf "$OUT/data_$STAMP"; then
    echo "[信息] data 卷（$BACKEND_CONTAINER:/app/data）已导出备份。"
  else
    echo "[警告] data 卷导出失败（$BACKEND_CONTAINER 容器未运行或 /app/data 不可用），请检查容器状态。" >&2
  fi
elif [ -d "$PROJ_DIR/data" ] && [ -n "$(ls -A "$PROJ_DIR/data" 2>/dev/null)" ]; then
  tar -C "$PROJ_DIR" -czf "$OUT/data_$STAMP.tar.gz" data || echo "[警告] data/ 压缩失败" >&2
else
  echo "[信息] data/ 目录不存在或为空，跳过文件备份。"
fi

echo "[3/3] 清理 ${KEEP_DAYS} 天前的旧备份..."
find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -mtime "+${KEEP_DAYS}" -exec rm -rf {} +

echo
echo "备份完成：$OUT"
if [ -n "$URI" ]; then
  # 凭据脱敏：仅显示 URI 主机部分（去掉 userinfo 的 用户名:密码@），完整凭据不落日志
  echo "恢复：mongorestore --uri ${URI#*@} --db $DB_NAME $OUT/mongo_${STAMP}/$DB_NAME（URI 凭据已隐藏）；"
else
  echo "恢复：mongorestore --username/--password 方式（凭据经 AUTH_ARGS 传入，未打印）--db $DB_NAME $OUT/mongo_${STAMP}/$DB_NAME；"
fi
echo "      data_$STAMP.tar.gz 解压后覆盖 data/（Docker 模式见下）"
if [ "$MODE" = "docker" ]; then
  echo "      Docker 模式 data 卷恢复：解压 data_$STAMP.tar.gz 后 docker cp 回容器——"
  echo "        tar -xzf data_$STAMP.tar.gz && docker cp data_$STAMP/. $BACKEND_CONTAINER:/app/data/"
  echo "      或挂载目录覆盖（停止后端后执行，app_data 卷挂载到 /app/data）："
  echo "        先 docker volume ls 查实际卷名（默认 <项目目录名>_app_data），再执行："
  echo "        docker run --rm -v <项目目录名>_app_data:/app/data -v \"$OUT:/backup\" alpine \\"
  echo "          sh -c 'tar -xzf /backup/data_$STAMP.tar.gz -C /app/data'"
  echo "      恢复完成后重启后端服务。"
else
  echo "      data_$STAMP.tar.gz 解压覆盖到项目 data/ 目录。"
fi
