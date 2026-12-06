"""代理 - 原生协议透传（V5.1）：/messages（Anthropic，Claude Code 用）与
/responses（OpenAI Responses，Codex 用）。

学生在 Claude Code / Codex 中把 Base URL 指向本平台、API Key 填虚拟密钥即可：
- Claude Code：ANTHROPIC_BASE_URL=http://服务器/  ANTHROPIC_API_KEY=sk-ant-…
  （x-api-key 头鉴权，请求 POST /v1/messages，含 tools/thinking 等全部字段）
- Codex：base_url=http://服务器/v1，wire_api="responses"

透传不做协议转换（tools/tool_use 等复杂结构原样往返），因此要求目标模型的
api_format 与入站协议一致：/messages → anthropic；/responses → openai。
鉴权、模型授权、学生 RPM/每小时次数、屏蔽词、上游并发/QPS、TPM/TPD token
配额（预扣+按实际 usage 结算）、用量与对话审计与 /chat/completions 同口径；
上游错误体经脱敏后回传（防密钥泄露）。
"""
import asyncio
import codecs
import json
import threading
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from config import settings, upstream_api_key
from database import get_db
from services.content_filter import check_texts_cached
from services.token_counter import count_tokens
from utils import (CLAUDE_CODE_SYSTEM_PREFIX, normalize_client_profile,
                   detect_endpoint_protocol, merge_anthropic_beta)
from .proxy_chat import _redact_upstream_msg
from .proxy_common import (
    logger,
    _auth_student, _check_model,
    _check_rate_limit, _check_hourly_limit,
    _rollback_rate_limit, _rollback_hourly_limit,
    _get_student_sem, _get_rate_config, _get_client_ip,
    _resolve_upstream_url, _read_body_limited,
    _get_shared_client, _fast_acquire_upstream,
    _sse_response, _log_usage_and_conversation,
    _get_tpm_bucket, _check_daily_token_limit,
    _rollback_daily_token_limit, _adjust_daily_token_limit,
)

router = APIRouter(tags=["proxy"])

# Claude Code 单次请求携带完整上下文 + 工具定义，常见 200KB~3MB
_MAX_PASSTHROUGH_BODY = 16 * 1024 * 1024
_MAX_NONSTREAM_RESPONSE = 16 * 1024 * 1024
_FORWARD_HEADERS = ("anthropic-version", "anthropic-beta")


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                t = p.get("text") or p.get("input_text") or ""
                if isinstance(t, str):
                    parts.append(t)
        return " ".join(parts)
    return ""


def _last_user_text(body: dict, kind: str) -> str:
    """提取最后一条用户输入（审计摘要用）。"""
    if kind == "messages":
        for m in reversed(body.get("messages") or []):
            if isinstance(m, dict) and m.get("role") == "user":
                txt = _text_of(m.get("content"))
                if txt.strip():
                    return txt
        return ""
    inp = body.get("input")
    if isinstance(inp, str):
        return inp
    if isinstance(inp, list):
        for m in reversed(inp):
            if isinstance(m, dict) and m.get("role") == "user":
                txt = _text_of(m.get("content"))
                if txt.strip():
                    return txt
    return ""


def _block_texts(content: Any):
    """展开一个 content 值中的全部文本（字符串 / text 类块 / tool_result 嵌套）。"""
    if isinstance(content, str):
        yield content
        return
    if not isinstance(content, list):
        return
    for part in content:
        if isinstance(part, str):
            yield part
        elif isinstance(part, dict):
            t = part.get("text") or part.get("input_text") or part.get("output_text")
            if isinstance(t, str):
                yield t
            if part.get("type") == "tool_result":
                yield from _block_texts(part.get("content"))


def _all_forwarded_texts(body: dict, kind: str) -> list[str]:
    """请求中所有会被转发上游的文本（屏蔽词检查用，V5.1.1 审查修复）。

    与 /chat/completions 的 check_messages 同口径——全部角色、全部轮次：原实现
    只检查最后一条用户输入，把违规内容放进更早轮次 / system / 工具结果即可绕过
    过滤（该绕过面在对话路径早已封堵，透传端点是 V5.1 新增时遗漏）。
    """
    texts: list[str] = []
    if kind == "messages":
        texts.extend(_block_texts(body.get("system")))
        for m in body.get("messages") or []:
            if isinstance(m, dict):
                texts.extend(_block_texts(m.get("content")))
    else:
        if isinstance(body.get("instructions"), str):
            texts.append(body["instructions"])
        inp = body.get("input")
        if isinstance(inp, str):
            texts.append(inp)
        elif isinstance(inp, list):
            for item in inp:
                if isinstance(item, dict):
                    texts.extend(_block_texts(item.get("content")))
                    if isinstance(item.get("output"), str):
                        texts.append(item["output"])
    return texts


def _inject_claude_code_system(body: dict) -> None:
    """claude_code 标识的渠道要求首个 system 块为 Claude Code 声明。"""
    sys_val = body.get("system")
    if isinstance(sys_val, str):
        if sys_val.startswith(CLAUDE_CODE_SYSTEM_PREFIX):
            return
        blocks = [{"type": "text", "text": sys_val}] if sys_val else []
    elif isinstance(sys_val, list):
        first = sys_val[0] if sys_val else None
        if isinstance(first, dict) and str(first.get("text", "")).startswith(CLAUDE_CODE_SYSTEM_PREFIX):
            return
        blocks = list(sys_val)
    else:
        blocks = []
    body["system"] = [{"type": "text", "text": CLAUDE_CODE_SYSTEM_PREFIX}] + blocks


def _upstream_url_for(kind: str, model_config: dict) -> tuple[str, dict]:
    url, headers = _resolve_upstream_url(model_config)
    if model_config.get("full_url"):
        # V5.3：完整 URL 模式——地址原样使用，不做协议端点转换
        return url, headers
    if kind == "responses":
        _u = url.rstrip("/")
        proto = detect_endpoint_protocol(_u)
        if proto == "openai_responses":
            url = _u
        elif _u.endswith("/chat/completions"):
            url = _u[: -len("/chat/completions")] + "/responses"
        else:
            url = _u + "/responses"
    return url, headers


def _prepare_messages_body(body: dict, model_config: dict, profile: str) -> dict:
    """Anthropic 请求体规范化：补 max_tokens（协议必填），claude_code 渠道注入声明。"""
    if not body.get("max_tokens"):
        try:
            _mt = int(model_config.get("max_tokens") or 0)
        except (TypeError, ValueError):
            _mt = 0
        body["max_tokens"] = _mt if _mt > 0 else 8192
    if normalize_client_profile(profile) == "claude_code":
        _inject_claude_code_system(body)
    return body


class _UsageTracker:
    """从 SSE 流中提取 usage 与输出文本（Anthropic / Responses 两种事件格式）。"""

    def __init__(self, kind: str):
        self.kind = kind
        self.input_tokens = 0
        self.output_tokens = 0
        self.failed = False
        self.completed = False
        self.text_parts: list[str] = []
        self._text_bytes = 0
        self._buf = ""
        self._dec = codecs.getincrementaldecoder("utf-8")("replace")

    def feed(self, chunk: bytes) -> None:
        self._buf += self._dec.decode(chunk)
        if len(self._buf) > 4 * 1024 * 1024:  # 异常超长单行：放弃解析，不影响透传
            self._buf = ""
            return
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                self.consume(json.loads(payload))
            except Exception:
                continue

    def _add_text(self, t) -> None:
        if isinstance(t, str) and t and self._text_bytes < 2 * 1024 * 1024:
            self.text_parts.append(t)
            self._text_bytes += len(t)

    def consume(self, obj: dict) -> None:
        if not isinstance(obj, dict):
            return
        t = obj.get("type", "")
        if t in ("error", "response.failed") or obj.get("error"):
            self.failed = True
        if t in ("message_stop", "response.completed", "response.incomplete"):
            self.completed = True
        if self.kind == "messages":
            if t == "message_start":
                u = (obj.get("message") or {}).get("usage") or {}
                self.input_tokens = int(u.get("input_tokens") or 0) + int(
                    u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                self.output_tokens = int(u.get("output_tokens") or 0)
            elif t == "message_delta":
                u = obj.get("usage") or {}
                if u.get("output_tokens") is not None:
                    self.output_tokens = int(u.get("output_tokens") or 0)
                if u.get("input_tokens"):
                    # 部分中转站在 message_delta 才给出真实输入用量（message_start 为占位值）
                    self.input_tokens = int(u.get("input_tokens") or 0)
            elif t == "content_block_delta":
                self._add_text((obj.get("delta") or {}).get("text"))
        else:
            if t == "response.output_text.delta":
                self._add_text(obj.get("delta"))
            elif t in ("response.completed", "response.incomplete"):
                u = (obj.get("response") or {}).get("usage") or {}
                self.input_tokens = int(u.get("input_tokens") or 0)
                self.output_tokens = int(u.get("output_tokens") or 0)

    def consume_full(self, data: dict) -> None:
        """非流式完整响应。"""
        u = data.get("usage") or {}
        if self.kind == "messages":
            self.input_tokens = (int(u.get("input_tokens") or 0)
                                 + int(u.get("cache_read_input_tokens") or 0)
                                 + int(u.get("cache_creation_input_tokens") or 0))
            self.output_tokens = int(u.get("output_tokens") or 0)
            for b in data.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text":
                    self._add_text(b.get("text"))
        else:
            self.input_tokens = int(u.get("input_tokens") or 0)
            self.output_tokens = int(u.get("output_tokens") or 0)
            for item in data.get("output") or []:
                if isinstance(item, dict):
                    for c in item.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "output_text":
                            self._add_text(c.get("text"))

    @property
    def text(self) -> str:
        return "".join(self.text_parts)


def _error_body(kind: str, status: int, msg: str) -> dict:
    if kind == "messages":
        etype = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
                 404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error"}.get(
                 status, "api_error")
        return {"type": "error", "error": {"type": etype, "message": msg}}
    return {"error": {"message": msg, "type": "invalid_request_error" if status < 500 else "server_error",
                      "code": status}}


def _redact_upstream_error_body(raw: bytes, kind: str, status: int) -> bytes:
    """错误响应只保留标准错误结构，绝不透传 headers/debug 等任意上游字段。"""
    # 错误正文可能在任意字段回显未知格式的供应商凭据。对原生透传失败采用固定
    # 提示；真实请求的成功内容、tools 与 thinking 块不受影响。
    return json.dumps(_error_body(kind, status, f"上游服务返回错误（HTTP {status}），请联系老师检查配置"),
                      ensure_ascii=False).encode("utf-8")


async def _safe_sse_chunks(resp, tracker, kind):
    """按 SSE 事件转发；HTTP 200 中的 error 事件同样不回传原始错误字段。"""
    buf = b""
    async for chunk in resp.aiter_bytes():
        buf += chunk
        buf = buf.replace(b"\r\n", b"\n")
        while b"\n\n" in buf:
            frame, buf = buf.split(b"\n\n", 1)
            payload = b"\n".join(line[5:].lstrip() for line in frame.split(b"\n") if line.startswith(b"data:"))
            try:
                obj = json.loads(payload)
            except (ValueError, UnicodeDecodeError):
                obj = None
            if isinstance(obj, dict) and (obj.get("type") in ("error", "response.failed") or obj.get("error")):
                tracker.failed = True
                safe = _redact_upstream_error_body(payload, kind, 502)
                yield b"event: error\ndata: " + safe + b"\n\n"
                return
            tracker.feed(frame + b"\n\n")
            yield frame + b"\n\n"
        if len(buf) > 4 * 1024 * 1024:
            raise HTTPException(502, "上游流式事件过大")
    if buf.strip():
        # 未闭合事件不能作为完整成功响应或原样泄露未知错误体。
        tracker.failed = True


# ── count_tokens 端点限流（V5.1 审查修复，P3）──
# 该端点为纯本地估算（不打上游），但原实现无任何限流，学生可高频刷该端点
# 消耗 DB 认证查询与 tiktoken CPU。进程内滑动窗口足够（非 AI 请求、不占
# 学生 RPM 预算）；多 worker 下配额按 worker 数近似放大，属可接受折中。
_COUNT_TOKENS_MAX_PER_MINUTE = 30
_ct_times: dict[str, list] = {}
_ct_lock = threading.Lock()


def _check_count_tokens_rate(student_id: str) -> None:
    """count_tokens 每学生每分钟最多 30 次；超限抛 429。"""
    now = time.time()
    with _ct_lock:
        window = _ct_times.setdefault(student_id, [])
        window[:] = [ts for ts in window if now - ts < 60.0]
        if not window:
            # 空闲键惰性回收（与 student_collab._check_ws_ticket_rate 同思路）
            _ct_times.pop(student_id, None)
            window = _ct_times.setdefault(student_id, [])
        if len(window) >= _COUNT_TOKENS_MAX_PER_MINUTE:
            raise HTTPException(429, "操作过于频繁，请稍后再试")
        window.append(now)


async def _passthrough(request: Request, database, kind: str):
    expected_format = "anthropic" if kind == "messages" else "openai"
    try:
        s, vk = await _auth_student(request, database)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=_error_body(kind, e.status_code, str(e.detail)))
    try:
        minute_key = await _check_rate_limit(database, s["id"])
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=_error_body(kind, e.status_code, str(e.detail)))
    try:
        hour_key = await _check_hourly_limit(database, s["id"])
    except HTTPException as e:
        await _rollback_rate_limit(database, s["id"], minute_key)
        return JSONResponse(status_code=e.status_code, content=_error_body(kind, e.status_code, str(e.detail)))

    async def _local_fail(status: int, msg: str):
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        return JSONResponse(status_code=status, content=_error_body(kind, status, msg))

    try:
        body: dict[str, Any] = await _read_body_limited(request, _MAX_PASSTHROUGH_BODY)
        model_id = body.get("model")
        if not model_id or not isinstance(model_id, str):
            raise HTTPException(400, "缺少 model 字段")
        if kind == "messages" and not isinstance(body.get("messages"), list):
            raise HTTPException(400, "messages 必须为列表")
        model_config = await _check_model(database, model_id)
        # V6.0：同名模型跨厂商时，平台内 model_id 为别名，上游用真实模型名
        _upstream_mid = str(model_config.get("upstream_model_id") or model_id)
        if body.get("model") != _upstream_mid:
            body["model"] = _upstream_mid
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
    except HTTPException as e:
        return await _local_fail(e.status_code, str(e.detail))

    fmt = model_config.get("api_format", "openai")
    if kind == "responses":
        # V5.3：/responses 透传同时接受 openai 与 openai_responses 两种声明
        fmt_ok = fmt in ("openai", "openai_responses")
    else:
        fmt_ok = fmt == expected_format
    if not fmt_ok:
        hint = ("该模型不是 Anthropic 格式，Claude Code 请改用管理员配置为「Anthropic 兼容格式」的模型"
                if kind == "messages" else
                "该模型不是 OpenAI / Responses 格式，Codex 请改用管理员配置为「OpenAI 兼容格式」"
                "或「OpenAI Responses 格式」的模型")
        return await _local_fail(400, hint)

    user_text = _last_user_text(body, kind)
    # V5.1.1 审查修复（P2）：检查全部转发文本（带已检缓存，历史轮次只检一次）
    fr = await asyncio.to_thread(check_texts_cached, _all_forwarded_texts(body, kind), "chat")
    if fr and fr.blocked:
        logger.info("透传内容过滤拦截: student=%s, category=%s", s["id"], fr.category_label)
        return await _local_fail(400, fr.wrong_text)

    if kind == "messages":
        _prepare_messages_body(
            body, model_config,
            model_config.get("client_profile") or getattr(settings, "UPSTREAM_CLIENT_PROFILE", "") or "")

    # ── TPM/TPD 预扣（V5.1 审查修复，P2）：透传与 /chat/completions 同口径 ──
    # 原实现只限 RPM/每小时次数（按"次"计），长上下文透传请求（Claude Code 单次
    # 常见 200KB~3MB）可绕过全局每分钟/每日 token 上限，消耗不受限的上游费用。
    # 预扣按序列化请求体估算（含 tools/system/历史），结束后按实际 usage 结算：
    # 失败归还全部预扣，成功修正差额（与 proxy_chat 的预扣/结算模式一致）。
    # V5.1.1 性能：TPM/TPD 均未启用（默认 0=不限）时跳过对整个请求体的 tiktoken
    # 计数——透传体常见 1~3MB（上限 16MB），全量编码每请求耗 0.3~2s CPU 而结果
    # 仅用于配额预扣；审计的 prompt tokens 另取上游 usage / 最后一条用户输入。
    _tpm_on = await asyncio.to_thread(_get_rate_config, "max_upstream_tpm", 0)
    _tpd_on = await asyncio.to_thread(_get_rate_config, "max_upstream_tpd", 0)
    prompt_tokens = (await asyncio.to_thread(count_tokens, json.dumps(body, ensure_ascii=False))
                     if (_tpm_on or _tpd_on) else 0)
    tpm_bucket = None
    tpm_precharged = False
    day_key = None
    try:
        tpm_bucket = await _get_tpm_bucket()
        await tpm_bucket.acquire(prompt_tokens)
        tpm_precharged = True
        day_key = await _check_daily_token_limit(database, prompt_tokens)
    except HTTPException as e:
        # TPM/TPD 上限拒绝发生在请求发往上游之前：归还已预扣额度，
        # 并回退学生 RPM/hourly 预占（与 proxy_chat 的本地限流回退一致）
        if tpm_precharged and tpm_bucket is not None:
            await tpm_bucket.refund(prompt_tokens)
        if day_key:
            await _rollback_daily_token_limit(database, day_key, prompt_tokens)
        return await _local_fail(e.status_code, str(e.detail))

    is_stream = body.get("stream") is True
    url, headers = _upstream_url_for(kind, model_config)
    for h in _FORWARD_HEADERS:
        v = request.headers.get(h)
        if not v:
            continue
        if h == "anthropic-beta" and h in headers:
            # V5.3：模型级 beta 头与客户端自带 beta 合并（原"已存在即跳过"会
            # 丢弃客户端值；claude_code 渠道的客户端 beta 同样需要带上）
            headers[h] = merge_anthropic_beta(headers.get(h, ""), v.split(","))
        elif h not in headers:
            headers[h] = v
    headers["Accept"] = "text/event-stream" if is_stream else "application/json"

    sem = await _get_student_sem(s["id"])
    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
    client_ip = _get_client_ip(request)
    audit_messages = [{"role": "user", "content": f"[{kind} via {request.headers.get('user-agent', '')[:60]}] "
                                                  f"{user_text[:4000]}"}]
    tracker = _UsageTracker(kind)

    _tokens_settled = False

    async def _settle_tokens(ok: bool) -> None:
        """按实际 usage 结算 TPM/TPD 预扣（失败全额归还/成功修正差额；幂等）。"""
        nonlocal _tokens_settled
        if _tokens_settled:
            return
        _tokens_settled = True
        if ok:
            actual = ((tracker.input_tokens or prompt_tokens)
                      + (tracker.output_tokens or await asyncio.to_thread(count_tokens, tracker.text)))
            delta = actual - prompt_tokens
            if day_key and delta:
                await _adjust_daily_token_limit(database, day_key, delta)
            if tpm_precharged and tpm_bucket is not None:
                excess = prompt_tokens - actual
                if excess > 0:
                    await tpm_bucket.refund(excess)
        else:
            if tpm_precharged and tpm_bucket is not None:
                await tpm_bucket.refund(prompt_tokens)
            if day_key:
                await _rollback_daily_token_limit(database, day_key, prompt_tokens)

    async def _audit(ok: bool, err: str | None = None):
        p_t = tracker.input_tokens or await asyncio.to_thread(count_tokens, user_text)
        c_t = tracker.output_tokens
        await _log_usage_and_conversation(
            database, s["id"], s.get("name", ""), s.get("class_id", 0), s.get("class_name", ""),
            vk["id"], client_ip, model_id, audit_messages,
            tracker.text if ok else (err or ""), p_t, c_t,
            error=None if ok else (err or "上游错误"), log_usage=ok,
        )

    client = _get_shared_client(float(upstream_timeout))

    if not is_stream:
        upstream_sem = None
        try:
            async with sem:
                upstream_sem = await _fast_acquire_upstream()
                try:
                    req = client.build_request("POST", url, json=body, headers=headers)
                    resp = await client.send(req, stream=True)
                    chunks, total = [], 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_NONSTREAM_RESPONSE:
                            await resp.aclose()
                            await _audit(False, "上游响应过大，已拒绝")
                            await _settle_tokens(False)
                            return JSONResponse(status_code=413,
                                                content=_error_body(kind, 413, "上游响应过大，已拒绝"))
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                    await resp.aclose()
                except httpx.HTTPError as e:
                    logger.warning("透传上游异常(%s): %s", kind, e)
                    await _audit(False, "上游服务异常，请稍后重试")
                    await _settle_tokens(False)
                    return JSONResponse(status_code=502, content=_error_body(kind, 502, "上游服务异常，请稍后重试"))
        except BaseException:
            # V5.1.1 审查修复（P3）：意外异常（客户端断连、取消等）同样归还 TPM/TPD
            # 预扣（幂等，已结算时跳过）——与 /chat/completions 的 finally 归还对齐
            await _settle_tokens(False)
            raise
        finally:
            if upstream_sem is not None:
                upstream_sem.release()
        ctype = resp.headers.get("content-type", "application/json")
        if resp.status_code >= 400:
            await _audit(False, f"上游 HTTP {resp.status_code}")
            await _settle_tokens(False)
            raw = _redact_upstream_error_body(raw, kind, resp.status_code)
            ctype = "application/json"
        else:
            try:
                tracker.consume_full(json.loads(raw.decode("utf-8")))
            except Exception:
                pass
            await _audit(True)
            await _settle_tokens(True)
        return Response(content=raw, status_code=resp.status_code, media_type=ctype.split(";")[0])

    async def stream_gen():
        upstream_sem = None
        resp = None
        ok = False
        err = None
        async with sem:
            try:
                upstream_sem = await _fast_acquire_upstream()
                req = client.build_request("POST", url, json=body, headers=headers)
                resp = await client.send(req, stream=True)
                if resp.status_code >= 400:
                    err = f"上游 HTTP {resp.status_code}，请联系老师检查配置"
                    logger.warning("透传上游错误(%s): HTTP %s", kind, resp.status_code)
                    await _settle_tokens(False)
                    safe = _redact_upstream_error_body(b"", kind, resp.status_code)
                    yield b"event: error\ndata: " + safe + b"\n\n"
                    return
                async for chunk in _safe_sse_chunks(resp, tracker, kind):
                    yield chunk
                ok = tracker.completed and not tracker.failed
                if not ok:
                    err = "上游流式响应失败或未正常结束"
            except (httpx.HTTPError, HTTPException) as e:
                err = "上游服务异常，请稍后重试"
                logger.warning("透传流式上游异常(%s): %s", kind, e)
                await _settle_tokens(False)
                yield (f"event: error\ndata: {json.dumps(_error_body(kind, 502, err), ensure_ascii=False)}\n\n").encode()
            finally:
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                if upstream_sem is not None:
                    upstream_sem.release()
                # 幂等结算：成功按实际 usage 修正，失败/中断全额归还（此处兜底，
                # 上方各失败分支已提前结算时直接跳过）
                await _settle_tokens(ok)
                try:
                    await _audit(ok, err)
                except Exception:
                    logger.exception("透传审计写入失败")

    return _sse_response(stream_gen())


@router.post("/messages")
async def anthropic_messages(request: Request, database=Depends(get_db)):
    return await _passthrough(request, database, "messages")


@router.post("/messages/count_tokens")
async def anthropic_count_tokens(request: Request, database=Depends(get_db)):
    """Claude Code 在压缩上下文前调用；本地估算，不消耗上游次数。"""
    try:
        s, _vk = await _auth_student(request, database)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=_error_body("messages", e.status_code, str(e.detail)))
    # V5.1 审查修复（P3）：轻量限流（30 次/分钟）——原实现无任何限制，
    # 高频刷该端点会持续消耗 DB 认证查询与 tiktoken CPU
    try:
        _check_count_tokens_rate(s["id"])
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=_error_body("messages", e.status_code, str(e.detail)))
    try:
        body = await _read_body_limited(request, _MAX_PASSTHROUGH_BODY)
    except HTTPException as e:
        return JSONResponse(status_code=e.status_code, content=_error_body("messages", e.status_code, str(e.detail)))
    text = json.dumps({k: body.get(k) for k in ("system", "messages", "tools")}, ensure_ascii=False)
    return {"input_tokens": await asyncio.to_thread(count_tokens, text)}


@router.post("/responses")
async def openai_responses(request: Request, database=Depends(get_db)):
    return await _passthrough(request, database, "responses")
