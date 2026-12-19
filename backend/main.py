"""FastAPI 入口：CORS、路由注册、全局异常、首次启动初始化。"""
import json
import logging
import logging.handlers
import os
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)

from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, FileResponse

from config import settings
from database import init_db
from metrics import inc as _metrics_inc
from routers import (
    admin_auth, admin_classes, admin_students, admin_models, admin_usage,
    admin_assignments, admin_workspace, admin_collab, admin_attendance,
    admin_python_bank,
    student_auth, student_keys, student_workspace, student_assignments, student_notebook,
    student_collab, student_python_bank,
    proxy,
)

# 应用日志：console + 文件轮转双输出（修复：Windows 部署走 uvicorn 不加载
# gunicorn_conf.py，原仅 stderr 输出导致 NSSM 下 stderr.log 无限增长）。
# RotatingFileHandler 5MB×5 自动轮转，覆盖 Windows/Docker/直接运行全部路径；
# 多 worker 时文件锁由 logging 内置 handleError 兜底，轮转瞬间最多丢失个别记录。
logging.basicConfig(level=logging.WARNING, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
# 空值回落默认（与 gunicorn_conf.py 同口径：compose env_file 注入 `LOG_DIR=` 空串时
# 不得解析为当前目录）
_log_dir = Path(os.environ.get("LOG_DIR", "").strip() or Path(__file__).resolve().parent.parent / "logs")
try:
    _log_dir.mkdir(parents=True, exist_ok=True)
    _file_handler = logging.handlers.RotatingFileHandler(
        _log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logging.getLogger().addHandler(_file_handler)
except Exception:
    pass  # 日志目录不可写时不影响服务启动（console 输出仍在）


def _check_redis_requirements() -> None:
    """启动期 Redis 依赖校验（终审四批 P2 + 五批语义修正）。

    ① REDIS_ENABLED=1：管理员显式启用 Redis，连接不可用即拒绝启动。
       原为静默降级（缓存全 miss / 跨 worker 状态不同步），管理员以为已生效。
       该开关位于 deploy/.env，报错后可直接改文件修正，不存在死锁。

    ② COLLAB_MODE=multi + REDIS_ENABLED=0：**允许启动**。多 worker 本身就是
       "关闭协作后提升吞吐"的正常配置（协作内存态无法跨 worker 共享，故启用
       协作时必须 single）——此场景没有协作房间需要同步，Redis 非必需，业务
       缓存退化为每 worker 独立内存（功能正常，仅命中率下降）。
       仅当 DB 中协作全局开关仍为开启时输出醒目告警：此时跨 worker 房间/在线
       状态确实不同步。不阻断启动——协作开关存于 DB，阻断会使管理员无法进入
       后台关闭协作，形成"启动不了→改不了开关"的死锁。
    """
    from config import settings

    def _truthy(v) -> bool:
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    # ① 显式启用 Redis：必须可用
    if _truthy(getattr(settings, "REDIS_ENABLED", 0)):
        from collab_hub import _is_redis_available
        if not _is_redis_available():
            raise RuntimeError(
                "[启动失败] REDIS_ENABLED=1 但 Redis 不可用：业务缓存与多 worker "
                "协作状态无法共享。请确认 Redis 已启动（Docker 部署需 "
                "docker compose --profile redis --env-file deploy/.env up -d），"
                "且 REDIS_HOST/REDIS_PORT/REDIS_PASSWORD/REDIS_DB 配置正确；"
                "若本次部署不需要 Redis，请在 deploy/.env 中设 REDIS_ENABLED=0。")
        return

    # ② 未启用 Redis：single 无需检查；multi 允许启动，仅在协作仍开启时告警
    if str(getattr(settings, "COLLAB_MODE", "single")).strip().lower() == "single":
        return
    try:
        from database import get_db
        _cfg = get_db()["system_config"].find_one({"_id": "collab_settings"})
        _collab_on = bool(_cfg.get("enabled", False)) if _cfg else False
    except Exception:
        return  # DB 读取失败不影响启动（init_db 已先行校验连接）
    if _collab_on:
        _msg = ("[警告] COLLAB_MODE=multi 且学生协作为开启状态，但 REDIS_ENABLED=0："
                "多 worker 间协作房间/在线状态不共享，学生可能看到房间时有时无。"
                "请任选其一：① 在后台关闭学生协作（multi 的预期用法）；"
                "② 配置并启用 Redis（REDIS_ENABLED=1）；③ 改回 COLLAB_MODE=single。")
        logger.warning(_msg)
        print(_msg)


def _attach_access_log_sanitizer() -> None:
    """给 uvicorn.access 挂载 query 脱敏过滤器（所有启动路径统一生效）。

    终审八批（P2）：脱敏过滤器此前只在 `python main.py` 直跑（__main__ 块）与
    gunicorn（logconfig_dict）两条路径挂载——而 Windows NSSM 生产部署注册的
    启动命令是 `python -m uvicorn main:app --workers N`，main.py 以模块身份被
    导入（__name__ == "main"），__main__ 块不执行：access 日志（NSSM
    AppStdout/AppStderr 落盘的 stdout.log/stderr.log）明文记录
    /ws/collab?token=...（60 秒可重放握手票）与 /student/raw?token=...（10 分钟
    有效网盘签名链接）。改为在 lifespan 启动期挂载——任意入口（python main.py /
    -m uvicorn / gunicorn）与全部 worker 进程都会执行 lifespan，一处覆盖全部
    路径（gunicorn 侧 logconfig_dict 已挂载时此处的 isinstance 去重跳过）。
    """
    try:
        from gunicorn_conf import _AccessQuerySanitizeFilter
        _acc_logger = logging.getLogger("uvicorn.access")
        if not any(isinstance(f, _AccessQuerySanitizeFilter) for f in _acc_logger.filters):
            _acc_logger.addFilter(_AccessQuerySanitizeFilter())
    except Exception:
        pass  # gunicorn_conf 导入失败（异常环境）时保持默认日志行为


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio as _asyncio
    from concurrent.futures import ThreadPoolExecutor
    # access 日志脱敏（终审八批 P2）：lifespan 在任意启动路径的每个 worker
    # 进程内执行，早于首个请求的 access 日志输出（见 _attach_access_log_sanitizer）
    _attach_access_log_sanitizer()
    # 每个 worker 进程独立配置线程池（24 线程：DB 往返 <5ms，足以支撑
    # 500+ 并发 DB 往返/秒；原 40×4=160 线程偏大）
    _loop = _asyncio.get_running_loop()
    _db_executor = ThreadPoolExecutor(max_workers=24, thread_name_prefix="db")
    _loop.set_default_executor(_db_executor)
    init_db()
    # 时区约定校验：业务时区 = Asia/Shanghai（CST）。展示类时间字段（created_at 等）
    # 以服务器本地时间存储（前端按服务器时间显示），TTL 类字段一律 UTC（utcnow）。
    # Docker 容器默认 UTC，未设置 TZ 时本地时间会差 8 小时——启动时明确告警。
    try:
        from datetime import datetime as _tz_dt
        _utc_off = _tz_dt.now().astimezone().utcoffset()
        _offset_h = (_utc_off.total_seconds() / 3600) if _utc_off else 0
        if abs(_offset_h - 8) > 0.5:
            # V4.4.6（轻微项）：print → logger（与文件轮转输出一致，便于集中排查）
            logger.warning("服务器时区 UTC%+.0fh（期望 Asia/Shanghai UTC+8）："
                           "业务时间字段将按当前时区存储。Docker 部署请设置 TZ=Asia/Shanghai，"
                           "Windows 部署请在系统设置中确认时区为中国标准时间。", _offset_h)
    except Exception:
        pass
    # 终审四批（P2）+ 五批语义修正：Redis 依赖校验（详见 _check_redis_requirements）。
    # REDIS_ENABLED=1 不可达 → 拒绝启动；COLLAB_MODE=multi + Redis 关闭 → 允许启动
    # （multi 即"关闭协作 + 多 worker"的正常组合），仅协作仍开启时告警。
    _check_redis_requirements()
    # 启动请求排队处理器（每个 worker 一个）
    # 终审十七批（P3）：保存任务引用 + 停机时取消——asyncio 文档明确要求保存
    # create_task 返回值（事件循环仅持弱引用，被 GC 中途回收属文档明示的隐患
    # 模式）；lifespan 关闭段原未 cancel/await，排队协程被硬销毁而非优雅退出。
    from routers.proxy import _queue_processor
    _queue_task = _asyncio.create_task(_queue_processor())
    # 启动信息始终输出（不受日志级别影响）
    # 修复（P2）：不再打印管理员用户名——控制台/容器/日志文件可能被他人查看，
    # 账号名泄露降低爆破成本；真实账号可在 deploy/.env 中核对
    print("启动完成；管理员初始化完成")
    yield
    # 终审十七批（P3）：优雅停止请求排队处理器（与上方启动配对）
    try:
        _queue_task.cancel()
        await _asyncio.gather(_queue_task, return_exceptions=True)
    except Exception:
        pass
    # 关闭共享 httpx 客户端连接池
    from routers.proxy import shutdown_shared_clients
    await shutdown_shared_clients()
    # 关闭线程池
    # 终审十一批（P2）：不能 set_default_executor(None)——Python 3.9 起该调用
    # 抛 TypeError("executor must be ThreadPoolExecutor instance")，使 lifespan
    # 的 shutdown 段异常退出（uvicorn 打印 "Application shutdown failed. Exiting."，
    # 进程以非零码退出）。实测每次停机/端口占用重启都命中。改为直接关停自建
    # 线程池（不等待在途任务，与 tasks.py 的 atexit 口径一致），事件循环随进程销毁。
    try:
        _db_executor.shutdown(wait=False)
    except Exception:
        pass


# V5.1.1 审查修复（P2）：生产环境关闭交互式接口文档——安装器会在防火墙放行
# 8000 端口，局域网内任何人可直连 http://服务器:8000/docs 浏览完整接口清单
# （含管理端点与参数结构）。开发环境保留便于调试；app.openapi() 方法不受
# 影响（测试依赖该方法而非 URL）。
_is_production = settings.ENV == "production"
app = FastAPI(
    title="多模型 AI 聚合教学平台", version="6.4.1", lifespan=lifespan,
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)


# ── 监控指标中间件：请求计数与状态分类（多 worker 各自计数）──
# 路径按前缀分类避免高基数（静态资源/WS 不参与 HTTP 中间件计数）。
# 修复（终审）：未命中前缀的路径统一归入 "other"——原实现按完整路径前 60
# 字符生成标签，任意 404 路径批量请求可无限增殖指标序列（配合 metrics 的
# 序列数上限，杜绝基数攻击）。已知前缀的标签值保持不变，/api/metrics
# 消费方（Prometheus 抓取）兼容。
def _path_label(path: str) -> str:
    for prefix in ("/api/health", "/admin/", "/student/", "/v1/", "/ws/", "/pptist", "/static", "/api/metrics"):
        if path.startswith(prefix):
            return prefix.rstrip("/")
    return "other"


@app.middleware("http")
async def _metrics_http(request, call_next):
    try:
        response = await call_next(request)
        _metrics_inc("http_requests_total",
                     {"path": _path_label(request.url.path), "status": f"{response.status_code // 100}xx"})
        return response
    except Exception:
        _metrics_inc("http_requests_total", {"path": _path_label(request.url.path), "status": "5xx"})
        raise

# CORS 加固：生产环境用白名单，开发环境用 *
# 通过环境变量 ALLOWED_ORIGINS 配置（逗号分隔），如：
#   ALLOWED_ORIGINS="https://ai.example.com,https://admin.example.com"
_allowed_origins_env = settings.ALLOWED_ORIGINS.strip()
if _allowed_origins_env:
    _origins_list = [o.strip() for o in _allowed_origins_env.split(",") if o.strip()]
else:
    _origins_list = ["*"] if settings.ENV != "production" else []
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins_list,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Requested-With",
                   "x-api-key", "anthropic-version", "anthropic-beta"],
    max_age=600,
)
# minimum_size=1KB：跳过对已压缩媒体（jpg/mp4 等）与小程序的无谓 gzip
app.add_middleware(GZipMiddleware, minimum_size=1024)

# ── 请求体大小限制中间件（终审 P1-1/P1-2/P2-6）──
# 为何用中间件而非 dependency：FastAPI 在 dependency 执行之前就已解析
# body: dict 参数——依赖注入式限流（_read_body_limited）要等超大 JSON 被
# 整块读入内存后才拦截，login/run_code 等裸 body 端点挡不住内存 DoS。
# 本中间件注册在所有路由之前（最后注册 = 最外层，先于 CORS/GZip/_metrics
# 及 body 解析执行）：先按 Content-Length 快速拒绝，再流式读 body 计数，
# 超限直接 413；未超限时把完整 body 一次交付给下游。
#
# P1 终审修复：原实现基于 BaseHTTPMiddleware + 写私有属性 request._body，
# 依赖 Starlette 1.x _CachedRequest 的内部回放机制——升级小版本即可能失效
# （下游 body 为空或 "Stream consumed"）。改为纯 ASGI 中间件包装 receive：
# 不依赖任何私有属性，预读计数 + 缓存 body 一次回放，行为跨版本稳定。


class _JsonBodyLimitMiddleware:
    """请求体大小限制（纯 ASGI 实现）。

    V6.3 安全审查修复：原中间件仅对 Content-Type 为 application/json 的
    /admin、/student 请求限流，攻击者可用 text/plain 向 /admin/login、
    /student/login 发送超大包绕过中间件（退避依赖 await request.body()
    全量读入内存 → 未认证 OOM）。现改为按路径对所有 /admin/、/student/
    请求（除 OPTIONS）限制，与 Content-Type 无关；登录端点收紧到 64KB，
    大文件上传端点按其路由上限单独设定并走流式（不预读缓存）。
    """

    # 精确路径上限（字节）。含 multipart 开销余量。
    _EXACT_LIMITS = {
        "/admin/login": 64 * 1024,
        "/student/login": 64 * 1024,
        "/admin/assignments/import": 310 * 1024 * 1024,       # 路由上限 300MB zip
        "/admin/assignments/upload-attachment": 25 * 1024 * 1024,  # 20MB + 开销
        "/admin/workspace/teacher-upload": 25 * 1024 * 1024,   # 20MB + 开销
        "/admin/students/import": 25 * 1024 * 1024,            # 20MB + 开销
        "/admin/content-filter/upload": 10 * 1024 * 1024,      # 5MB + 开销
        "/student/workspace/upload": 60 * 1024 * 1024,         # 50MB + 开销
    }
    # 大文件上传不经过中间件整包预读（避免 20~300MB 全量缓存进内存，
    # 路由内部按 1MB 分块限长流式写入磁盘；这里仅做 Content-Length 快速拒绝）。
    _STREAM_PATHS = frozenset({
        "/admin/assignments/import",
        "/admin/assignments/upload-attachment",
        "/admin/workspace/teacher-upload",
        "/admin/students/import",
        "/student/workspace/upload",
    })

    def __init__(self, app):
        self.app = app

    @staticmethod
    async def _send_413(scope, send, limit) -> None:
        body = json.dumps({"detail": f"请求体过大（最大 {limit} 字节）"}).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        origin = None
        for k, v in scope.get("headers") or []:
            if k == b"origin":
                origin = v.decode("latin-1")
                break
        if origin:
            if _origins_list == ["*"]:
                headers.append((b"access-control-allow-origin", b"*"))
            elif origin in _origins_list:
                headers.append((b"access-control-allow-origin", origin.encode()))
                headers.append((b"vary", b"Origin"))
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method") or "GET"
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return
        ctype = ""
        for k, v in scope.get("headers") or []:
            if k == b"content-type":
                ctype = v.decode("latin-1").lower()
                break
        is_audio_upload = path == "/v1/audio/transcriptions" and ctype.startswith("multipart/form-data")
        is_admin_student = path.startswith("/admin/") or path.startswith("/student/")
        if not (is_admin_student or is_audio_upload):
            await self.app(scope, receive, send)
            return
        stream_mode = False
        if is_audio_upload:
            limit = 30 * 1024 * 1024
        elif path in self._EXACT_LIMITS:
            limit = self._EXACT_LIMITS[path]
            stream_mode = path in self._STREAM_PATHS
        else:
            # admin 10MB / student 5MB，与既有 _limit_body 依赖（student 5MB）一致
            limit = 10 * 1024 * 1024 if path.startswith("/admin/") else 5 * 1024 * 1024
        # Content-Length 快速拒绝
        for k, v in scope.get("headers") or []:
            if k == b"content-length":
                try:
                    if int(v) > limit:
                        return await self._send_413(scope, send, limit)
                except ValueError:
                    pass  # 非法 Content-Length：交由下方流式计数/路由兜底
                break
        if stream_mode or is_audio_upload:
            # 大文件流式上传：不预读整包（路由内部有分块限长）
            await self.app(scope, receive, send)
            return
        # 流式预读计数（超限直接 413；上限 ≤10MB，缓存安全）
        total = 0
        body_parts = []
        while True:
            msg = await receive()
            if msg["type"] == "http.request":
                chunk = msg.get("body") or b""
                total += len(chunk)
                if total > limit:
                    return await self._send_413(scope, send, limit)
                body_parts.append(chunk)
                if not msg.get("more_body", False):
                    break
            else:  # http.disconnect 等：交下游处理
                return await self.app(scope, receive, send)
        full_body = b"".join(body_parts)
        delivered = False

        async def wrapped_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app(scope, wrapped_receive, send)


app.add_middleware(_JsonBodyLimitMiddleware)


class _FrameProtectMiddleware:
    """响应头中间件：安全响应头兜底（直跑 uvicorn / 不经 nginx 时）。

    - text/html：补 X-Frame-Options: SAMEORIGIN（防点击劫持；nginx 层已有，
      直跑路径此前缺失）
    - 所有响应：补 X-Content-Type-Options: nosniff 与 Referrer-Policy
      （V6.3 安全审查；已存在同名头时不重复添加）
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def wrapped_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                names = set()
                ctype = b""
                for k, v in headers:
                    lk = k.lower()
                    names.add(lk)
                    if lk == b"content-type":
                        ctype = v
                if ctype.startswith(b"text/html") and b"x-frame-options" not in names:
                    headers.append((b"x-frame-options", b"SAMEORIGIN"))
                if b"x-content-type-options" not in names:
                    headers.append((b"x-content-type-options", b"nosniff"))
                if b"referrer-policy" not in names:
                    headers.append((b"referrer-policy", b"strict-origin-when-cross-origin"))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, wrapped_send)


app.add_middleware(_FrameProtectMiddleware)


@app.exception_handler(Exception)
async def _global_exc(request: Request, exc: Exception):
    if isinstance(exc, KeyError):
        logging.warning("缺少字段: %s", exc)
        return JSONResponse(status_code=400, content={"detail": "请求参数不完整"})
    # 生产环境只记录异常消息（不打印完整堆栈，避免异常消息中的服务器路径
    # 等内部信息进入日志；开发环境保留完整堆栈便于排查）
    if settings.ENV == "production":
        logging.warning("Unhandled error: %s", exc)
    else:
        logging.exception("Unhandled error")
    # 生产环境不泄露内部异常类型
    detail = "服务内部错误" if settings.ENV == "production" else f"服务内部错误：{type(exc).__name__}"
    return JSONResponse(status_code=500, content={"detail": detail})


app.include_router(admin_auth.router)
app.include_router(admin_classes.router)
app.include_router(admin_students.router)
app.include_router(admin_models.router)
app.include_router(admin_usage.router)
app.include_router(admin_assignments.router)
app.include_router(admin_python_bank.router)
app.include_router(admin_workspace.router)
app.include_router(admin_collab.router)
app.include_router(admin_attendance.router)
app.include_router(student_auth.router)
app.include_router(student_keys.router)
app.include_router(student_workspace.router)
app.include_router(student_assignments.router)
app.include_router(student_notebook.router)
app.include_router(student_collab.router)
app.include_router(student_python_bank.router)
app.include_router(proxy.router)


def _metrics_allowed(request: Request) -> bool:
    """/api/metrics 访问控制（V4.4.3 修复：原无鉴权，公网暴露可被任意拉取）。

    放行条件（任一满足）：
    1. 客户端 IP（经 TRUSTED_PROXY_IPS 可信代理校验）∈ METRICS_ALLOWED_IPS；
       METRICS_ALLOWED_IPS 留空时回退到 TRUSTED_PROXY_IPS（默认仅本机回环）。
    2. 携带有效的管理员 Bearer token（浏览器调试/脚本抓取用）。
    返回 False 时调用方应拒绝（403）。
    """
    # 1) IP 白名单（支持单个 IP 与 CIDR 网段，如 10.0.0.0/8）
    def _ip_matches(ip: str, candidates: list[str]) -> bool:
        for c in candidates:
            if "/" in c:
                try:
                    import ipaddress
                    if ipaddress.ip_address(ip) in ipaddress.ip_network(c, strict=False):
                        return True
                except ValueError:
                    continue
            elif ip == c:
                return True
        return False

    from utils import get_client_ip
    ip = get_client_ip(request)
    allowed = [i.strip() for i in (settings.METRICS_ALLOWED_IPS or "").split(",") if i.strip()]
    if not allowed:
        allowed = [i.strip() for i in settings.TRUSTED_PROXY_IPS.split(",") if i.strip()]
    if _ip_matches(ip, allowed):
        return True
    # 2) 管理员 Bearer token 兜底（不依赖 Depends，便于在普通端点内校验）
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        try:
            from auth import decode_token, _check_token_version
            from database import get_db
            payload = decode_token(auth[7:].strip())
            if payload.get("role") == "admin":
                admin = get_db()["admins"].find_one({"username": payload.get("sub")})
                if admin:
                    _check_token_version(payload, admin.get("token_version", 0))
                    return True
        except Exception:
            pass
    return False


@app.get("/api/metrics")
def metrics(request: Request):
    """Prometheus 文本格式监控指标（无第三方依赖）。

    访问控制：IP 白名单（METRICS_ALLOWED_IPS，默认回退 TRUSTED_PROXY_IPS 仅本机）
    或管理员 Bearer token。Prometheus 抓取请配置 METRICS_ALLOWED_IPS。
    """
    if not _metrics_allowed(request):
        raise HTTPException(403, "无权访问监控指标")
    from metrics import render
    from fastapi.responses import Response
    return Response(render(), media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/api/health")
async def health():
    """健康检查：探测 MongoDB 连通性（修复：原仅返回 ok，DB 宕机时
    nginx/容器健康检查仍通过，编排层不会触发重启，故障不可见）。"""
    import asyncio as _health_asyncio
    try:
        from database import get_db
        db = get_db()
        # 修复（终审）：健康检查不再受全局 client socketTimeoutMS=20s 拖累——
        # Mongo 半死（连接建立但请求挂起）时编排层健康检查会挂满 20 秒、
        # 叠加编排层自身超时判定。包 2 秒硬超时，超时即按不可达处理
        # （ping 在独立线程执行，不阻塞事件循环；全局 client 配置保持不变，
        # 业务请求仍享 20s 超时，不影响正常请求）。
        await _health_asyncio.wait_for(
            _health_asyncio.to_thread(db.command, "ping"), timeout=2.0)
    except Exception:
        logger.exception("健康检查失败：MongoDB 不可达")
        raise HTTPException(503, "MongoDB 不可达")
    return {"status": "ok"}


# ── 协作 WebSocket 端点 ──
from fastapi import WebSocket, Query as QueryParam
from collab_hub import hub


@app.websocket("/ws/collab")
async def websocket_collab(
    ws: WebSocket,
    token: str = QueryParam(...),
):
    """学生协作 WebSocket 连接。"""
    # Origin 头校验：拒绝跨站 WebSocket 连接（CSWSH 防护）
    # 浏览器在跨站 WebSocket 请求中总会携带 Origin，缺失即视为非浏览器请求
    origin = ws.headers.get("origin", "")
    if origin:
        allowed_env = settings.ALLOWED_ORIGINS.strip()
        if allowed_env:
            # 配置了白名单：必须严格匹配
            allowed = [o.strip() for o in allowed_env.split(",") if o.strip()]
            if origin not in allowed:
                logger.warning("WebSocket Origin 拒绝: %s", origin)
                await ws.close(code=4003, reason="跨域请求被拒绝")
                return
        else:
            # 未配置白名单：回退到同源校验（Origin 的 host 必须与 Host 头一致）
            host = ws.headers.get("host", "")
            try:
                from urllib.parse import urlparse
                o_host = urlparse(origin).netloc.lower()
                # 去除两端空白；Origin 形如 https://host[:port]
                if not o_host or o_host != host.lower():
                    logger.warning("WebSocket 同源校验失败: origin=%s host=%s", origin, host)
                    await ws.close(code=4003, reason="跨域请求被拒绝")
                    return
            except Exception:
                logger.warning("WebSocket Origin 解析失败: %s", origin)
                await ws.close(code=4003, reason="跨域请求被拒绝")
                return
    # 先 accept（FastAPI 要求 accept 后才能 close/send）
    await ws.accept()

    # 验证 token：仅接受 60 秒短效 WS 握手票（修复 H4：登录 JWT 不再出现在 URL）。
    # 修复：删除 decode_token(JWT) 直连兼容路径——JWT 经 URL 传递会在浏览器历史/
    # Referer/中间代理中泄露（nginx 日志虽已脱敏，浏览器侧不可控），
    # 且过期 JWT 与短效票并存使时效校验形同虚设
    try:
        import time as _ws_time
        from utils import parse_signed_token
        # 终审修复（P2）：删除 payload["role"]="student" 强制覆盖——它使下方
        # role 校验恒真（死代码）。握手票仅由学生端 /ws-ticket 签发（含
        # get_current_student 依赖），票内不含 role 字段，身份约束天然成立；
        # 保留覆盖行会让未来新增角色/票载荷时角色字段被直接信任。
        payload = parse_signed_token("ws", token)
        # 校验 WS 握手票过期字段（签发端设置 60 秒有效）——
        # 不验时效则截获的票可无限期重放
        if _ws_time.time() > int(payload.get("e", 0) or 0):
            await ws.close(code=4001, reason="握手票已过期")
            return
    except Exception:
        await ws.close(code=4001, reason="认证失败")
        return

    student_id = payload.get("sub", "")
    # 查询学生信息
    from database import get_db
    from bson import ObjectId
    from bson.errors import InvalidId
    db = get_db()
    try:
        student = db["students"].find_one({"_id": ObjectId(student_id)})
    except (InvalidId, TypeError):
        await ws.close(code=4003, reason="学生账号无效")
        return
    if not student or not student.get("is_active", True):
        await ws.close(code=4003, reason="学生账号无效")
        return
    # 令牌吊销校验：版本号与账号最新版本不一致即拒绝（与 get_current_student 一致）
    from auth import _check_token_version
    try:
        _check_token_version(payload, student.get("token_version", 0))
    except Exception:
        await ws.close(code=4001, reason="登录状态已失效，请重新登录")
        return
    # V5.1 审查修复（P3）：单机登录对 WS 握手票生效——票内 sid 与账号当前
    # 会话不一致（他机已登录/老师已重置）时拒绝。此前只验 token_version 不验
    # sid：被挤下线的设备在 60 秒票有效期内仍可建立 WS 长连（此后不再复查），
    # 单机登录在协作长连接上形同虚设。与 get_current_student 的 sid 校验同口径
    # （仅 SINGLE_DEVICE_LOGIN=1 时强制；旧票缺 sid 字段时跳过，保持兼容）。
    from services.login_session import single_device_enabled as _sd_enabled
    _tok_sid = payload.get("sid")
    if _tok_sid and _sd_enabled():
        _cur_sid = (student.get("session") or {}).get("session_id")
        if _cur_sid != _tok_sid:
            await ws.close(code=4001, reason="该账号已在其他机器登录或登录状态已被重置，请重新登录")
            return

    student_name = student.get("name", "")
    class_id = str(student.get("class_id", ""))

    if not hub._check_collab_enabled(student_id):
        await ws.close(code=4003, reason="协作功能已关闭")
        return

    # 交给 hub 处理
    await hub.handle_websocket(ws, student_id, student_name, class_id)


_public_settings_cache = {"ts": 0.0, "base_url": ""}


@app.get("/api/public-settings")
def public_settings():
    # 多 worker 下 settings 内存值可能过期，从 .env 文件实时读取；
    # 60 秒 TTL 缓存避免每个请求都读文件
    import time as _t
    now = _t.time()
    if now - _public_settings_cache["ts"] < 60:
        return {"public_base_url": _public_settings_cache["base_url"]}
    base_url = settings.PUBLIC_BASE_URL or ""
    try:
        from config import ENV_FILE
        if ENV_FILE.exists():
            for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
                if line.startswith("PUBLIC_BASE_URL="):
                    base_url = line.split("=", 1)[1].strip() or ""
                    break
    except Exception:
        pass
    _public_settings_cache["ts"] = now
    _public_settings_cache["base_url"] = base_url
    return {"public_base_url": base_url}


# 静态托管前端
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if FRONTEND_DIR.exists():
    # 修复 M1：Starlette 1.3.1 的 StaticFiles 不支持 headers 参数，
    # 子类注入 Cache-Control（浏览器不再每次重新拉取 JS/CSS 大包）
    from starlette.staticfiles import StaticFiles as _StaticFiles

    class _CachedStaticFiles(_StaticFiles):
        def file_response(self, full_path, stat_result, scope, status_code=200):
            resp = super().file_response(full_path, stat_result, scope, status_code)
            # 审查 P2（性能）：lib/ 第三方库引用带 ?v= 版本戳（改动时递增），
            # 可安全长缓存 30 天；其余静态资源保持 1 天（首页由 / 路由
            # no-cache 提供，不受影响）
            _p = str(full_path).replace("\\", "/")
            _max_age = 2592000 if "/lib/" in _p else 86400
            resp.headers["Cache-Control"] = f"public, max-age={_max_age}"
            return resp

    # PPTist 静态资源（PPT 编辑器）- 先挂载，避免被 /static 拦截
    PPTIST_DIR = FRONTEND_DIR / "pptist"
    if PPTIST_DIR.exists():
        app.mount("/pptist", _CachedStaticFiles(directory=str(PPTIST_DIR), html=True), name="pptist")

    # 静态资源带缓存头（lib/ 目录长期缓存，其他短期缓存）
    app.mount("/static", _CachedStaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/favicon.ico")
    def favicon():
        return FileResponse(str(FRONTEND_DIR / "favicon.ico"), headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/")
    def root():
        return FileResponse(str(FRONTEND_DIR / "index.html"), headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    import uvicorn
    # V4.4.6（轻微项）+ 修复（P2）：worker 数逻辑与 gunicorn_conf.py 完全一致。
    # 终审七批（P1）：三处判定（本入口 / gunicorn_conf / cache / proxy_common）
    # 统一委托 utils.deployment_worker_count()——环境变量优先、deploy/.env 兜底，
    # 与限流额度均摊口径同源，不再各写一份：
    #   COLLAB_MODE=single（默认/空）→ 1 worker
    #   其余 → WEB_CONCURRENCY 或 WORKERS（1..16 截断，非法/缺省回退 4）
    from utils import deployment_worker_count
    _workers = deployment_worker_count()
    # access 日志脱敏已移至 lifespan 启动期（_attach_access_log_sanitizer），
    # 覆盖本入口 / -m uvicorn（NSSM）/ gunicorn 全部启动路径与所有 worker 进程
    uvicorn.run(
        "main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=False,
        workers=_workers,
    )
