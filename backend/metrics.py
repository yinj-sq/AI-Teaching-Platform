"""Prometheus 文本格式监控指标（无第三方依赖，信创环境安全）。

多 worker 部署时每个 worker 进程独立计数：Prometheus 按 worker 实例抓取
/api/metrics（nginx 同机部署时各 worker 端口相同、由 uvicorn/gunicorn 轮询
分发，指标为"该 worker 份额"；如需全量可逐 worker 抓取或后续接 pushgateway）。
线程安全：读写均持锁（GIL 下 += 近原子，锁用于防止读取半程状态）。

指标清单（命名遵循 Prometheus 惯例，_total 后缀为计数器、_current 为标尺）：
  - http_requests_total{path,status}         HTTP 请求计数（中间件）
  - http_latency_seconds_bucket{path}        简化为计数（如需直方图可扩展）
  - upstream_requests_total{kind}            发往上游的请求数（chat/media 共用）
  - upstream_errors_total{kind,code}         上游错误（4xx/5xx/连接异常）
  - rate_limit_rejections_total{scope}       本地限流拒绝（rpm/hourly/tpm/tpd）
  - llm_cache_hits_total / llm_cache_misses_total  LLM 响应缓存命中/未命中
  - sandbox_executions_total                 沙箱执行次数
  - ws_connections_current                   当前协作 WebSocket 连接数
  - tasks_submitted_total / tasks_done_total / tasks_cancelled_total  后台任务
"""

import logging
import threading
import time

_lock = threading.Lock()
_counters: dict[str, int] = {}
_gauges: dict[str, int] = {}
# 计数器序列数上限（终审修复）：标签组合基数必须有限——旧版路径标签对
# 未命中前缀的路径按完整路径生成，任意 404 路径批量请求可无限增殖序列，
# 撑爆内存并拖垮 /api/metrics 渲染。超上限后丢弃新序列，既有序列继续计数。
_MAX_COUNTER_SERIES = 500
# 序列丢弃告警限频（修复 P2）：此前丢弃完全静默，管理员对"某些指标不涨"
# 无感知；丢弃时打一次 WARNING，但每 5 分钟最多一条，防异常流量刷屏日志。
_DROP_WARN_INTERVAL = 300
_drop_warned_at = 0.0
logger = logging.getLogger(__name__)

_HELP = {
    "http_requests_total": "HTTP 请求总数（按路径前缀与状态类）",
    "upstream_requests_total": "发往上游聚合平台的请求总数",
    "upstream_errors_total": "上游请求失败数（4xx/5xx/连接异常）",
    "rate_limit_rejections_total": "本地限流拒绝数（防滥用）",
    "llm_cache_hits_total": "LLM 响应缓存命中数",
    "llm_cache_misses_total": "LLM 响应缓存未命中数",
    "sandbox_executions_total": "沙箱代码执行次数",
    "ws_connections_current": "当前协作 WebSocket 连接数",
    "tasks_submitted_total": "后台任务提交总数",
    "tasks_done_total": "后台任务完成总数",
    "tasks_cancelled_total": "后台任务取消总数",
}


def _key(name: str, labels: dict | None) -> str:
    if not labels:
        return name
    # 审查 P2：标签值必须转义（原 _escape 已定义但未调用）——path 含引号/
    # 反斜杠时输出非法 Prometheus 文本，抓取端解析失败导致全部指标失效
    parts = ",".join(f'{_escape(k)}="{_escape(v)}"' for k, v in sorted(labels.items()))
    return f"{name}{{{parts}}}"


def inc(name: str, labels: dict | None = None, value: int = 1) -> None:
    """计数器 +1（幂等安全，任何调用点异常不影响业务）。"""
    try:
        k = _key(name, labels)
        with _lock:
            if k not in _counters and len(_counters) >= _MAX_COUNTER_SERIES:
                # 序列数超上限：丢弃新序列（防任意路径批量请求增殖指标）。
                # 修复（P2）：丢弃时告警（限频 5 分钟一条）——原实现完全静默，
                # 被丢弃的序列（如异常路径）在 Prometheus 里"消失"难排查
                global _drop_warned_at
                if time.time() - _drop_warned_at > _DROP_WARN_INTERVAL:
                    _drop_warned_at = time.time()
                    logger.warning("指标序列数已达上限 %d，新序列被丢弃：%s",
                                   _MAX_COUNTER_SERIES, k)
                return
            _counters[k] = _counters.get(k, 0) + value
    except Exception:
        pass


def gauge(name: str, labels: dict | None, value: int) -> None:
    """标尺设置绝对值（如在线连接数）。"""
    try:
        k = _key(name, labels)
        with _lock:
            _gauges[k] = value
    except Exception:
        pass


def _escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"')


def render() -> str:
    """渲染 Prometheus 文本格式（text/plain; version=0.0.4）。"""
    lines: list[str] = []
    with _lock:
        for name, help_txt in _HELP.items():
            lines.append(f"# HELP {name} {help_txt}")
            lines.append(f"# TYPE {name} counter" if name.endswith("_total") else f"# TYPE {name} gauge")
        for k, v in sorted(_counters.items()):
            lines.append(f"{k} {v}")
        for k, v in sorted(_gauges.items()):
            lines.append(f"{k} {v}")
    return "\n".join(lines) + "\n"
