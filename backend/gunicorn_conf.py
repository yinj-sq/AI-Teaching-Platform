"""Gunicorn 生产环境配置（Uvicorn Worker）。

重要：协作功能使用内存状态（房间/在线列表/WebSocket），多 worker 下
内存不共享会导致协作失效。启用学生协作时必须使用单 worker（COLLAB_MODE=single 默认）；
关闭协作后可使用 COLLAB_MODE=multi + 多 worker（默认 4）。
可通过 WEB_CONCURRENCY 或 WORKERS 环境变量覆盖 worker 数。

修复：原 `worker_timeout = 600` 不是 gunicorn 有效配置键（有效键为 timeout），
且默认值 COLLAB_MODE=single 使默认部署仅 1 worker——注释与实现已对齐。
"""
import logging
import logging.handlers
import os
import pathlib
import re
import sys

# 绑定地址
bind = "0.0.0.0:8000"

# Worker 配置：每个 worker 运行独立 ASGI 事件循环
worker_class = "uvicorn.workers.UvicornWorker"

# 协作功能依赖内存状态，启用协作时必须单 worker（默认）。
# 通过 WEB_CONCURRENCY / WORKERS 环境变量或 deploy/.env 覆盖 worker 数。
# 终审五批（P3）：COLLAB_MODE 空串显式回落 single——此前空值落入 multi 分支
# 4 workers，而 config.py/settings 默认 single，两处语义分歧且无告警（协作
# 内存态会被多 worker 破坏）。
# 终审七批（P1）：worker 数判定统一到 utils.deployment_worker_count()——原实现
# 只读 os.environ，而 setup.sh 直接 exec gunicorn（从不导出 deploy/.env），
# .env 里的 COLLAB_MODE=multi + WEB_CONCURRENCY=4 不会进入环境变量，于是
# setup.sh 注释承诺的"改 .env 调 worker"路径恒得 1 worker。统一函数
# 环境变量优先、.env 文件兜底，与 cache/proxy_common 的均摊口径同源。
# gunicorn 加载配置文件时 backend 目录尚未进 sys.path（cwd 由后续 chdir 插入），
# 故此处显式补齐后再导入；导入失败时回落到原就地判定，不影响启动。
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
try:
    from utils import (_env_or_dotenv as _deploy_env,
                       deployment_worker_count as _deploy_workers,
                       reset_deployment_cache as _reset_deploy_cache)
except ImportError:  # 异常环境（utils 不可导入）：退回纯环境变量判定
    def _deploy_env(name):
        return (os.environ.get(name) or "").strip()

    def _reset_deploy_cache():
        return None

    def _deploy_workers():
        if (os.environ.get("COLLAB_MODE") or "single").strip().lower() == "single":
            return 1
        _req = os.environ.get("WEB_CONCURRENCY") or os.environ.get("WORKERS")
        if _req:
            try:
                return max(1, min(int(_req), 16))
            except ValueError:
                return 4
        return 4

_collab_mode = (_deploy_env("COLLAB_MODE") or "single").strip().lower()
# 判定前清一次进程级缓存：本文件在 gunicorn master 的配置加载阶段执行，
# 必须读当前环境的真值（缓存只为业务热路径服务，此处按需失效即可）。
_reset_deploy_cache()
workers = _deploy_workers()

# 每个 worker 最大请求数（防止内存泄漏）
# 终审四批（P1）：COLLAB_MODE=single 时禁用（0）——单 worker 承载协作房间/
# 在线表/进行中的 AI 流式响应等内存态，5000 请求后 gunicorn 强制重启会把整班
# 协作房间全部清空并掐断进行中的流式请求（40 人教室 1-3 小时即可达 5000）；
# multi 模式下协作状态在 Redis（Redis 缓存/多 worker 协作），worker 重启仅影响
# 进行中的请求，保留 5000+jitter 作为内存泄漏兜底。
if _collab_mode == "single":
    max_requests = 0
    max_requests_jitter = 0
else:
    max_requests = 5000
    max_requests_jitter = 500


def _env_int(name: str, default: int) -> int:
    """读取整型部署变量（环境变量优先，deploy/.env 兜底）。

    终审七批（P1）：原实现只读 os.environ——setup.sh / systemd 未显式声明
    Environment 时，deploy/.env 里调大的 UPSTREAM_TIMEOUT 读不到，gunicorn
    仍按默认 330s 杀 worker，管理员配置的 900s 长 AI 请求在 330s 被掐断
    （与本文件"gunicorn 超时恒大于上游超时"的设计声明相悖）。
    """
    try:
        raw = _deploy_env(name)
        return int(raw) if raw else int(default)
    except (TypeError, ValueError):
        return default


# UvicornWorker 的 timeout 是 worker 心跳失联阈值，不是单请求总时长。
# 保留现有 UPSTREAM_TIMEOUT + 30（封顶 900）计算，nginx 代理读空闲超时为 930s。
# 活跃 SSE/WS 可持续超过此时间；上游 httpx 的读取超时也按网络读取阶段计算。
timeout = max(30, min(_env_int("UPSTREAM_TIMEOUT", 300) + 30, 900))
graceful_timeout = 30
keepalive = 5

# 日志轮转（修复：Windows NSSM 部署下 stderr.log 无限增长撑爆磁盘）。
# gunicorn access/error 日志写入 logs/ 下 RotatingFileHandler（5MB × 5 备份），
# 同时保留 console 输出（Docker 场景由容器收集 stdout/stderr 管理轮转）。
# 应用自身日志（WARNING 级别起）仍走 stderr，量小，NSSM 下可定期清理。
# LOG_DIR 空值回落默认目录；Path("") 会误写工作目录（容器内 /app/backend），
# 日志不进入 /app/logs 持久卷；若工作目录只读，则日志初始化还会失败。
_log_dir = pathlib.Path(os.environ.get("LOG_DIR", "").strip()
                        or pathlib.Path(__file__).resolve().parent.parent / "logs")
_log_dir.mkdir(parents=True, exist_ok=True)


class _AccessQuerySanitizeFilter(logging.Filter):
    """access 日志脱敏过滤器：剥离 URL query string。

    修复（P2）：/ws/collab?token=... 的握手票等敏感参数随 access 日志明文落盘
    （握手票 60 秒内可重放）；nginx 层已用 safe 日志脱敏，直连 gunicorn/uvicorn
    时由本过滤器兜底。兼容两种消息形态：
    - uvicorn 风格：record.args 含 (client_addr, method, full_path, http_version,
      status_code)，改写 args[2]（full_path）；
    - gunicorn 风格：消息已完全格式化（args 为空），改写 record.msg。
    仅剥离 query，保留 path / 状态码等排障信息。
    """

    _QS_RE = re.compile(r"\?[^\s\"']*")

    def filter(self, record):
        try:
            if isinstance(record.args, (tuple, list)) and len(record.args) >= 3:
                full_path = record.args[2]
                if isinstance(full_path, str) and "?" in full_path:
                    _args = list(record.args)
                    _args[2] = self._QS_RE.sub("", full_path)
                    record.args = tuple(_args)
            else:
                msg = record.getMessage()
                if "?" in msg:
                    record.msg = self._QS_RE.sub("", msg)
                    record.args = ()
        except Exception:
            pass  # 脱敏失败不阻断日志输出
        return True


logconfig_dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "strip_access_query": {"()": _AccessQuerySanitizeFilter},
    },
    "formatters": {
        "default": {"format": "%(asctime)s [%(process)d] %(levelname)s %(name)s: %(message)s"},
        "access": {"format": "%(asctime)s [%(process)d] %(levelname)s %(name)s: %(message)s"},
    },
    "handlers": {
        "error_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(_log_dir / "app.log"),
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 5,
            "encoding": "utf-8",
            "formatter": "default",
        },
        "access_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(_log_dir / "access.log"),
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 5,
            "encoding": "utf-8",
            "formatter": "access",
        },
        "console": {"class": "logging.StreamHandler", "formatter": "default"},
    },
    "loggers": {
        "gunicorn.error": {"handlers": ["error_file", "console"], "level": "INFO", "propagate": False},
        "gunicorn.access": {"handlers": ["access_file"], "level": "INFO", "propagate": False,
                            "filters": ["strip_access_query"]},
    },
}
accesslog = "-"
errorlog = "-"
loglevel = "info"

# 进程命名
proc_name = "ai-teaching-platform"
