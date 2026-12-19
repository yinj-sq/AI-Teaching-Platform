"""沙箱执行 worker 服务（V4.4.6 容器隔离方案）。

部署形态：独立沙箱容器（见 docker-compose.yml 的 sandbox 服务），后端经
SANDBOX_URL 转发学生代码到此执行。容器侧 OS 级隔离（与 run_code_sandbox
的进程内补丁构成纵深防御）：

- 不挂载任何业务卷（deploy/.env、data/ 均不可见），环境变量不含任何密钥；
- 根文件系统 read-only + /tmp tmpfs，容器内唯一可写区域是执行临时目录；
- 非 root 用户 + cap_drop ALL + no-new-privileges，逃逸进程面极小；
- 独立内部网络（sandbox_internal），仅 backend 可达，无外网能力。

仅监听内部端口（默认 8081），不对外发布。共享密钥 SANDBOX_AUTH 通过
X-Sandbox-Auth 头校验（可选，网络已隔离，建议设置随机串）。
"""
import asyncio
import hmac
import json
import logging
import os
import sys
import threading
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request

from utils_sandbox import run_code_sandbox

logger = logging.getLogger("sandbox_worker")

app = FastAPI(title="Sandbox Worker", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)

# 并发子进程上限：沙箱执行是资源大户，超出排队等待（后端路由层另有
# 20 次/分钟/学生的限流，此处防容器内进程数量失控）。
_SANDBOX_SEM = threading.BoundedSemaphore(2)
# V6.3 审查：排队也必须限长，否则 run_in_executor 无界队列会在课堂并发时
# 堆积任务，前端 httpx timeout 超时后积压任务仍继续消耗 CPU。
_MAX_INFLIGHT = max(2, min(int(os.environ.get("SANDBOX_MAX_INFLIGHT", "10") or 10), 64))
_INFLIGHT = 0
_INFLIGHT_LOCK = threading.Lock()

# 请求体大小上限（终审修复）：与后端 routers/proxy_common._read_body_limited
# 默认值一致。沙箱容器资源受限，超大 JSON 直连调用可打爆容器内存。
_MAX_BODY_BYTES = 2 * 1024 * 1024


async def _read_body_limited(request: Request, max_bytes: int = _MAX_BODY_BYTES) -> dict:
    """读取并解析 JSON 请求体，限制大小（风格对齐 routers/proxy_common._read_body_limited）。

    终审修复：原 /run 由 FastAPI 直接解析请求体——无大小上限，直连沙箱
    容器的调用可提交数百 MB JSON 打爆容器内存。先按 Content-Length 快速
    拒绝，再流式读取计数——chunked 传输（无 Content-Length）同样受限。
    超限抛 413，非法 JSON 抛 400。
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


def _check_auth(x_sandbox_auth: Optional[str]) -> None:
    """共享密钥校验：密钥缺失时已在启动阶段 fail-closed（见模块末尾），此处仅比对。"""
    expected = os.environ.get("SANDBOX_AUTH", "")
    # 终审修复：恒定时间比较（hmac.compare_digest）——原直接 != 比较按长度
    # 逐字节短路，可被时序侧信道逐字符探测密钥。统一转 bytes 避免
    # compare_digest 对非 ASCII str 抛 TypeError；None/空串直接拒绝。
    if not x_sandbox_auth or not hmac.compare_digest(
            x_sandbox_auth.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(403, "沙箱鉴权失败")


@app.post("/run")
async def run_code(request: Request, x_sandbox_auth: Optional[str] = Header(default=None)) -> dict:
    """执行学生代码并返回结果（与 run_code_sandbox 返回结构一致）。"""
    _check_auth(x_sandbox_auth)
    # 终审修复：请求体经 _read_body_limited 读取（大小上限 2MB）——
    # 原由 FastAPI 直接解析 body，无大小限制
    payload = await _read_body_limited(request)
    code = (payload or {}).get("code")
    stdin_text = (payload or {}).get("stdin") or ""
    if not isinstance(code, str) or not code.strip():
        raise HTTPException(400, "代码不能为空")
    if len(code) > 50_000:
        raise HTTPException(413, "代码过长（最大 50000 字符）")
    # 修复（终审）：stdin 限长（64KB）——容器模式防资源耗尽（后端路由层已校验，
    # 此处为容器侧独立防线，直连 worker 的调用同样被拦截）
    if len(stdin_text) > 64 * 1024:
        raise HTTPException(413, "标准输入过长（最大 65536 字符）")
    try:
        timeout = max(1, min(int(payload.get("timeout") or 10), 30))
    except (TypeError, ValueError):
        timeout = 10
    trace = payload.get("trace") is True

    # 在独立线程中执行（run_code_sandbox 是同步阻塞调用），信号量控制并发进程数
    global _INFLIGHT
    with _INFLIGHT_LOCK:
        if _INFLIGHT >= _MAX_INFLIGHT:
            raise HTTPException(429, "沙箱繁忙，请稍后重试")
        _INFLIGHT += 1
    loop = asyncio.get_running_loop()

    def _run() -> dict:
        global _INFLIGHT
        try:
            with _SANDBOX_SEM:
                return run_code_sandbox(
                    code, stdin_text=stdin_text, timeout=timeout, prefix="sandbox_", trace=trace
                )
        finally:
            with _INFLIGHT_LOCK:
                _INFLIGHT = max(0, _INFLIGHT - 1)

    return await loop.run_in_executor(None, _run)


@app.get("/health")
async def health() -> dict:
    """容器健康检查：进程存活即可（无外部依赖）。"""
    return {"ok": True}


# 终审修复（P2-02）：fail-closed——SANDBOX_AUTH 未配置时拒绝启动。
# 容器部署（docker compose）必填随机串；缺失说明配置被破坏，放行会静默
# 变成无鉴权服务（若后端同样缺失则双双裸奔），故宁可启动失败。
if not os.environ.get("SANDBOX_AUTH"):
    logger.error("SANDBOX_AUTH 未配置：沙箱 worker 拒绝启动（容器部署必须配置随机串）")
    sys.exit(1)
