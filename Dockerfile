# V4.4.5 修复：固定基础镜像到具体 patch 版本（3.11-slim 浮动标签会随
# 上游更新漂移），保证跨月构建可复现。升级 Python 时同步更新此标签。
FROM python:3.11.13-slim

# V4.4.6：read-only 容器（sandbox）需要禁止写 __pycache__；日志即时输出便于采集
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 安装系统依赖（matplotlib 等需要；libgl1 替代已废弃的 libgl1-mesa-glx）
# tzdata（终审修复 P2）：compose 依赖 TZ=Asia/Shanghai 保证业务时区，显式安装
# 确保 slim 基础镜像自带 zoneinfo 数据（缺失时主程序虽有启动告警，但日志/限流
# 窗口键会按容器默认 UTC 走）
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# pip 镜像可通过 ARG 指定；默认用官方 PyPI
ARG PIP_INDEX_URL=https://pypi.org/simple
# 依赖缓存层：先只 COPY requirements 清单并安装依赖（独立一层），
# 再 COPY 源码——源码改动时无需重装依赖，命中 Docker 层缓存。
# requirements-linux.txt 内含 `-r requirements.txt`，两个文件同目录拷贝以保证相对引用有效。
COPY backend/requirements.txt backend/requirements-linux.txt ./
RUN pip install --no-cache-dir -r requirements-linux.txt -i ${PIP_INDEX_URL}

COPY backend ./backend
COPY frontend ./frontend
COPY "docs/屏蔽词字典(无过滤规则).txt" "./docs/屏蔽词字典(无过滤规则).txt"

# 终审十八批补充（性能）：构建期预压缩静态资源，兑现 nginx gzip_static on——
# 此前四份 nginx 模板均开启 gzip_static 而 frontend 下无任何 .gz 文件（空转），
# 每个请求都走动态 gzip 重复消耗 CPU。-k 保留原文件（gzip_static 需要
# 同名 .gz 与原文件并存）；仅压文本类资产，图片/视频/字体已压缩无收益。
# V5.0 补充：docker-compose 版将宿主 ./frontend 只读挂载（两个容器）遮蔽镜像内
# 文件——此时本步预压缩对 compose 运行无效，需按 WINDOWS_DEPLOY.md「预压缩静态
# 资源」一节在 **宿主侧**执行同款 gzip 预压缩（本步仅对未挂载 frontend 的裸 docker run 生效）。
RUN find /app/frontend -type f \
    \( -name '*.js' -o -name '*.css' -o -name '*.mjs' -o \
       -name '*.svg' -o -name '*.json' -o -name '*.html' -o -name '*.txt' \) \
    -size +512c -exec gzip -kf9 {} +

# deploy 目录通过 volume 挂载，不打包进镜像

# 以非 root 用户运行（安全加固）
# 审查 P1：必须预创建 /app/logs——镜像中不存在的路径挂载命名卷时，Docker
# 以 root:root 创建挂载点，appuser(uid 1000) 写日志失败（gunicorn 日志
# handler 打开 PermissionError → 崩溃循环或日志静默丢失）；与 /app/data、
# /app/deploy 的属主继承行为保持一致。
RUN useradd -m -u 1000 appuser \
    && mkdir -p /app/data /app/deploy /app/logs \
    && chown -R appuser:appuser /app
USER appuser

WORKDIR /app/backend
EXPOSE 8000
CMD ["gunicorn", "-c", "gunicorn_conf.py", "main:app"]
