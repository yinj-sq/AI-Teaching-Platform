"""核心代理：/v1/chat/completions（OpenAI 兼容，支持流式）。

关键安全设计：
- API Key 鉴权 + 学生/班级状态检查 + 模型授权校验
- 主 API Key 不暴露给前端，请求体被改写转发
- 单学生最多 3 并发请求（asyncio.Semaphore）
- 记录对话内容与 IP 地址
- 屏蔽词过滤：基于默认屏蔽词字典（docs/ 下）对用户输入进行安全检查
"""
import asyncio
import hashlib
import heapq
import ipaddress
import json
import logging
import random
import socket
import ssl
import threading
import time as _time_module
from datetime import datetime, timedelta
from urllib.parse import urlparse

import httpx
from bson import ObjectId
from pymongo import ReturnDocument, errors as _pymongo_errors
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from pathlib import Path as _Path
from config import settings, upstream_api_key
from database import get_db
from models import to_dict

# ── 兼容性 SSL 上下文 ──
# Python 3.13 在 Windows 上默认使用更严格的 TLS 设置，部分上游 AI 服务
# 可能使用较旧的 TLS 版本或非标准证书链，导致 SSLV3_ALERT_HANDSHAKE_FAILURE。
# 创建兼容性 SSL 上下文：禁用主机名验证严格模式，允许旧版 TLS 协商。
def _create_compat_ssl_context() -> ssl.SSLContext:
    """创建上游 TLS 上下文。

    默认校验证书和主机名；仅在显式设置 UPSTREAM_TLS_VERIFY=0 时进入兼容模式。
    """
    ctx = ssl.create_default_context()
    if int(getattr(settings, "UPSTREAM_TLS_VERIFY", 1)):
        return ctx
    logger.warning("UPSTREAM_TLS_VERIFY=0，已关闭上游 TLS 证书校验，仅应临时用于兼容旧服务")
    # 关闭严格的主机名检查（上游 AI 服务可能使用 IP 或非标准证书）
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # 允许更广泛的密码套件，兼容旧版服务
    ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    return ctx

# ── SSL 可重试异常集合 ──
_SSL_RETRYABLE_ERRORS = (
    ssl.SSLError,
    ssl.SSLEOFError,
    ssl.SSLCertVerificationError,
)
# httpx/httpcore 封装的 SSL 异常类型（动态检测，避免硬依赖）
try:
    import httpcore
    _SSL_RETRYABLE_ERRORS = _SSL_RETRYABLE_ERRORS + (httpcore.ConnectError,)
except ImportError:
    pass

def _is_ssl_retryable(exc: Exception) -> bool:
    """判断异常是否为 SSL 握手相关错误，此类错误通常可重试。"""
    if isinstance(exc, _SSL_RETRYABLE_ERRORS):
        return True
    msg = str(exc).lower()
    return any(kw in msg for kw in ("ssl", "sslv3", "handshake", "tls", "certificate"))


# ── 全局 httpx 连接池：复用 TCP 连接和 TLS 会话，避免每次请求重新握手 ──
# 按 timeout 分组管理客户端，不同超时需求的模型使用各自的连接池
# httpx 内部按 (host, port) 维护独立连接，不同 API URL 的模型互不干扰
# API Key 在请求头中传递，不影响连接复用
_shared_clients: dict[float, httpx.AsyncClient] = {}
# 终审修复（P2）：并发首个请求时多个协程可能同时检测到客户端缺失并各自创建，
# 仅最后一个写入 _shared_clients，其余孤儿客户端连接池永不关闭（fd 缓慢泄漏）。
# 创建改为线程锁双重检查（创建过程无 await 点，threading.Lock 足够；调用方
# 均为同步调用，锁不改变函数签名）。
_shared_clients_lock = threading.Lock()

def _get_shared_client(timeout: float = 300.0) -> httpx.AsyncClient:
    client = _shared_clients.get(timeout)
    if client is None or client.is_closed:
        with _shared_clients_lock:
            client = _shared_clients.get(timeout)
            if client is None or client.is_closed:
                client = httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout, connect=10.0),
                    limits=httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=120),
                    verify=_create_compat_ssl_context(),
                    # 终审二十一批：统一 UA——Cloudflare 托管的中转站按 UA 黑名单
                    # 拦截 python-httpx 默认标识（403 error code 1010，实测事故）
                    headers={"User-Agent": UPSTREAM_USER_AGENT},
                )
                _shared_clients[timeout] = client
    return client
from services.token_counter import calc_cost
from metrics import inc as _metrics_inc
from utils import (resolve_chat_url, safe_filename, utcnow, get_client_ip, UPSTREAM_USER_AGENT,
                   client_profile_headers, parse_extra_headers,
                   # V5.3：端点/协议识别与 anthropic-beta 合并（单一数据源在 utils）
                   VERSION_PREFIXES, detect_endpoint_protocol, effective_chat_protocol,
                   merge_anthropic_beta)
from cache import TTLCache

# ── 认证结果缓存：同一 API Key 短时间内复用，避免每次请求查 3 次 DB ──
_auth_cache = TTLCache(ttl=5, name="auth")  # 5 秒缓存（安全与性能平衡）


logger = logging.getLogger("proxy")


async def shutdown_shared_clients():
    """关闭所有共享 httpx 客户端，释放连接池（由 main.py lifespan 调用）。"""
    for _timeout, _client in list(_shared_clients.items()):
        if not _client.is_closed:
            await _client.aclose()
    _shared_clients.clear()
    logger.info("所有共享 httpx 客户端已关闭")
MAX_PROXY_DOWNLOAD_BYTES = 200 * 1024 * 1024
# MongoDB BSON 文档上限 16MB，预留余量确保 conversation_log 能成功写入
MAX_CONVERSATION_LOG_BYTES = 14 * 1024 * 1024  # 14MB，安全低于 16MB 限制

# ── 生成媒体自动清理配置 ──
# 网盘默认配额仅 50MB，生成文件数量必须严格控制。
# 每个类别目录最多保留的文件数，超出时自动删除最旧文件。
MAX_GENERATED_FILES_PER_CATEGORY = {
    "generated_images": 5,
    "generated_audio": 5,
}
# 生成媒体文件最大保留时长（小时），超过此时间的文件自动清理。
GENERATED_MEDIA_MAX_AGE_HOURS = 2


def _is_forbidden_ip(ip: str) -> bool:
    # V6.3 安全审查：仅允许全球可路由公网地址；is_private 不覆盖 100.64.0.0/10
    # （运营商级 NAT，含阿里云元数据 100.100.100.200）等特殊网段，改为
    # not is_global 兜底并显式拒绝 CGNAT。
    addr = ipaddress.ip_address(str(ip).split("%")[0])
    if not addr.is_global:
        return True
    if addr.version == 4 and addr in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return False


# 终审十八批（P2）：上游 URL 的 DNS 解析缓存（host → (monotonic, ips)），
# TTL 60s——避免 custom_api_url 模型每请求在事件循环上同步 getaddrinfo。
_UPSTREAM_DNS_CACHE: dict = {}


def _validate_upstream_url(raw_url: str) -> str:
    """校验模型/上游 API 地址（防 SSRF：本机回环与云元数据不可达）。

    与 _validate_public_http_url 不同：允许内网私有地址（10.x / 192.168.x /
    172.16-31.x）——学校内网部署的聚合平台是合法场景；仅拒绝：
    - 回环地址（127.x、::1、localhost 主机名）：防访问本机未授权服务（MongoDB/Redis/本地 HTTP）
    - 链路本地 169.254.x.x（含云元数据 169.254.169.254）：防窃取云凭据
    - 多播/保留/未指定地址
    V5.3：scheme 白名单放行 wss/https（讯飞语音 WebSocket 端点），判定逻辑不变。
    """
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https", "wss"}:
        raise HTTPException(400, "仅支持 http/https/wss 协议的 URL")
    if not parsed.hostname:
        raise HTTPException(400, "URL 缺少主机名")
    host = parsed.hostname.strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise HTTPException(400, "不允许访问本机地址")
    import socket as _socket
    try:
        # 主机名形如 IP 时直接判定；否则 DNS 解析后判定解析结果
        ipaddress.ip_address(host)
        _ips = [host]
    except ValueError:
        # 终审十八批（P2）：60s host 级解析缓存——本函数在 chat/媒体生成
        # 每请求路径上被同步调用（custom_api_url 模型），上游域名 DNS 抖动时
        # 全体该模型请求在事件循环上逐个卡顿。URL 由管理员配置（非学生可控），
        # 短 TTL 缓存的 rebinding 风险可忽略；解析异常不缓存，故障即时暴露。
        _now = _time_module.monotonic()
        _cached = _UPSTREAM_DNS_CACHE.get(host)
        if _cached is not None and (_now - _cached[0]) < 60.0:
            _ips = _cached[1]
        else:
            try:
                # V5.3 审查修复（P2）：非法端口（http://host:abc）抛 ValueError
                # 原样冒成 500——转为 400，与 URL 校验口径一致
                try:
                    port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
                except ValueError:
                    raise HTTPException(400, "URL 端口格式非法")
                _infos = _socket.getaddrinfo(host, port, type=_socket.SOCK_STREAM)
                _ips = list({info[4][0] for info in _infos})
            except _socket.gaierror:
                raise HTTPException(400, "URL 主机名无法解析")
            if not _ips:
                raise HTTPException(400, "URL 主机名无法解析")
            if len(_UPSTREAM_DNS_CACHE) > 256:  # 防管理员频繁改域名导致无界增长
                _UPSTREAM_DNS_CACHE.clear()
            _UPSTREAM_DNS_CACHE[host] = (_now, _ips)
    for ip in _ips:
        try:
            a = ipaddress.ip_address(ip.split("%")[0])  # 去 IPv6 zone id
        except ValueError:
            continue
        if (a.is_loopback or a.is_link_local or a.is_multicast or a.is_reserved
                or a.is_unspecified or (a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10"))):
            raise HTTPException(400, "不允许访问本机/链路本地/云元数据地址")
    return raw_url


def _validate_and_pin_public_http_url(raw_url: str) -> tuple[str, str]:
    """验证 URL 仅指向公网地址（防 SSRF），返回 (url, pin_ip) 供固定 IP 直连。

    V4.4.6 修复 DNS rebinding 残余窗口：攻击者控制的域名可在"校验时解析公网 IP、
    连接时解析内网 IP"之间切换，校验通过后 httpx 重新解析域名仍可能命中内网服务。
    本函数在校验通过后返回解析到的公网 IP——调用方必须把 URL 主机改写为该 IP 直连，
    同时保留原 Host 头与 TLS SNI（httpx extensions["sni_hostname"]），连接阶段不再
    解析域名，rebinding 窗口关闭。重定向跳转仍逐跳调用本函数重新校验+固定。
    终审十八批（P1）：本函数含阻塞 DNS 解析（getaddrinfo 无超时语义，系统解析器
    慢时可卡数十秒），异步路由必须经 asyncio.to_thread 调用本函数——原实现的
    "线程池 + future.result(timeout=10)" 是伪异步：result(timeout) 在事件循环线程上
    阻塞等待，超时后 with 退出触发 shutdown(wait=True) 还要 join 到解析真正返回，
    阻塞反而被放大（学生可用慢响应权威 DNS 冻结 worker 数十秒/次）。下沉到工作
    线程后事件循环不再受阻；卡住的解析占用的线程由 asyncio 默认执行器上限约束。
    """
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"}:
        raise HTTPException(400, "仅支持 http/https 协议的 URL")
    if not parsed.hostname:
        raise HTTPException(400, "URL 缺少主机名")
    # 端口黑名单：拒绝常见内网服务端口，降低 DNS rebinding 命中内网服务的可能性
    _FORBIDDEN_PORTS = {
        22, 23, 25, 110, 143, 389, 636, 989, 990, 1080,            # SSH/Telnet/SMTP/POP3/IMAP/LDAP/FTP
        1433, 1521, 2049, 2375, 2376, 3306, 3389,                   # MSSQL/Oracle/NFS/Docker/MYSQL/RDP
        5432, 5900, 5984, 6379, 7001, 9000, 9042, 9090,             # PG/VNC/CouchDB/Redis/WebLogic/PHP-FPM/Cassandra
        9200, 9300, 11211, 15672, 27017, 27018, 50070,             # ES/Memcached/RabbitMQ/MongoDB/Hadoop
    }
    try:
        _url_port = parsed.port
    except ValueError:
        raise HTTPException(400, "URL 端口格式非法")
    if _url_port and _url_port in _FORBIDDEN_PORTS:
        raise HTTPException(400, "不允许访问该端口")
    host = parsed.hostname.strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise HTTPException(400, "不允许访问本机地址")
    # Pre-DNS: reject private IP patterns in hostname via regex
    import re as _re
    if _re.match(r'^(\d{1,3}\.){3}\d{1,3}$', host):
        if _is_forbidden_ip(host):
            raise HTTPException(400, "不允许访问内网或保留地址")
        pin_ip = host
    else:
        try:
            if _is_forbidden_ip(host):
                raise HTTPException(400, "不允许访问内网或保留地址")
            pin_ip = host  # IPv6 字面量（含 %zone 时由 _is_forbidden_ip 处理）
        except ValueError:
            try:
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except socket.gaierror:
                raise HTTPException(400, "URL 主机名无法解析")
            for info in infos:
                if _is_forbidden_ip(info[4][0]):
                    raise HTTPException(400, "不允许访问解析到内网或保留地址的 URL")
            pin_ip = infos[0][4][0]
    return raw_url, pin_ip


def _validate_public_http_url(raw_url: str) -> str:
    """（兼容入口）验证 URL 仅指向公网地址（防 SSRF），返回原 URL。

    新代码请使用 _validate_and_pin_public_http_url 并以固定 IP 直连
    （封堵 DNS rebinding 首跳窗口），本入口仅保留兼容。
    """
    return _validate_and_pin_public_http_url(raw_url)[0]

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    # Starlette's GZipMiddleware skips responses that already declare
    # Content-Encoding. SSE should not be gzip-buffered.
    "Content-Encoding": "identity",
}


def _sse_response(generator) -> StreamingResponse:
    return StreamingResponse(generator, media_type="text/event-stream", headers=SSE_HEADERS)


def _make_llm_cache_key(student_id, model_id: str, messages: list, params: dict | None = None) -> str:
    """生成 LLM 响应缓存 key：基于 student + model + messages + 采样参数的 MD5 哈希。

    修复 1（V4.3）：原 key 不含学生维度，相同 prompt 会在不同学生之间串缓存
    （学生 A 含个人信息的提问可能被学生 B 命中拿到回复内容，构成跨学生泄露）。
    修复 2（V4.4.6 P1）：key 不含 temperature/max_tokens/top_p 等采样参数——
    相同 prompt 不同参数的请求命中同一缓存，返回上次（可能被 max_tokens 截断）
    的结果。调用方须传入影响输出的采样参数子集。
    """
    raw = json.dumps(
        {"sid": str(student_id), "model": model_id, "messages": messages, "params": params or {}},
        sort_keys=True, ensure_ascii=False,
    )
    return f"llm:{hashlib.md5(raw.encode()).hexdigest()}"

_rate_config_cache: dict = {}
_rate_config_ts: float = 0.0
# 终审修复（P2-12）：缓存 TTL 从 3s 放宽到 15s——限流/缓存配置变更频率极低，
# 3s 的紧 TTL 使每次请求都可能赶上过期窗口触发 DB 查询；15s 把查询频率降到
# 每 worker 每 15s 至多一次，配合调用方 await asyncio.to_thread 不再阻塞事件循环。
_RATE_CONFIG_TTL: float = 15.0
_rate_config_lock = threading.Lock()

def _parse_rate_value(val, default):
    """将配置值转换为 int/float（限流比较用），解析失败回落默认值。

    终审五批（P3）：缓存命中路径此前直接 int(val)/float(val)——DB 中限流值
    被非管理界面改为非数字（管理 UI 经 pydantic 422 拦截，仅直改库可达）时
    每次限流检查抛 ValueError → 500；解析失败回落默认值，不影响服务。
    """
    try:
        if isinstance(default, int):
            return int(val)
        if isinstance(default, float):
            return float(val)
        return val
    except (TypeError, ValueError):
        return default


def _get_rate_config(key: str, default):
    """从 MongoDB 读取限流配置（15秒缓存），确保多 worker 进程一致。
    优先级：MongoDB system_config > settings 对象 > 默认值。
    线程安全：双重检查锁，避免缓存击穿时所有线程同时打 DB。

    终审修复（P2-12）：本函数为同步实现（含缓存过期时的 DB find_one），
    在异步路由/异步辅助函数中必须经 await asyncio.to_thread(_get_rate_config, ...)
    调用——直接调用会在事件循环上执行阻塞查询、冻结全部请求。"""
    global _rate_config_cache, _rate_config_ts
    now = _time_module.time()
    # 第一阶段：快速路径，无锁读（缓存命中的常见情形）
    if now - _rate_config_ts <= _RATE_CONFIG_TTL and key in _rate_config_cache:
        return _parse_rate_value(_rate_config_cache[key], default)
    # 第二阶段：需要刷新缓存时加锁
    with _rate_config_lock:
        # 双重检查：其它线程可能刚刚刷新过
        if _time_module.time() - _rate_config_ts <= _RATE_CONFIG_TTL:
            if key in _rate_config_cache:
                return _parse_rate_value(_rate_config_cache[key], default)
        try:
            from database import get_db as _get_db_sync
            db = _get_db_sync()
            doc = db["system_config"].find_one({"_id": "rate_limits"})
            if doc:
                _rate_config_cache = doc.get("values", {})
            else:
                _rate_config_cache = {}
        except Exception:
            _rate_config_cache = {}
        _rate_config_ts = _time_module.time()
    if key in _rate_config_cache:
        return _parse_rate_value(_rate_config_cache[key], default)
    env_key = {
        "max_rpm": "MAX_RPM",
        "max_student_concurrent": "MAX_STUDENT_CONCURRENT",
        "max_student_hourly": "MAX_STUDENT_HOURLY",
        "upstream_timeout": "UPSTREAM_TIMEOUT",
        "max_upstream_concurrent": "MAX_UPSTREAM_CONCURRENT",
        "upstream_qps": "UPSTREAM_QPS",
        "max_upstream_tpm": "MAX_UPSTREAM_TPM",
        "max_upstream_tpd": "MAX_UPSTREAM_TPD",
        "llm_cache_enabled": "LLM_CACHE_ENABLED",
    }.get(key)
    if env_key:
        return getattr(settings, env_key, default)
    return default

_student_sem: dict[str, tuple[int, asyncio.Semaphore, float]] = {}  # (limit, sem, last_used)
_student_sem_lock = threading.Lock()
# V4.4.4（L-3）：条目只增不删——学生基数长期增长（含停用/删除账号）时
# 内存持续膨胀。带最后使用时间戳，条目超限时惰性回收空闲条目。
_STUDENT_SEM_MAX_ENTRIES = 2000
_STUDENT_SEM_IDLE_SECONDS = 1800


async def _get_student_sem(student_id) -> asyncio.Semaphore:
    """获取（或惰性创建）学生级并发信号量。

    注意：此信号量是进程内附加保护层，真正的跨 worker 学生限流由
    _check_rate_limit() 通过 MongoDB rate_limits 集合实现（每分钟/每小时）。
    多 worker 下每个 worker 独立计数，总体学生并发数偏高属可接受范围，
    因为 MongoDB 层的速率限制会阻止真正的滥用。

    终审修复（P2-12）：异步化——配置读取经 asyncio.to_thread 移出事件循环。
    """
    limit = await asyncio.to_thread(_get_rate_config, "max_student_concurrent", 3)
    now = _time_module.time()
    with _student_sem_lock:
        entry = _student_sem.get(student_id)
        if entry is not None and entry[0] == limit:
            _student_sem[student_id] = (limit, entry[1], now)  # 刷新最后使用时间
            return entry[1]
        # 惰性回收：条目超限时清理空闲（超 30 分钟未用）条目
        if len(_student_sem) > _STUDENT_SEM_MAX_ENTRIES:
            for k in [k for k, (_, _, ts) in _student_sem.items()
                      if now - ts > _STUDENT_SEM_IDLE_SECONDS]:
                _student_sem.pop(k, None)
            if len(_student_sem) > _STUDENT_SEM_MAX_ENTRIES:
                _student_sem.clear()  # 全新鲜条目仍超限：整体清空兜底
        sem = asyncio.Semaphore(limit)
        _student_sem[student_id] = (limit, sem, now)
        return sem


# 全局上游并发控制：防止打爆聚合平台，由 MAX_UPSTREAM_CONCURRENT 配置
# 多 worker 部署下使用 MongoDB 原子计数器（跨 worker 共享并发槽位）
_upstream_sem: asyncio.Semaphore = None
_upstream_sem_limit: int | None = None
_upstream_sem_lock = threading.Lock()
_USE_MONGO_SEM = True  # 默认启用 MongoDB 分布式信号量，避免多 worker 各开 full 并发


async def _get_upstream_sem() -> asyncio.Semaphore:
    """获取上游并发信号量（多 worker 下每个 worker 均分总限额，避免超标）。

    纯内存模式下，4 worker 各自独立 Semaphore(20) → 实际可达 80 并发。
    修正：均分 ceil(limit/worker_count)，保守不出界。

    终审修复（P2-12）：异步化——配置读取经 asyncio.to_thread 移出事件循环。
    """
    global _upstream_sem, _upstream_sem_limit
    limit = await asyncio.to_thread(_get_rate_config, "max_upstream_concurrent", 20)
    per_worker = max(1, (limit + _worker_count() - 1) // _worker_count())
    if _upstream_sem is not None and _upstream_sem_limit == per_worker:
        return _upstream_sem
    with _upstream_sem_lock:
        if _upstream_sem is None or _upstream_sem_limit != per_worker:
            _upstream_sem = asyncio.Semaphore(per_worker)
            _upstream_sem_limit = per_worker
        return _upstream_sem

# ========== 请求排队系统（每票一个 Event，可靠通知）==========
_next_ticket: int = 0
_ticket_lock = asyncio.Lock()
_ticket_events: dict[int, asyncio.Event] = {}  # ticket → 就绪信号
_ticket_sems: dict[int, asyncio.Semaphore] = {}  # ticket → 已获取的上游sem
# 修复 H1：客户端断连（排队中被取消）时，_collect_ticket 永不执行导致
# 上游并发槽位永久泄漏。新增取消标记与分配时间戳，配合 queue_processor
# 的复查与清扫机制回收死 ticket。
_ticket_cancelled: dict[int, bool] = {}  # ticket → 请求已取消
_ticket_served_at: dict[int, float] = {}  # ticket → sem 分配时间（清扫用）
# 终审修复（P2）：待服务票号最小堆——queue_processor 原每轮对全部
# _ticket_events 做 sorted（O(n log n)），高并发排队下每轮扫描整表；
# 改最小堆取顶 O(log n)。已被 collect/清扫/取消移除的票号在堆中残留，
# 由 queue_processor 取顶时惰性弹出（_ticket_events 中不存在即跳过）。
_ticket_pending_heap: list[int] = []

class _TokenBucket:
    """令牌桶：严格控制 QPS 上限。"""
    def __init__(self, rate: int):
        self.rate = float(rate)
        self.tokens = float(rate)
        self.last = _time_module.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self):
        while True:
            async with self._lock:
                now = _time_module.monotonic()
                self.tokens = min(self.rate, self.tokens + (now - self.last) * self.rate)
                self.last = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait = (1.0 - self.tokens) / self.rate
            await asyncio.sleep(wait)

_token_bucket = None

def _worker_count():
    """当前进程数（用于把全局并发/QPS 额度按 worker 均摊）。

    修复：与 gunicorn_conf.py 的 worker 计算逻辑对齐——
    原实现忽略 COLLAB_MODE：单 worker 部署（协作模式默认）仍按 4 计算，
    导致全局并发被压到 1/4（浪费 75% 容量）。
    终审七批（P1）：改为委托 utils.deployment_worker_count()——原实现只读
    os.environ，NSSM 部署按文档把 --workers 改成 6 但未同步设置
    WEB_CONCURRENCY 时，本函数按缺省 4 均摊，6 个 worker 各拿 1/4 额度
    → 全局并发/QPS/TPM 实际超发 50%（上游更易 429）。统一函数以环境变量
    优先、deploy/.env 兜底，并在进程内缓存（本函数在每次上游取槽位时调用）。
    """
    from utils import deployment_worker_count
    return deployment_worker_count()

async def _get_token_bucket():
    global _token_bucket
    qps = max(1, await asyncio.to_thread(_get_rate_config, "upstream_qps", 10))
    per_worker = max(1, (qps + _worker_count() - 1) // _worker_count())
    if _token_bucket is None or _token_bucket.rate != per_worker:
        _token_bucket = _TokenBucket(per_worker)
    return _token_bucket


class _TPMBucket:
    """TPM 令牌桶：按 token 数限流，防止上游 TPM 超限触发 429。
    每分钟补充 MAX_UPSTREAM_TPM 个 token 额度，请求发出前预扣估算 token 数。
    """
    def __init__(self, tpm: int):
        self.tpm = float(tpm)
        self.tokens = float(tpm)
        self.last = _time_module.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, token_count: int):
        """预扣 token_count 个额度，额度不足时等待。"""
        if self.tpm <= 0:
            return  # 0 = 不限
        if token_count > self.tpm:
            _metrics_inc("rate_limit_rejections_total", {"scope": "tpm"})
            raise HTTPException(429, f"本次请求估算 {token_count} tokens，超过每分钟上游额度 {int(self.tpm)} tokens")
        while True:
            async with self._lock:
                now = _time_module.monotonic()
                elapsed = now - self.last
                self.tokens = min(self.tpm, self.tokens + elapsed * (self.tpm / 60.0))
                self.last = now
                if self.tokens >= token_count:
                    self.tokens -= token_count
                    return
                wait = (token_count - self.tokens) / (self.tpm / 60.0)
            await asyncio.sleep(min(wait, 5.0))  # 最多等 5 秒再检查

    async def refund(self, token_count: int) -> None:
        """归还预扣的 token 额度（失败/缓存命中路径），上限为桶容量防止漂移。

        修复：预扣后若请求未真正消耗上游 TPM（上游错误、连接异常、流式中断、
        LLM 缓存命中），额度需归还，否则长期累积后请求被本地 TPM 桶错误限流。
        """
        if token_count <= 0:
            return
        async with self._lock:
            self.tokens = min(self.tpm, self.tokens + token_count)

_tpm_bucket = None

async def _get_tpm_bucket() -> _TPMBucket:
    global _tpm_bucket
    tpm = await asyncio.to_thread(_get_rate_config, "max_upstream_tpm", 0)
    if tpm > 0:
        tpm = max(1, (tpm + _worker_count() - 1) // _worker_count())
    if _tpm_bucket is None or _tpm_bucket.tpm != tpm:
        _tpm_bucket = _TPMBucket(tpm)
    return _tpm_bucket

# 正在获取上游槽位的活跃请求数（含直接等待者与排队者）。
# 修复排队系统鸡生蛋问题：原实现只统计 ticket（_ticket_events）中的排队者，
# 而 ticket 只在 pending > 1 时创建——并发超限的请求全部直接阻塞在
# sem.acquire() 上，排队系统从未真正触发（无排队公平性，也无排队位置推送）。
_active_waiters: int = 0


async def _fast_acquire_upstream() -> asyncio.Semaphore:
    """低并发快速路径：当排队人数 <= 1 时直接获取信号量+QPS令牌，跳过排队系统。
    高并发时仍走排队系统，保证公平性。"""
    global _active_waiters
    # 当前排队中的票数
    pending = sum(1 for e in _ticket_events.values() if not e.is_set())
    _active_waiters += 1
    try:
        if pending <= 1 and _active_waiters <= 1:
            # 低并发：直接获取，跳过排队
            sem = await _get_upstream_sem()
            await sem.acquire()
            try:
                await (await _get_token_bucket()).acquire()
            except Exception:
                sem.release()
                raise
            return sem
        # 高并发：走排队系统，等待 Event 被设置
        ticket = await _take_ticket()
        event = _ticket_events.get(ticket)
        if event is None:
            # 异常：ticket 未注册 event，直接获取信号量
            sem = await _get_upstream_sem()
            await sem.acquire()
            try:
                await (await _get_token_bucket()).acquire()
            except Exception:
                sem.release()
                raise
            return sem
        try:
            # 等待 queue_processor 处理我们的票号
            await event.wait()
        except asyncio.CancelledError:
            # 修复 H1：客户端断连导致协程被取消，_collect_ticket 不会执行。
            # 若 sem 已分配则立即释放，未分配则标记取消让 queue_processor 跳过。
            sem2 = _collect_ticket(ticket)
            if sem2 is not None:
                sem2.release()
            else:
                _mark_ticket_cancelled(ticket)
            raise
        upstream_sem = _collect_ticket(ticket)
        if upstream_sem is None:
            # queue_processor 未能分配信号量（异常情况），直接获取
            sem = await _get_upstream_sem()
            await sem.acquire()
            return sem
        return upstream_sem
    finally:
        _active_waiters -= 1


async def _fast_acquire_upstream_stream(ticket_callback=None):
    """流式请求的低并发快速路径。
    返回 (upstream_sem_or_None, async_generator_of_queue_sse_lines, ticket_or_None)。
    低并发时 sem 直接返回，generator 为空，ticket 为 None。
    高并发时 sem 为 None，需要等 generator 结束后用 ticket 取回 sem。"""
    global _active_waiters
    pending = sum(1 for e in _ticket_events.values() if not e.is_set())
    _active_waiters += 1
    try:
        if pending <= 1 and _active_waiters <= 1:
            sem = await _get_upstream_sem()
            await sem.acquire()
            try:
                await (await _get_token_bucket()).acquire()
            except Exception:
                sem.release()
                raise
            return sem, _empty_sse_gen(), None
        # 高并发：走排队系统
        ticket = await _take_ticket()
        return None, _wait_for_serve(ticket), ticket
    finally:
        _active_waiters -= 1


async def _empty_sse_gen():
    """空 SSE 生成器，低并发时使用。"""
    return
    yield  # 使其成为 async generator


_last_sweep_at = 0.0


def _sweep_dead_tickets() -> None:
    """清扫死 ticket（修复 H1）：
    - 已取消的票（event 未 set）：移除，避免 queue_processor 继续服务
    - 已 set 但超时（>30s）未被 collect 的票：回收其 sem（断连竞态窗口兜底）
    """
    global _last_sweep_at
    now = _time_module.monotonic()
    if now - _last_sweep_at < 30:
        return
    _last_sweep_at = now
    for t in list(_ticket_cancelled.keys()):
        ev = _ticket_events.get(t)
        if ev is None or not ev.is_set():
            # 已取消且尚未被服务：直接移除
            _ticket_events.pop(t, None)
            _ticket_cancelled.pop(t, None)
            _ticket_served_at.pop(t, None)
    for t, ev in list(_ticket_events.items()):
        if ev.is_set() and _ticket_sems.get(t) is not None:
            served = _ticket_served_at.get(t, 0)
            if served and now - served > 30:
                sem = _ticket_sems.pop(t, None)
                _ticket_events.pop(t, None)
                _ticket_cancelled.pop(t, None)
                _ticket_served_at.pop(t, None)
                if sem is not None:
                    sem.release()
                    logger.warning("queue_processor 清扫回收死 ticket %d 的上游槽位", t)


def _mark_ticket_cancelled(ticket: int) -> None:
    """标记 ticket 已取消（请求断连）。event 未 set 时直接移除条目，
    让 queue_processor 跳过该票；已 set 时留待清扫/collect 回收 sem。
    条目已不存在（已被 collect/清扫清理）时为 no-op。"""
    ev = _ticket_events.get(ticket)
    if ev is None:
        return
    if not ev.is_set():
        _ticket_events.pop(ticket, None)
        _ticket_cancelled.pop(ticket, None)
        _ticket_served_at.pop(ticket, None)
    else:
        _ticket_cancelled[ticket] = True


async def _queue_processor():
    """后台协程：按票号顺序获取 [并发槽位+QPS令牌]，设置对应 Event。"""
    while True:
        try:
            _sweep_dead_tickets()
            # 找最小未服务的票号：最小堆取顶 + 惰性弹出已服务/已取消/已清扫
            # 的残留票号（持锁操作，避免与 _take_ticket 的入堆竞争）
            async with _ticket_lock:
                next_ticket = None
                while _ticket_pending_heap:
                    t = heapq.heappop(_ticket_pending_heap)
                    ev = _ticket_events.get(t)
                    if ev is not None and not ev.is_set() and not _ticket_cancelled.get(t, False):
                        next_ticket = t
                        break
            if next_ticket is None:
                await asyncio.sleep(0.1)
                continue

            sem = await _get_upstream_sem()
            await sem.acquire()
            try:
                await (await _get_token_bucket()).acquire()
            except Exception:
                sem.release()
                raise
            # 分配后复查：请求可能已断连（取消标记），或等待期间其 finally 已
            # collect 移除条目（acquire 是 await 点，消费方协程可在此期间执行）——
            # 此时不分配槽位，避免 set 死 ticket 造成泄漏与 KeyError。
            if _ticket_cancelled.pop(next_ticket, False) or next_ticket not in _ticket_events:
                sem.release()
                _ticket_events.pop(next_ticket, None)
                _ticket_served_at.pop(next_ticket, None)
                continue
            _ticket_sems[next_ticket] = sem
            _ticket_served_at[next_ticket] = _time_module.monotonic()
            _ticket_events[next_ticket].set()
        except Exception:
            logger.exception("queue_processor 异常，1秒后重试")
            await asyncio.sleep(1)

async def _take_ticket() -> int:
    global _next_ticket
    async with _ticket_lock:
        t = _next_ticket
        _next_ticket += 1
        _ticket_events[t] = asyncio.Event()
        heapq.heappush(_ticket_pending_heap, t)
    return t

async def _wait_for_serve(ticket: int):
    """等待自己的票号就绪，期间推送 SSE 排队位置更新。"""
    event = _ticket_events.get(ticket)
    if event is None:
        return
    last_pos = -1
    while not event.is_set():
        # 计算排在前面未完成的票数（读共享 dict 不需要锁，因为只读不变结构）
        pos = sum(1 for t, e in _ticket_events.items()
                  if t < ticket and not e.is_set()) + 1
        if pos != last_pos:
            yield f"data: {json.dumps({'type': 'queue', 'position': pos})}\n\n"
            last_pos = pos
        try:
            await asyncio.wait_for(event.wait(), timeout=0.8)
        except asyncio.TimeoutError:
            pass
    yield f"data: {json.dumps({'type': 'queue', 'position': 0})}\n\n"

def _collect_ticket(ticket: int) -> asyncio.Semaphore | None:
    """取回 ticket 对应的上游槽位，同时清理（幂等，可重复调用）。"""
    sem = _ticket_sems.pop(ticket, None)
    _ticket_events.pop(ticket, None)
    _ticket_cancelled.pop(ticket, None)
    _ticket_served_at.pop(ticket, None)
    return sem
# ==============================================================


def _get_client_ip(request: Request) -> str:
    """获取客户端 IP 地址。

    修复：优先取 X-Real-IP——nginx 用 `proxy_set_header X-Real-IP $remote_addr`
    强制覆盖（客户端无法伪造）；X-Forwarded-For 由 $proxy_add_x_forwarded_for 追加，
    其首段可能被客户端自行伪造，仅作兜底。
    修复：仅当直连来源在 TRUSTED_PROXY_IPS 白名单内才采信 IP 头——直连 8000
    端口的外部客户端伪造 X-Real-IP 会被忽略（回退 socket 地址），
    限流键与用量审计的 IP 无法被绕过（原实现无条件信任，直连时可伪造）。
    """
    return get_client_ip(request)


async def _auth_student(req: Request, database) -> tuple[dict, dict]:
    auth = req.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        api_key = auth.split(" ", 1)[1].strip()
    elif req.headers.get("x-api-key"):
        # V5.1：Claude Code / Anthropic SDK 用 x-api-key 头携带密钥
        api_key = req.headers.get("x-api-key", "").strip()
    else:
        raise HTTPException(401, "缺少 Authorization Bearer 或 x-api-key")
    # ── 认证缓存：30 秒内同一 API Key 复用结果，避免每次查 3 次 DB ──
    cache_key = f"auth:{api_key}"
    cached = _auth_cache.get(cache_key)
    if cached is not None:
        return cached
    loop = asyncio.get_running_loop()
    vk = await loop.run_in_executor(None, lambda: database["virtual_keys"].find_one({"api_key": api_key}))
    if not vk:
        # 无效 key 立即清除缓存，防止后续请求命中已有的缓存
        _auth_cache.invalidate(cache_key)
        key_fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
        logger.warning("API Key 不存在：fingerprint=%s", key_fingerprint)
        raise HTTPException(401, "API Key 无效或已停用")
    if not vk.get("is_active", True):
        _auth_cache.invalidate(cache_key)
        key_fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]
        logger.warning(
            "API Key 已停用：fingerprint=%s, student_id=%s, vk_id=%s",
            key_fingerprint, vk.get("student_id"), vk.get("_id"),
        )
        raise HTTPException(401, "API Key 已停用")
    # 先找到学生，再检查状态（兼容 student_id 为字符串、ObjectId、整数的三种情况）
    raw_sid = vk["student_id"]
    sid: int | ObjectId | str = raw_sid
    if isinstance(raw_sid, str) and len(raw_sid) == 24:
        try:
            sid = ObjectId(raw_sid)
        except Exception:
            pass
    s = await loop.run_in_executor(None, lambda: database["students"].find_one({"_id": sid}))
    if not s:
        _auth_cache.invalidate(cache_key)
        logger.error("学生不存在：student_id=%s", raw_sid)
        raise HTTPException(403, "学生账号不存在")
    if not s.get("is_active", True):
        _auth_cache.invalidate(cache_key)
        logger.warning("学生账号已停用：student_id=%s, name=%s, is_active=%s",
                       vk.get("student_id"), s.get("name"), s.get("is_active"))
        raise HTTPException(403, "学生账号已停用")
    cls = await loop.run_in_executor(None, lambda: database["classes"].find_one({"_id": s["class_id"], "is_active": True}))
    if not cls:
        _auth_cache.invalidate(cache_key)
        logger.warning("班级已停用：class_id=%s, student=%s", s.get("class_id"), s.get("name"))
        raise HTTPException(403, "所在班级已停用")
    # 注入班级名称到学生文档，确保后续用量/对话日志中 class_name 不为空
    s["class_name"] = cls.get("class_name", "")
    result = to_dict(s), to_dict(vk)
    _auth_cache.set(cache_key, result)
    return result


async def _check_model(database, model_id: str) -> dict:
    from cache import model_cache
    cache_key = f"model:{model_id}"
    cached = model_cache.get(cache_key)
    if cached is not None:
        if not cached.get("is_active"):
            raise HTTPException(403, f"模型 '{model_id}' 已停用")
        return cached

    loop = asyncio.get_running_loop()
    m = await loop.run_in_executor(None, lambda: database["model_configs"].find_one({"model_id": model_id, "is_active": True}))
    if not m:
        inactive = await loop.run_in_executor(None, lambda: database["model_configs"].find_one({"model_id": model_id}))
        if inactive:
            # 缓存停用状态（短 TTL）
            model_cache.set(cache_key, {"model_id": model_id, "is_active": False})
            raise HTTPException(403, f"模型 '{model_id}' 已停用")
        raise HTTPException(403, f"模型 '{model_id}' 未授权或不存在")

    result = to_dict(m)
    model_cache.set(cache_key, result)
    return result


async def _read_body_limited(request, max_bytes: int = 2 * 1024 * 1024) -> dict:
    """读取并解析 JSON 请求体，限制大小（V4.4.6 修复 P0：请求体无大小上限时，
    登录学生可提交数百 MB JSON 打爆 worker 内存导致 DoS）。

    先按 Content-Length 快速拒绝，再流式读取计数——chunked 传输（无
    Content-Length）同样受限。2MB 覆盖聊天/图片/视频/音乐生成的全部正常
    载荷；多模态大文件走 URL/上传通道，不经过此路径。
    超限抛 413（HTTPException），由调用方统一的本地失败回滚逻辑处理。
    """
    cl = request.headers.get("content-length")
    if cl:
        try:
            if int(cl) > max_bytes:
                raise HTTPException(413, f"请求体过大（最大 {max_bytes} 字节）")
        except ValueError:
            pass
    total = 0
    chunks = []
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, f"请求体过大（最大 {max_bytes} 字节）")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "请求体不是合法的 JSON")
    if not isinstance(parsed, dict):
        raise HTTPException(400, "请求体必须是 JSON 对象")
    return parsed


async def _check_rate_limit(database, student_id, max_rpm: int | None = None, kind: str = "proxy") -> str:
    """每学生每分钟最多 MAX_RPM 次请求（基于 MongoDB 原子计数器）。
    采用"预占+确认"模式：先预占名额，请求失败时回退。在线程池中执行，不阻塞事件循环。
    返回本次预占使用的 minute_key——回滚必须按原窗口键精确回退
    （长流式请求跨分钟后按当前时刻重算会回滚到错误窗口，见 _rollback_rate_limit）。

    修复（V4.4.3+V4.4.6）：计数文档按 kind 分域——"proxy"（AI 对话/媒体生成）、
    "sandbox"（代码沙箱，utils_sandbox）、"video_poll"（视频结果轮询）。同一学生
    同一分钟三种计数互不干扰。V4.4.6 修复 S2：rate_limits 唯一索引已含 kind
    （database.py），此前索引不含 kind 导致分域设计被唯一约束架空（串桶+回滚失效）。
    max_rpm 可显式覆盖配置（如视频结果轮询使用独立更高的上限）。
    """
    now = datetime.now()
    minute_key = now.strftime("%Y%m%d%H%M")
    expires_at = utcnow() + timedelta(minutes=2)
    if max_rpm is None:
        # P2-12：配置读取移入线程池，避免事件循环阻塞
        max_rpm = await asyncio.to_thread(_get_rate_config, "max_rpm", 6)

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
            {"student_id": student_id, "minute_key": minute_key, "kind": kind},
            {"$inc": {"count": 1}, "$set": {"expires_at": expires_at}, "$setOnInsert": {"created_at": now, "kind": kind}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        ))
    except _pymongo_errors.DuplicateKeyError:
        # 唯一索引（student_id+minute_key+kind）下并发 upsert 可能抛 DuplicateKeyError：
        # 先按 kind 重试；仍无结果（遗留无 kind 旧文档）则计入现有文档
        # 终审修复（P2）：仅捕获 DuplicateKeyError——其余 DB 故障（网络抖动等）
        # 不应被当作"索引冲突"吞掉重试，避免掩盖真实错误与计数口径偏移
        result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
            {"student_id": student_id, "minute_key": minute_key, "kind": kind},
            {"$inc": {"count": 1}, "$set": {"expires_at": expires_at}},
            return_document=ReturnDocument.AFTER,
        ))
        if result is None:
            result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
                {"student_id": student_id, "minute_key": minute_key, "kind": {"$exists": False}},
                {"$inc": {"count": 1}, "$set": {"expires_at": expires_at}},
                return_document=ReturnDocument.AFTER,
            ))
    if result is None:
        result = {}
    if result.get("count", 0) > max_rpm:
        await loop.run_in_executor(None, lambda: database["rate_limits"].update_one(
            {"student_id": student_id, "minute_key": minute_key, "kind": kind},
            {"$inc": {"count": -1}},
        ))
        _metrics_inc("rate_limit_rejections_total", {"scope": "rpm", "kind": kind})
        raise HTTPException(429, f"请求过于频繁，每分钟最多 {max_rpm} 次，请稍后再试")
    return minute_key


async def _check_hourly_limit(database, student_id, kind: str = "proxy") -> str | None:
    """每学生每小时最多 MAX_STUDENT_HOURLY 次请求（0=不限）。
    采用"预占+确认"模式：先预占名额，请求失败时回退。在线程池中执行，不阻塞事件循环。
    返回本次预占使用的 hour_key（回滚按原窗口键精确回退）；未启用（0=不限）时返回 None。
    kind 语义与 _check_rate_limit 一致（V4.4.6：按 kind 分域，索引含 kind）。"""
    # P2-12：配置读取移入线程池，避免事件循环阻塞
    max_hourly = await asyncio.to_thread(_get_rate_config, "max_student_hourly", 60)
    if max_hourly <= 0:
        return None
    now = datetime.now()
    hour_key = now.strftime("%Y%m%d%H")
    expires_at = utcnow() + timedelta(hours=2)

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
            {"student_id": student_id, "hour_key": hour_key, "kind": kind},
            {"$inc": {"hourly_count": 1}, "$set": {"expires_at": expires_at}, "$setOnInsert": {"created_at": now, "kind": kind}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        ))
    except _pymongo_errors.DuplicateKeyError:
        # 唯一索引（student_id+hour_key+kind）下并发 upsert 可能抛 DuplicateKeyError：
        # 先按 kind 重试；仍无结果（遗留无 kind 旧文档）则计入现有文档
        # 终审修复（P2）：仅捕获 DuplicateKeyError（与 _check_rate_limit 对齐）
        result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
            {"student_id": student_id, "hour_key": hour_key, "kind": kind},
            {"$inc": {"hourly_count": 1}, "$set": {"expires_at": expires_at}},
            return_document=ReturnDocument.AFTER,
        ))
        if result is None:
            result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
                {"student_id": student_id, "hour_key": hour_key, "kind": {"$exists": False}},
                {"$inc": {"hourly_count": 1}, "$set": {"expires_at": expires_at}},
                return_document=ReturnDocument.AFTER,
            ))
    if result is None:
        result = {}
    if result.get("hourly_count", 0) > max_hourly:
        await loop.run_in_executor(None, lambda: database["rate_limits"].update_one(
            {"student_id": student_id, "hour_key": hour_key, "kind": kind},
            {"$inc": {"hourly_count": -1}},
        ))
        _metrics_inc("rate_limit_rejections_total", {"scope": "hourly"})
        raise HTTPException(429, f"每小时请求次数已达上限（{max_hourly}次），请稍后再试")
    return hour_key


async def _rollback_rate_limit(database, student_id, minute_key: str, kind: str = "proxy") -> None:
    """请求失败时回退每分钟计数器。

    修复：按预占时的 minute_key 精确回滚，不再用当前时刻重算——预扣发生在 T0（键 K0），
    长流式请求失败时已跨分钟（K1≠K0），按当前时刻重算会对从未预扣的 K1 做 -1，
    而 K0 的占用残留。调用方必须传入 _check_rate_limit 返回的 minute_key。
    V4.4.6：kind 与预占时一致（S2 修复后计数落点 = kind 分域文档，回滚必须同 kind）。
    """
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, lambda: database["rate_limits"].update_one(
        {"student_id": student_id, "minute_key": minute_key, "kind": kind},
        {"$inc": {"count": -1}},
    ))


async def _rollback_hourly_limit(database, student_id, hour_key: str, kind: str = "proxy") -> None:
    """请求失败时回退每小时计数器。

    修复：按预占时的 hour_key 精确回滚（跨小时场景同 _rollback_rate_limit）。
    调用方必须传入 _check_hourly_limit 返回的 hour_key；未启用（None）时 no-op。
    V4.4.6：kind 与预占时一致（回滚必须落在同 kind 分域文档上）。
    """
    if not hour_key:
        return
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, lambda: database["rate_limits"].update_one(
        {"student_id": student_id, "hour_key": hour_key, "kind": kind},
        {"$inc": {"hourly_count": -1}},
    ))


async def _check_daily_token_limit(database, estimated_tokens: int) -> str | None:
    """TPD 每日 token 上限检查（0=不限）。基于 MongoDB 原子计数器。在线程池中执行。
    返回本次预扣使用的 day_key（回滚/修正需按原窗口键操作，跨天场景同分钟键问题）；
    未启用（0=不限）时返回 None。"""
    # P2-12：配置读取移入线程池，避免事件循环阻塞
    max_tpd = await asyncio.to_thread(_get_rate_config, "max_upstream_tpd", 0)
    if max_tpd <= 0:
        return None
    now = datetime.now()
    day_key = now.strftime("%Y%m%d")
    expires_at = utcnow() + timedelta(days=2)

    loop = asyncio.get_running_loop()
    def _tpd_bump():
        return database["rate_limits"].find_one_and_update(
            {"_id": f"tpd:{day_key}"},
            {"$inc": {"token_count": estimated_tokens}, "$set": {"expires_at": expires_at},
             "$setOnInsert": {"created_at": now}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    try:
        result = await loop.run_in_executor(None, _tpd_bump)
    except _pymongo_errors.DuplicateKeyError:
        # 终审十一批（P3）：固定 _id 的并发 upsert 首次插入可撞唯一键（E11000）——
        # 原实现未捕获，全局 TPD 开启时首个跨天窗口的并发请求会 500。
        # 文档此时已由竞争方创建，去掉 upsert 重试一次即命中。
        result = await loop.run_in_executor(None, lambda: database["rate_limits"].find_one_and_update(
            {"_id": f"tpd:{day_key}"},
            {"$inc": {"token_count": estimated_tokens}, "$set": {"expires_at": expires_at}},
            return_document=ReturnDocument.AFTER,
        ))
    if result is None:
        # 极端情况（重试仍未命中）：本次不做 TPD 约束，返回 None 使调用方
        # 不做回滚/结算（预扣未生效，语义一致），不因监控性限流阻断教学请求
        logger.warning("TPD 计数器读写失败（day_key=%s），本次跳过每日 token 上限检查", day_key)
        return None
    if result.get("token_count", 0) > max_tpd:
        # 回退预扣
        await loop.run_in_executor(None, lambda: database["rate_limits"].update_one(
            {"_id": f"tpd:{day_key}"},
            {"$inc": {"token_count": -estimated_tokens}},
        ))
        _metrics_inc("rate_limit_rejections_total", {"scope": "tpd"})
        raise HTTPException(429, "今日 token 用量已达上限，请明天再试")
    return day_key


async def _adjust_daily_token_limit(database, day_key: str | None, delta: int) -> None:
    """按差额修正 TPD 计数（delta 可正可负）。

    修复：成功路径按上游实际 usage 修正（prompt 估算差 + completion 计入），
    失败/缓存命中路径用负数差值归还预扣。day_key 为 None（TPD 未启用）或
    delta 为 0 时 no-op。并发安全：预扣增量已原子化，$inc 减量与之对称。
    """
    if not day_key or delta == 0:
        return
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, lambda: database["rate_limits"].update_one(
        {"_id": f"tpd:{day_key}"},
        {"$inc": {"token_count": delta}},
    ))


async def _rollback_daily_token_limit(database, day_key: str | None, tokens: int) -> None:
    """回滚 TPD 预扣（失败路径归还全部预扣；$inc 减量，与预扣原子增量对称）。"""
    await _adjust_daily_token_limit(database, day_key, -tokens)


def upstream_model_id(model_config: dict) -> str:
    """实际发给上游的 model 字段（V6.0）。

    平台内 model_id 是唯一别名（用于学生端选择、用量统计、缓存 key）；
    不同厂商提供同名模型时，管理员可把 model_id 设为别名（如
    `deepseek-v3@厂商A`），并在 upstream_model_id 填真实上游模型名
    `deepseek-v3`。未配置 upstream_model_id 时与 model_id 相同（历史行为）。
    """
    return str(model_config.get("upstream_model_id") or model_config.get("model_id") or "")


def _upstream_base_url(model_config: dict) -> str:
    """模型的上游 Base URL（自定义 api_url 优先，经 SSRF 校验；否则按类型取系统配置）。"""
    model_type = model_config.get("model_type", "chat")
    custom_api_url = model_config.get("api_url")
    if custom_api_url:
        # SSRF 防护：管理员可配置的 api_url 拒绝本机回环/链路本地/云元数据
        # （内网私有 IP 放行——学校内网聚合平台是合法部署场景）
        try:
            _validate_upstream_url(custom_api_url)
        except HTTPException:
            logger.warning("模型自定义 API URL 校验失败: model=%s", model_config.get("model_id"))
            raise
        return custom_api_url.rstrip("/")
    base_urls = {
        "chat": settings.CHAT_BASE_URL or settings.AGGREGATOR_BASE_URL,
        "code": settings.CODE_BASE_URL or settings.AGGREGATOR_BASE_URL,
        "image": settings.IMAGE_BASE_URL or settings.AGGREGATOR_BASE_URL,
        "video": settings.VIDEO_BASE_URL or settings.AGGREGATOR_BASE_URL,
        "audio": settings.AUDIO_BASE_URL or settings.AGGREGATOR_BASE_URL,
    }
    return (base_urls.get(model_type) or settings.AGGREGATOR_BASE_URL).rstrip("/")


def _resolve_upstream_url(model_config: dict) -> tuple[str, dict]:
    """根据模型类型和 API 格式返回 (上游 URL, 请求头)。

    V5.3：
    - full_url=True 时 api_url 原样使用（不做任何路径拼接）；
    - 端点已存在的判定统一走 detect_endpoint_protocol（查询串不再破坏识别）；
    - 鉴权头与 1M 上下文开关按「有效协议」判定（URL 后缀优先于 api_format）；
    - anthropic-beta 在 claude_code 预设、自定义附加头与 1M 开关之间合并。
    """
    model_type = model_config.get("model_type", "chat")
    api_format = model_config.get("api_format", "openai")
    custom_api_key = model_config.get("api_key")
    raw_url = _upstream_base_url(model_config)

    if model_config.get("full_url") and model_config.get("api_url"):
        # 完整 URL 模式（V5.3）：地址即最终端点，跳过全部拼接分支
        url = raw_url
    elif model_type == "image" or api_format == "agnes_image":
        # Agnes Image: /v1/images/generations
        if detect_endpoint_protocol(raw_url) == "images_generations":
            url = raw_url
        elif raw_url.endswith(VERSION_PREFIXES):
            url = f"{raw_url}/images/generations"
        else:
            url = f"{raw_url}/v1/images/generations"
    elif model_type == "video" or api_format == "agnes_video":
        # Agnes Video: /v1/videos
        if detect_endpoint_protocol(raw_url) == "videos":
            url = raw_url
        elif raw_url.endswith(VERSION_PREFIXES):
            url = f"{raw_url}/videos"
        else:
            url = f"{raw_url}/v1/videos"
    elif model_type == "audio" or api_format == "minimax_music":
        # V5.3：openai 系语音端点；厂商专用 ASR/TTS 格式（tencent_* 等）使用
        # audio_adapters 内各自的默认端点（或 api_url 原样），此处不拼接
        if api_format == "openai_asr":
            if detect_endpoint_protocol(raw_url) == "audio_transcriptions":
                url = raw_url
            elif raw_url.endswith(VERSION_PREFIXES):
                url = f"{raw_url}/audio/transcriptions"
            else:
                url = f"{raw_url}/v1/audio/transcriptions"
        elif api_format == "openai_tts":
            if detect_endpoint_protocol(raw_url) == "audio_speech":
                url = raw_url
            elif raw_url.endswith(VERSION_PREFIXES):
                url = f"{raw_url}/audio/speech"
            else:
                url = f"{raw_url}/v1/audio/speech"
        elif api_format in ("minimax_asr", "minimax_tts"):
            # MiniMax 原生语音：/v1/speech_to_text 与 /v1/t2a_v2
            _suffix = "/speech_to_text" if api_format == "minimax_asr" else "/t2a_v2"
            if (urlparse(raw_url).path or "").rstrip("/").endswith(_suffix):
                url = raw_url
            elif raw_url.endswith(VERSION_PREFIXES):
                url = f"{raw_url}{_suffix}"
            else:
                url = f"{raw_url}/v1{_suffix}"
        elif api_format in ("deepseek_asr", "deepseek_tts"):
            # DeepSeek 工具 API：/v1/tools/asr 与 /v1/tools/tts
            _suffix = "/tools/asr" if api_format == "deepseek_asr" else "/tools/tts"
            if (urlparse(raw_url).path or "").rstrip("/").endswith(_suffix):
                url = raw_url
            elif raw_url.endswith(VERSION_PREFIXES):
                url = f"{raw_url}{_suffix}"
            else:
                url = f"{raw_url}/v1{_suffix}"
        elif api_format.endswith(("_asr", "_tts")):
            url = raw_url
        # MiniMax Music: /v1/music_generation 或 /music_cover_preprocess（翻唱预处理）
        # 修复：api_url 可能直接配置为完整端点，识别后原样使用（不再二次拼接）
        elif detect_endpoint_protocol(raw_url) == "minimax_music":
            url = raw_url
        elif raw_url.endswith(VERSION_PREFIXES):
            url = f"{raw_url}/music_generation"
        else:
            url = f"{raw_url}/v1/music_generation"
    else:
        url = resolve_chat_url(raw_url, api_format)

    # 优先使用模型自定义的API Key，否则使用系统配置
    effective_api_key = upstream_api_key(model_config)
    if not effective_api_key:
        raise HTTPException(503, "尚未配置上游 API Key，请在管理后台系统配置中填写")
    if custom_api_key:
        logger.info("使用模型自定义API Key (model=%s)", model_config.get("model_id"))

    profile = model_config.get("client_profile") or getattr(settings, "UPSTREAM_CLIENT_PROFILE", "") or ""
    req_headers = client_profile_headers(profile)
    # V5.3：按最终 URL 的有效协议判定鉴权头——完整 URL / 已含后缀的 URL
    # （如 .../v1/messages）指向 Anthropic 端点时也能正确鉴权
    proto = effective_chat_protocol(url, api_format)
    if proto == "anthropic":
        req_headers["x-api-key"] = effective_api_key
        req_headers["anthropic-version"] = "2023-06-01"
        # V5.1：第三方中转站多数按 Authorization: Bearer 鉴权（new-api/one-api
        # 系），仅发 x-api-key 时返回 401"未提供令牌"。官方域名只认 x-api-key
        # （带 Bearer 会被当作 OAuth 令牌校验失败），故仅对非官方域名双发。
        _host = (urlparse(url).hostname or "").lower()
        if not _host.endswith("anthropic.com"):
            req_headers["Authorization"] = f"Bearer {effective_api_key}"
    else:
        req_headers["Authorization"] = f"Bearer {effective_api_key}"

    try:
        _extra = parse_extra_headers(model_config.get("extra_headers"))
    except ValueError:
        _extra = {}
        logger.warning("模型附加请求头配置非法，已忽略: model=%s", model_config.get("model_id"))
    # V5.3：anthropic-beta 改合并语义——claude_code 预设值 + 手填值 + 1M 开关
    # 三者并集（逗号去重），不再被整体覆盖；其余附加头保持覆盖语义
    # V5.3 审查修复（P2）：头名大小写不敏感——管理员手填 "Anthropic-Beta"
    # 时原实现 pop 不中，会残留重复头并令三源合并失效
    _beta_user = None
    for _bk in list(_extra.keys()):
        if _bk.lower() == "anthropic-beta":
            _beta_user = _extra.pop(_bk)
    req_headers.update(_extra)
    if _beta_user:
        req_headers["anthropic-beta"] = merge_anthropic_beta(
            req_headers.get("anthropic-beta", ""), str(_beta_user).split(","))
    if proto == "anthropic" and model_config.get("enable_1m_context"):
        req_headers["anthropic-beta"] = merge_anthropic_beta(
            req_headers.get("anthropic-beta", ""), ["context-1m-2025-08-07"])
    req_headers["Content-Type"] = "application/json"
    return url, req_headers


def _safe_truncate_response(response_content: str, max_bytes: int = MAX_CONVERSATION_LOG_BYTES) -> str:
    """截断过大的响应内容，防止 BSON 文档超过 MongoDB 16MB 限制。

    对于音乐/视频/图片生成，response_content 可能包含 hex 音频数据或 base64 图片数据，
    远超过 BSON 限制。此函数在前半部分和后半部分各保留一部分，中间替换为截断标记，
    确保文档能成功写入 conversation_logs，历史记录不丢失。
    """
    if not response_content:
        return response_content
    data_bytes = response_content.encode("utf-8")
    if len(data_bytes) <= max_bytes:
        return response_content
    # 前后各保留 1KB 用于审计摘要，中间用截断标记替代
    head = response_content[:1024]
    tail = response_content[-1024:]
    truncated_info = (
        f"\n\n[响应内容过大已截断: 原始 {len(data_bytes):,} bytes，"
        f"超过 MongoDB BSON 16MB 限制。完整媒体文件已持久化到学生工作区，"
        f"可通过 workspace_path 找回。]\n\n"
    )
    return head + truncated_info + tail


def _safe_truncate_messages(messages: list, max_total_bytes: int = 8 * 1024 * 1024) -> list:
    """截断 messages 列表中过大的 content 字段，防止整条文档超过 BSON 16MB 限制。

    单条消息 content 截断到 1MB；若累计仍超过 max_total_bytes，则丢弃中间消息并保留首尾。
    """
    if not messages:
        return messages
    # 单条 content 上限 1MB（保留首尾各 1KB 用于审计）
    SINGLE_MSG_MAX = 1024 * 1024
    truncated: list = []
    total = 0
    for m in messages:
        if not isinstance(m, dict):
            truncated.append(m)
            continue
        content = m.get("content")
        if isinstance(content, str):
            c_bytes = content.encode("utf-8")
            if len(c_bytes) > SINGLE_MSG_MAX:
                head = content[:1024]
                tail = content[-1024:]
                new_content = (
                    head
                    + f"\n\n[消息内容过大已截断: 原始 {len(c_bytes):,} bytes，"
                    + f"超过单条上限 {SINGLE_MSG_MAX:,} bytes。]\n\n"
                    + tail
                )
                m = {**m, "content": new_content}
                c_bytes = new_content.encode("utf-8")
            total += len(c_bytes)
        truncated.append(m)
    # 若累计仍超限，保留首尾各一条，中间用占位消息替代
    if total > max_total_bytes and len(truncated) > 2:
        first = truncated[0]
        last = truncated[-1]
        placeholder = {
            "role": "system",
            "content": f"[中间 {len(truncated) - 2} 条消息因总体积超过 {max_total_bytes:,} bytes 已省略]",
        }
        return [first, placeholder, last]
    return truncated


def _media_log_summary(obj, max_str: int = 4096):
    """将媒体响应对象转为日志摘要（V4.4.7：媒体响应含 base64 图片 / hex 音频
    大字段，入库前 json.dumps(data) 全量序列化造成瞬时内存尖峰——序列化后的
    大字符串在 _safe_truncate_response 截断前已全部驻留内存）。

    递归替换超长字符串为长度摘要，保留 workspace_path / 数量 / 错误标记等
    审计元数据。审计契约兼容：conversation_logs.response_content 仍为 JSON
    文本（管理端"对话记录"导出仅按文本展示该字段），内容为摘要而非原始
    base64/hex（完整媒体已持久化到工作区，可经 workspace_path 找回）。
    """
    if isinstance(obj, dict):
        return {k: _media_log_summary(v, max_str) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_media_log_summary(v, max_str) for v in obj]
    if isinstance(obj, str) and len(obj) > max_str:
        return f"[大字段 {len(obj):,} 字符已省略，完整文件见 workspace_path]"
    return obj


async def _log_usage_and_conversation(
    database,
    student_id: int,
    student_name: str,
    class_id: int,
    class_name: str,
    vk_id: int,
    client_ip: str,
    model: str,
    messages: list,
    response_content: str,
    prompt_t: int,
    completion_t: int,
    *,
    error: str | None = None,
    log_usage: bool = True,
) -> None:
    """异步记录用量日志和对话内容（在线程池中执行 DB 写入，不阻塞事件循环）。

    自动截断过大的 response_content 以避免 BSON DocumentTooLarge 错误。

    修复（对话记录完整性）：dialog 审计与用量计费分离——
    - 上游失败（4xx/5xx/连接错误）与 LLM 缓存命中此前**不写 conversation_logs**：
      学生提问后 AI 报错/使用缓存回答，教师在"对话记录"里查无痕迹（学生以为
      用过、教师觉得日志缺失，审计口径与真实行为不符）；
    - 现所有被学生提交并到达上游的对话一律入库：error=上游错误文案时写入
      status=error + error_info 字段；缓存命中经 log_usage=False 仅写对话不写
      usage_log（不算一次使用，计费口径维持不变）。
    """
    cost = calc_cost(model, prompt_t, completion_t)

    # 截断过大的 response_content，防止 BSON DocumentTooLarge
    safe_response = _safe_truncate_response(response_content)
    if safe_response != response_content:
        logger.warning(
            "conversation_log response_content 过大已截断: 原始 %d bytes → %d bytes",
            len(response_content.encode("utf-8")),
            len(safe_response.encode("utf-8")),
        )

    # 截断 messages 中过大的 content 字段，防止整条文档超过 BSON 16MB 限制
    # 给 response_content 和元数据预留 6MB，messages 最多使用 8MB
    safe_messages = _safe_truncate_messages(messages, max_total_bytes=8 * 1024 * 1024)

    conversation_log = {
        "student_id": student_id,
        "student_name": student_name,
        "class_id": class_id,
        "class_name": class_name,
        "virtual_key_id": vk_id,
        "client_ip": client_ip,
        "model_name": model,
        "messages": safe_messages,
        # 上游失败时 response_content 为错误文案，同样受限保护
        "response_content": safe_response,
        "created_at": datetime.now(),
        "expires_at": utcnow() + timedelta(days=90),
    }
    if error is not None:
        conversation_log["status"] = "error"
        conversation_log["error_info"] = str(error)[:2000]

    ops = [("conversation_logs", conversation_log)]
    if log_usage:
        usage_log = {
            "student_id": student_id,
            "student_name": student_name,
            "class_id": class_id,
            "class_name": class_name,
            "virtual_key_id": vk_id,
            "client_ip": client_ip,
            "model_name": model,
            "prompt_tokens": prompt_t,
            "completion_tokens": completion_t,
            "total_tokens": prompt_t + completion_t,
            "cost": cost,
            "created_at": datetime.now(),
            # 日志保留策略：90 天 TTL（expires_at 必须为 UTC，Mongo TTL 监控器
            # 按 UTC 比较；created_at 按展示约定为服务器本地时间，不能直接建 TTL）
            "expires_at": utcnow() + timedelta(days=90),
        }
        ops.insert(0, ("usage_logs", usage_log))

    def _write_logs():
        # 在工作线程里执行真正的 insert，而不是把已经执行完的结果交给线程池。
        for collection, document in ops:
            try:
                database[collection].insert_one(document)
            except Exception:
                logger.exception("审计写入失败: collection=%s model=%s student=%s",
                                 collection, model, student_id)

    await asyncio.to_thread(_write_logs)


_QUOTA_ERROR_MARKERS = (
    "insufficient_quota", "quota exceeded", "quota_exceeded", "out of quota",
    "exceeded your current quota", "billing", "balance", "package_amount",
    "余额不足", "额度不足", "配额不足", "已用尽", "欠费", "no balance",
)


def _looks_like_quota_error(body: bytes) -> bool:
    """判断上游 429 响应是否为配额/余额类错误（重试无意义，直接返回）。"""
    if not body:
        return False
    low = body[:2048].decode("utf-8", errors="ignore").lower()
    return any(m in low for m in _QUOTA_ERROR_MARKERS)


# V5.1 审查清理：原此处有一个无任何调用方的 _upstream_request（非流式带重试
# 请求）——所有调用方均已迁移到 _upstream_request_limited（统一走上游并发/
# QPS 闸门），死代码已删除。


# 终审修复（P2）：SSL 重建退役的旧客户端集合（受 GIL 保护，仅事件循环内访问）。
# 重建时不再立即 aclose 旧客户端——连接池 aclose 会关闭全部活动连接，中断仍在途
# 的请求（学生请求变 502）。改为延迟 _RETIRED_CLIENT_CLOSE_DELAY 秒后关闭，期间
# 在途请求自然完成；同一客户端只调度一次延迟关闭，防止任务无限堆积。
_retiring_clients: set = set()
_RETIRED_CLIENT_CLOSE_DELAY = 120  # 与连接池 keepalive_expiry 对齐


async def _recreate_client_on_ssl_error(client: httpx.AsyncClient):
    """SSL 错误时重建共享客户端，清除失效的 TLS 会话缓存。

    修复：原为同步 def，但 SSL 重试路径（_upstream_request_limited /
    _upstream_stream_request）均以 await 调用——await 同步函数的返回值（None）运行时抛
    TypeError，SSL 握手错误时重试分支直接崩溃。改为 async def 并等待关闭完成。

    终审修复（P2）：重建时仅从共享池移除引用（下次 _get_shared_client 创建新
    客户端），不再立即关闭旧客户端——让在途请求自然完成（见 _retiring_clients）。
    """
    for _t, _c in list(_shared_clients.items()):
        if _c is client:
            del _shared_clients[_t]
            break
    if client in _retiring_clients:
        return
    _retiring_clients.add(client)
    asyncio.get_running_loop().create_task(_close_retired_client(client))


async def _close_retired_client(client: httpx.AsyncClient):
    """延迟关闭退役客户端（给在途请求留出自然完成时间后回收连接池）。"""
    try:
        await asyncio.sleep(_RETIRED_CLIENT_CLOSE_DELAY)
    except asyncio.CancelledError:
        pass
    _retiring_clients.discard(client)
    await _close_client_safe(client)


async def _close_client_safe(client: httpx.AsyncClient):
    try:
        if not client.is_closed:
            await client.aclose()
    except Exception:
        pass


async def _upstream_stream_request(client: httpx.AsyncClient, url: str, body: dict, headers: dict):
    """真正的流式上游请求。

    httpx.post() 会先读取完整响应体；流式代理必须使用 send(..., stream=True)，
    否则前端虽然读取 ReadableStream，实际也只能一次性收到完整结果。
    配额/余额类 429 与 _upstream_request_limited 相同：识别后跳过重试直接返回。
    """
    retries = getattr(settings, "UPSTREAM_RETRY_COUNT", 2)
    for attempt in range(retries + 1):
        try:
            req = client.build_request("POST", url, json=body, headers=headers)
            resp = await client.send(req, stream=True)
        except httpx.HTTPError as e:
            _metrics_inc("upstream_errors_total", {"code": "connect"})
            if _is_ssl_retryable(e) and attempt < retries:
                await _recreate_client_on_ssl_error(client)
                logger.warning("upstream stream SSL重试 %d/%d: %s", attempt + 1, retries, e)
                wait = (2 ** attempt) + random.uniform(0, 1.0)
                await asyncio.sleep(wait)
                continue
            raise
        if resp.status_code < 400 or attempt == retries:
            # 监控：流式上游请求计数与错误分类（含最终返回的 4xx/5xx）
            _metrics_inc("upstream_requests_total")
            if resp.status_code >= 400:
                _metrics_inc("upstream_errors_total", {"code": f"{resp.status_code // 100}xx"})
                # 终审修复（P2）：重试耗尽/最终错误响应——读入 body 回填
                # resp._content（与 _upstream_request_limited 一致），调用方
                # resp.aread() 可靠取回错误提示（此前该路径响应体未读未关，
                # 连接悬挂 + 调用方对部分分支 aread 抛 StreamClosed 落入
                # "上游服务异常"通用提示，正确提示丢失）；<400 保持流式透传。
                try:
                    _body = await resp.aread()
                    resp._content = _body
                except Exception:
                    pass
            return resp
        if resp.status_code in (429, 503):
            # 在关闭响应前先提取 Retry-After 头
            retry_after = resp.headers.get("Retry-After")
            status_code = resp.status_code
            quota_error = False
            body_bytes = b""
            try:
                body_bytes = await resp.aread()
                quota_error = _looks_like_quota_error(body_bytes)
                resp._quota_body = body_bytes
                resp._quota_error = quota_error
            except Exception:
                quota_error = False
            await resp.aclose()
            if quota_error:
                logger.warning(
                    "upstream stream 429 配额/余额不足（跳过重试）: %s",
                    body_bytes[:500].decode("utf-8", errors="ignore"),
                )
                # 终审修复（P2）：已读 body 同时回填 _content——响应体已
                # aclose，调用方直接 resp.aread() 会抛 StreamClosed，回填后
                # 取回缓存内容（与 _upstream_request_limited 的配额分支一致）
                resp._content = body_bytes
                return resp
            base_wait = 2 ** attempt
            jitter = random.uniform(0, 1.0)
            wait = base_wait + jitter
            if retry_after:
                try:
                    wait = max(wait, float(retry_after))
                except ValueError:
                    pass
            logger.info("upstream stream %s, retry %d/%d after %.1fs (jitter=%.1fs)", status_code, attempt + 1, retries, wait, jitter)
            await asyncio.sleep(wait)
        else:
            break
    # 监控：流式上游请求计数与错误分类（含最终返回的 4xx/5xx）
    _metrics_inc("upstream_requests_total")
    if resp.status_code >= 400:
        _metrics_inc("upstream_errors_total", {"code": f"{resp.status_code // 100}xx"})
    return resp

async def _read_response_limited(resp: httpx.Response, max_bytes: int) -> bytes:
    """流式读取已建立连接的响应体并限制大小（超限抛 413 并关闭连接回收）。"""
    total = 0
    chunks = []
    try:
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, "上游响应过大，已拒绝")
            chunks.append(chunk)
        return b"".join(chunks)
    except Exception:
        await resp.aclose()
        raise


async def _upstream_request_limited(client: httpx.AsyncClient, url: str, body: dict, headers: dict,
                                    max_bytes: int = 4 * 1024 * 1024):
    """带重试的上游请求 + 响应体字节上限（V4.4.7：非流式对话整块响应此前无
    大小上限，上游返回超大 JSON 时 client.post 全量读入内存可打爆 worker）。

    带 429/503 指数退避与 SSL 重试（与流式 _upstream_stream_request 同一重试策略），
    但始终 stream=True 流式读取并截断；
    读取后的响应体回填 resp._content（兼容调用方 resp.json()/resp.text），
    超限抛 HTTPException(413) 并回收连接。
    """
    retries = getattr(settings, "UPSTREAM_RETRY_COUNT", 2)
    for attempt in range(retries + 1):
        try:
            req = client.build_request("POST", url, json=body, headers=headers)
            resp = await client.send(req, stream=True)
        except httpx.HTTPError as e:
            _metrics_inc("upstream_errors_total", {"code": "connect"})
            if _is_ssl_retryable(e) and attempt < retries:
                await _recreate_client_on_ssl_error(client)
                logger.warning("upstream SSL重试 %d/%d: %s", attempt + 1, retries, e)
                wait = (2 ** attempt) + random.uniform(0, 1.0)
                await asyncio.sleep(wait)
                continue
            raise
        if resp.status_code < 400 or attempt == retries:
            _metrics_inc("upstream_requests_total")
            if resp.status_code >= 400:
                _metrics_inc("upstream_errors_total", {"code": f"{resp.status_code // 100}xx"})
            body_bytes = await _read_response_limited(resp, max_bytes)
            resp._content = body_bytes
            return resp
        if resp.status_code in (429, 503):
            retry_after = resp.headers.get("Retry-After")
            status_code = resp.status_code
            quota_error = False
            body_bytes = b""
            try:
                body_bytes = await resp.aread()
                quota_error = _looks_like_quota_error(body_bytes)
                resp._quota_body = body_bytes
                resp._quota_error = quota_error
            except Exception:
                quota_error = False
            await resp.aclose()
            if quota_error:
                logger.warning(
                    "upstream 429 配额/余额不足（跳过重试）: %s",
                    body_bytes[:500].decode("utf-8", errors="ignore"),
                )
                resp._content = body_bytes
                return resp
            base_wait = 2 ** attempt
            jitter = random.uniform(0, 1.0)
            wait = base_wait + jitter
            if retry_after:
                try:
                    wait = max(wait, float(retry_after))
                except ValueError:
                    pass
            logger.info("upstream %s, retry %d/%d after %.1fs (jitter=%.1fs)", status_code, attempt + 1, retries, wait, jitter)
            await asyncio.sleep(wait)
        else:
            body_bytes = await _read_response_limited(resp, max_bytes)
            resp._content = body_bytes
            return resp
    # 不应到达此处，但作为安全兜底返回最后一次响应
    body_bytes = await _read_response_limited(resp, max_bytes)
    resp._content = body_bytes
    return resp


def _is_platform_proxy_url(u: str) -> bool:
    """URL 是否已是平台自身的代理/raw 链接（不应再被改写）。

    修复：原实现用子串 "/v1/" in url 判定——外链 https://cdn.xxx.com/v1/media.mp4
    被误判为平台链接跳过改写，学生机无法访问。改为按 URL 路径前缀精确匹配
    平台代理端点（/v1/download 与 /student/workspace/raw），与 host 无关。
    """
    import urllib.parse as _up2
    try:
        path = _up2.urlparse(u).path
    except Exception:
        return False
    return path.startswith("/v1/download") or path.startswith("/student/workspace/raw")


def _rewrite_external_urls(obj):
    """递归遍历 dict/list，将外部 http/https URL 改写为 /v1/download 代理 URL。
    学生机可能无法直接访问外网，所有资源通过服务器代理下载。

    终审修复（P2-09）链路契约核实：改写出的 /v1/download?url=... 由前端 JS
    统一 fetch + Authorization: Bearer <API Key> 获取 blob（frontend/app.js
    的 downloadViaProxy/_secureMediaSrc/视频与图片下载分支），后端 proxy_media.py
    /download 端点接受 Authorization 头鉴权；?token= 认证已下线（安全报告 #5）。
    <img>/<video> 标签由前端 _secureMediaInTree 在渲染后转 blob URL，不直接
    挂代理 URL——因此无需（也不允许）拼接明文 API key 参数。"""
    import urllib.parse as _up
    if isinstance(obj, dict):
        for _k, _v in obj.items():
            if isinstance(_v, str) and _v.startswith(("http://", "https://")):
                if not _is_platform_proxy_url(_v):
                    obj[_k] = f"/v1/download?url={_up.quote(_v, safe='')}"
            elif isinstance(_v, (dict, list)):
                _rewrite_external_urls(_v)
    elif isinstance(obj, list):
        for _i, _v in enumerate(obj):
            if isinstance(_v, str) and _v.startswith(("http://", "https://")):
                if not _is_platform_proxy_url(_v):
                    obj[_i] = f"/v1/download?url={_up.quote(_v, safe='')}"
            elif isinstance(_v, (dict, list)):
                _rewrite_external_urls(_v)
    return obj


# ── 媒体持久化辅助函数 ──
_WORKSPACE_BASE = _Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"


def _workspace_dir_size(path: _Path) -> int:
    """学生网盘目录大小（配额口径）。

    终审十八批补充（性能收敛）：原为本模块私有实现（无缓存全量扫描），
    与 student_workspace._dir_size / admin_workspace._dir_size 三套并存、
    口径不一。现委托 student_workspace 版本（include_hidden=True 配额
    口径）：① 全站单一实现；② 白得 5s TTL 缓存与学生写路径的失效联动
    （_invalidate_dir_size），媒体保存的容量预检在连续生成场景从每次
    全盘重扫降为缓存命中；③ 延迟导入避免循环依赖（student_workspace
    仅在函数内引用本模块）。
    """
    from routers.student_workspace import _dir_size as _sw_dir_size
    return _sw_dir_size(path, include_hidden=True)


def _workspace_quota_mb(student_id: str) -> float:
    database = get_db()
    global_settings = database["workspace_settings"].find_one({"_id": "global"})
    student_settings = database["workspace_student_settings"].find_one({"student_id": str(student_id)})
    if student_settings and student_settings.get("quota_mb") is not None:
        quota = student_settings.get("quota_mb")
    elif global_settings:
        quota = global_settings.get("default_quota_mb", 50)
    else:
        quota = 50
    try:
        return float(quota)
    except (TypeError, ValueError):
        return 50.0


def _ensure_workspace_capacity(student_id: str, new_size: int) -> None:
    quota_mb = _workspace_quota_mb(student_id)
    if quota_mb <= 0:
        return
    root = (_WORKSPACE_BASE / str(student_id)).resolve()
    quota_bytes = int(quota_mb * 1024 * 1024)
    if _workspace_dir_size(root) + max(0, new_size) > quota_bytes:
        raise ValueError(f"workspace quota exceeded ({quota_mb:g}MB)")


def _save_to_student_workspace(student_id: str, file_bytes: bytes, subdir: str, filename: str) -> str:
    """将媒体文件保存到学生工作区，返回相对路径（如 generated_images/img_xxx.png）。

    使用场景：图片/视频/音频生成完成后，后端代理下载原始文件并持久化到工作区，
    前端历史记录只需保存 workspace_path，离开页面后返回仍可从服务端下载。

    自动剪枝：每次保存后检查该类别目录，超出数量上限或超过保留时长的旧文件将被自动删除，
    防止生成媒体无限制堆积撑满网盘配额。
    """
    if subdir not in MAX_GENERATED_FILES_PER_CATEGORY:
        raise ValueError("invalid generated media category")
    root = (_WORKSPACE_BASE / str(student_id)).resolve()
    dest_dir = (root / subdir).resolve()
    dest_dir.relative_to(root)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = safe_filename(filename)
    dest = (dest_dir / safe_name).resolve()
    dest.relative_to(dest_dir)
    _ensure_workspace_capacity(str(student_id), len(file_bytes))
    dest.write_bytes(file_bytes)

    # ── 自动剪枝：超出数量 / 超过保留时长 → 删除最旧文件 ──
    _prune_generated_dir(dest_dir, subdir)

    return f"{subdir}/{safe_name}"


def _prune_generated_dir(dest_dir, subdir: str) -> int:
    """清理生成媒体目录：保留最近 N 个文件 + 删除超过 TTL 的过期文件。返回删除数。

    终审修复：返回删除数供周期清扫（tasks.py media-sweep）统计；原调用方
    （保存时惰性剪枝）忽略返回值，行为不变。
    """
    max_files = MAX_GENERATED_FILES_PER_CATEGORY[subdir]
    ttl_hours = GENERATED_MEDIA_MAX_AGE_HOURS

    def _safe_mtime(path):
        try: return path.stat().st_mtime
        except OSError: return 0

    try:
        files = sorted(
            [f for f in dest_dir.iterdir() if f.is_file()],
            key=_safe_mtime,
            reverse=True,
        )
    except OSError:
        return 0

    now = _time_module.time()
    kept = 0
    removed = 0
    for f in files:
        age_hours = (now - _safe_mtime(f)) / 3600
        if kept < max_files and age_hours < ttl_hours:
            kept += 1
            continue
        try:
            f.unlink()
            removed += 1
            logger.info(
                "生成文件自动清理: student=%s, subdir=%s, file=%s, age=%.1fh",
                dest_dir.parent.name, subdir, f.name, age_hours,
            )
        except OSError as _e:
            logger.debug("清理生成文件失败（可能被占用）: %s - %s", f, _e)
    return removed

