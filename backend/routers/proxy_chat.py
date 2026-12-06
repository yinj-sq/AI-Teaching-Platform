"""代理 - 模型列表与聊天补全（/models + /chat/completions）。

从原 proxy.py 拆分：OpenAI 兼容（含流式），支持 Anthropic 格式转换、
屏蔽词过滤、LLM 响应缓存、TPM/TPD 限流与上游请求排队/重试。
"""
import asyncio
import codecs
import hashlib
import json
import re
import time as _time_module
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from config import settings, upstream_api_key
from database import get_db
from models import to_dict
from cache import llm_cache, model_cache
from services.token_counter import estimate_messages_tokens, count_tokens
from metrics import inc as _metrics_inc
from services.content_filter import check_messages
from utils import effective_chat_protocol
from .proxy_common import (
    logger,
    _auth_student, _check_model,
    _check_rate_limit, _check_hourly_limit,
    _rollback_rate_limit, _rollback_hourly_limit,
    _check_daily_token_limit, _rollback_daily_token_limit, _adjust_daily_token_limit,
    _get_tpm_bucket, _get_rate_config,
    _get_student_sem, _get_client_ip, _resolve_upstream_url,
    _get_shared_client, _upstream_stream_request, _upstream_request_limited,
    _fast_acquire_upstream, _fast_acquire_upstream_stream, _collect_ticket, _mark_ticket_cancelled,
    _get_upstream_sem,
    _sse_response, _make_llm_cache_key, _log_usage_and_conversation,
)

router = APIRouter(tags=["proxy"])

# 终审修复（P2-3）：流式响应文本累计上限（16MB）——completion_parts 为内存
# 驻留的文本副本（用于缓存写入与用量统计），上游异常流无限吐字时以此封顶
# 内存增长；超限后停止累积、优雅结束 SSE 流并记录日志，不抛异常。
_MAX_STREAM_ACCUM_BYTES = 16 * 1024 * 1024
# 终审修复（P2）：Anthropic 流式单行缓冲上限——anthropic_buf 只在出现 \n
# 时消费，上游异常流吐超长单行（无换行）时缓冲无界增长打爆内存。超限清空
# 缓冲并结束流（与 _MAX_STREAM_ACCUM_BYTES 同型防御：优雅收尾不抛异常）。
_MAX_ANTHROPIC_BUF_BYTES = 2 * 1024 * 1024
# V5.3 审查修复（P2）：Responses 的单行事件可能很大（response.completed 携带
# 完整 output），2MB 上限会整段丢弃并丢失 usage——单独放宽到 16MB
_MAX_RESPONSES_BUF_BYTES = 16 * 1024 * 1024


def _redact_upstream_msg(text: str) -> str:
    """抹除上游错误消息中的密钥/凭证类片段后再回传学生（P1：防内部信息泄露）。

    部分上游（尤其国内聚合平台）在错误响应中回显请求头/Authorization 片段，
    学生可借此探测供应商内部配置。白名单字段提取之外，再做模式抹除兜底。
    """
    if not text:
        return text
    text = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-***", text)
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._\-]{8,}", "Bearer ***", text)
    text = re.sub(r"(?i)(x-api-key|authorization|api[-_ ]?key)\s*[:=]?\s*\S{6,}", r"\1: ***", text)
    return text


def _friendly_upstream_msg(text: str) -> str:
    """把上游典型渠道错误映射为学生可操作的友好提示（V5.3 补）。

    1M 上下文错误（HTTP 400「1m 上下文已经全量可用，请启用 1m 上下文后重试」）：
    Anthropic 中转渠道要求请求携带 anthropic-beta: context-1m-2025-08-07 才放行，
    学生无法自行修复——提示找老师勾选模型开关。
    渠道级错误（new-api 系：Service Unavailable / 负载已经达到上限 /
    get_channel_failed / no available channel，HTTP 可能为 500/503）：
    统一提示"渠道暂不可用"，避免把原始 JSON 直接甩给学生。
    其余原文返回（调用方已脱敏）。
    """
    if not text:
        return text
    low = text.lower()
    if "1m 上下文" in text or "1m context" in low:
        return ("该模型的上游渠道要求启用 1M 上下文：请老师登录管理后台，"
                "编辑该模型并勾选「启用 1M 上下文」")
    if ("service unavailable" in low or "负载已经达到上限" in text
            or "get_channel_failed" in low or "no available channel" in low
            or "负载已满" in text):
        return "上游 AI 渠道暂不可用（繁忙或维护中），请稍后重试；若持续出现，请联系老师检查渠道"
    return text


def _busy_or_unavailable_msg(status: int, text: str) -> str:
    """429/503 的细分提示：区分「上游限流」与「渠道不可用/维护」（V5.3 补）。

    实测 anyrouter 等 new-api 系中转站：渠道满载/离线时返回 503 +
    {"error":{"message":"Service Unavailable","type":"error"},"type":"error"}
    （Anthropic 形状）或 "负载已经达到上限"（get_channel_failed）——
    与"当前使用人数较多"（平台侧上游限流重试后的 429/503）处置不同：
    前者不是人多，是渠道问题，提示联系老师检查渠道。
    """
    low = (text or "").lower()
    # V5.3 审查修复（P2）：渠道不可用关键词与 _friendly_upstream_msg 保持同一集合
    # （one-api 的 no available channel、负载已满在 429/503 与 500 两种状态同口径）
    if status == 503 and ("service unavailable" in low or "负载已经达到上限" in text
                          or "get_channel_failed" in low or "no available channel" in low
                          or "负载已满" in text):
        return "上游 AI 渠道暂不可用（繁忙或维护中），请稍后重试；若持续出现，请联系老师检查渠道"
    return "当前使用人数较多，请稍后重试"


def _forbidden_hint(body_text: str, api_format: str) -> str:
    """上游 403 的诊断提示（V5.1）：区分网关拦截（Cloudflare/WAF HTML 页）与权限不足。

    实测：仅开放 Claude Code 渠道的中转站只放行 /v1/messages，/v1/chat/completions
    在 Cloudflare 层按路径直接 403（任何 UA 均无效）。
    """
    low = (body_text or "")[:4000].lower()
    if "cloudflare" in low or "<html" in low or "attention required" in low:
        if api_format != "anthropic":
            return ("上游网关拦截了 OpenAI 格式请求（HTTP 403）：该渠道可能仅开放 Anthropic /v1/messages"
                    "（Claude Code 专用中转站常见）。请老师在「模型管理」中将该模型的 API 协议格式改为"
                    "「Anthropic 兼容格式」，或使用「连通性测试」确认")
        return ("上游网关拦截了请求（HTTP 403）：请老师在「模型管理」中为该模型选择合适的"
                "「客户端标识」（如 Claude Code 专用渠道），或使用「连通性测试」排查")
    return "上游 API 权限不足，请联系老师检查配置"


def _content_text(content) -> str:
    """提取消息 content 的纯文本（字符串 / text 块列表）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "\n".join(parts)
    return ""


def _to_responses_body(orig_body: dict, messages: list, model_id: str,
                       model_config: dict, is_stream: bool) -> dict:
    """OpenAI Chat Completions 请求体 → OpenAI Responses API 请求体（V5.3）。

    最小范围：纯文本消息。system/developer 消息合并为顶层 instructions；
    tools/function_call 不转换（平台聊天场景无工具调用；Codex 工具流请走
    /v1/responses 透传路径，原生往返）。max_tokens/max_completion_tokens
    映射为 max_output_tokens（缺省回退模型配置 max_tokens）；stop/n 等
    Chat 专属采样参数在 Responses 语义不同，直接丢弃。
    """
    instructions: list[str] = []
    input_items: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content", "")
        if role in ("system", "developer"):
            text = _content_text(content)
            if text:
                instructions.append(text)
            continue
        if role not in ("user", "assistant"):
            role = "user"
        part_type = "output_text" if role == "assistant" else "input_text"
        if isinstance(content, str):
            if content:
                input_items.append({"role": role, "content": content})
        elif isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, str) and p:
                    parts.append({"type": part_type, "text": p})
                elif isinstance(p, dict) and isinstance(p.get("text"), str) and p.get("text"):
                    parts.append({"type": part_type, "text": p["text"]})
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    # V5.3 审查修复（P2）：图片块映射为 Responses 的 input_image，
                    # 原实现静默丢弃——模型"看不见图"却不报错
                    _iu = p.get("image_url")
                    _u = _iu.get("url") if isinstance(_iu, dict) else _iu
                    if isinstance(_u, str) and _u:
                        parts.append({"type": "input_image", "image_url": _u})
            if parts:
                input_items.append({"role": role, "content": parts})
    # V5.3 审查修复（P2）：显式不存储（Responses 默认 store=true，学生对话
    # 不应在上游长期留存）
    out: dict = {"model": model_id, "input": input_items, "stream": is_stream, "store": False}
    if instructions:
        out["instructions"] = "\n\n".join(instructions)
    for _k in ("temperature", "top_p"):
        if orig_body.get(_k) is not None:
            out[_k] = orig_body[_k]
    _max = orig_body.get("max_tokens")
    if _max is None:
        _max = orig_body.get("max_completion_tokens")
    if _max is None:
        try:
            _mt = int(model_config.get("max_tokens") or 0)
        except (TypeError, ValueError):
            _mt = 0
        _max = _mt if _mt > 0 else None
    if _max is not None:
        out["max_output_tokens"] = _max
    return out


def _responses_parse_full(data: dict) -> tuple[str, int, int, str]:
    """非流式 Responses 响应 → (正文, prompt_tokens, completion_tokens, finish_reason)。

    usage 字段缺失时 token 计数返回 0（调用方按其保留值兜底）。
    """
    text = ""
    items = data.get("output")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for c in item.get("content") or []:
                if (isinstance(c, dict) and c.get("type") == "output_text"
                        and isinstance(c.get("text"), str)):
                    text += c["text"]
    if not text and isinstance(data.get("output_text"), str):
        text = data["output_text"]
    usage = data.get("usage") or {}
    try:
        p_t = int(usage.get("input_tokens") or 0)
    except (TypeError, ValueError):
        p_t = 0
    try:
        c_t = int(usage.get("output_tokens") or 0)
    except (TypeError, ValueError):
        c_t = 0
    finish = "stop"
    if data.get("status") == "incomplete" and \
            ((data.get("incomplete_details") or {}).get("reason") in ("max_output_tokens", "length")):
        finish = "length"
    return text, p_t, c_t, finish


# ── TPM/TPD 预扣的归还与结算 ──
# 预扣发生在请求发往上游之前（按估算 prompt tokens）；请求结束后必须按实际消耗结算：
#   - 失败路径（上游 4xx/5xx、httpx 连接异常、流式中断、LLM 缓存命中）：归还全部预扣
#   - 成功路径：按上游实际 usage 修正差额（prompt 估算差 + completion tokens）
# 否则预扣永不归还 → TPD 虚高 / TPM 桶额度持续流失，学生被本地限流误伤。
# 并发安全：TPD 预扣增量已原子化，$inc 减量与之对称；TPM 桶内归还带锁且封顶。
async def _refund_token_precharges(database, day_key, tpm_bucket, tpm_precharged: bool, prompt_tokens: int) -> None:
    """失败路径统一归还 TPM/TPD 预扣（上游错误、连接异常、流式中断、缓存命中）。

    终审口径说明（P2-4）：流式中断/客户端断连时全额归还——上游实际可能已消耗
    部分 token，全局 TPD 计数会低于真实上游消耗。方向"宁低勿高、不误伤学生"，
    属有意取舍。
    """
    if tpm_precharged and tpm_bucket is not None:
        await tpm_bucket.refund(prompt_tokens)
    if day_key:
        await _rollback_daily_token_limit(database, day_key, prompt_tokens)


async def _settle_token_precharges(database, day_key, tpm_bucket, tpm_precharged: bool,
                                   prompt_tokens: int, actual_prompt: int, actual_completion: int) -> None:
    """成功路径按上游实际 usage 结算 TPM/TPD 预扣。

    - TPD：修正差额 = (实际 prompt + completion) - 预扣估算（completion 计入）
    - TPM：归还 预扣 - 实际用量 的多余部分（实际用量 ≥ 预扣时不归还）
    """
    delta = (actual_prompt + actual_completion) - prompt_tokens
    if day_key and delta:
        await _adjust_daily_token_limit(database, day_key, delta)
    if tpm_precharged and tpm_bucket is not None:
        excess = prompt_tokens - (actual_prompt + actual_completion)
        if excess > 0:
            await tpm_bucket.refund(excess)


@router.get("/models")
async def list_models(request: Request, database=Depends(get_db)):
    await _auth_student(request, database)
    # 终审修复（P2-7）：模型列表复用 model_cache 做 60s TTL 缓存——原实现每次
    # 请求都全量查库；管理员增删改/切换模型时 admin_models.py 已对
    # model:list:* 前缀执行失效广播，本 key（model:list:student）随之自动失效，
    # 无需学生侧自建失效逻辑（模式与 admin_models.py 列表缓存一致）。
    def _load_active_models():
        rows = list(database["model_configs"].find({"is_active": True}))
        seen, data = set(), []
        for m in rows:
            m_dict = to_dict(m)
            if m_dict["model_id"] in seen:
                continue
            seen.add(m_dict["model_id"])
            data.append({"id": m_dict["model_id"], "object": "model", "owned_by": m_dict.get("provider", "")})
        return data

    # 终审九批（P3）：factory 内为同步 pymongo 查询（每 60s TTL 失效一次），且
    # TTLCache.get_or_set 的 SENTINEL 占位期轮询为 time.sleep——全部移入线程池，
    # 避免 async 事件循环被阻塞（模型表小、影响概率低，属惯例性合规修复）。
    data = await asyncio.to_thread(model_cache.get_or_set, "model:list:student", _load_active_models, 60)
    return {"object": "list", "data": data}
@router.post("/chat/completions")
async def chat_completions(request: Request, database=Depends(get_db)):
    s, vk = await _auth_student(request, database)
    # 预占时记录 minute_key/hour_key：回滚必须按原窗口键精确回退（跨分钟/跨小时请求
    # 失败时按当前时刻重算会回滚到错误窗口，见 proxy_common._rollback_rate_limit）
    minute_key = await _check_rate_limit(database, s["id"])
    # P1 终审修复：hourly 检查原在 try 外——hourly 超限抛 429 时下方 except 的
    # minute 回滚不执行，预占残留（每分钟 +1 灌满分钟桶，误伤后续正常请求）。
    # _check_hourly_limit 超限时已自回滚 hourly 计数，此处仅补回滚 minute 预占。
    try:
        hour_key = await _check_hourly_limit(database, s["id"])
    except HTTPException:
        await _rollback_rate_limit(database, s["id"], minute_key)
        raise

    try:
        # V4.4.6：请求体大小限制（≤2MB，防登录学生内存 DoS）
        from .proxy_common import _read_body_limited
        body: dict[str, Any] = await _read_body_limited(request)
        model_id = body.get("model")
        if not model_id:
            raise HTTPException(400, "缺少 model 字段")
        model_config = await _check_model(database, model_id)
        # V6.0：实际发给上游的模型名（同名模型跨厂商时靠 model_id 别名区分）
        upstream_mid = str(model_config.get("upstream_model_id") or model_id)
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
        messages = body.get("messages", [])
        # 终审修复（V4.4.7）：messages 非列表时下方 check_messages 抛 TypeError
        # → 500，且 try 块外抛错时 108-109 行预占的 RPM/hourly 计数不会回滚。
        # 在此（try 块内）校验：失败统一走本地参数校验回滚路径。
        if not isinstance(messages, list):
            raise HTTPException(400, "messages 必须为列表")
    except HTTPException:
        # 仅本地参数校验类失败（请求尚未发往上游）回滚学生 RPM/hourly 计数；
        # 上游 429/5xx/超时/连接错误不回滚（保留计数，防止"失败即回滚"绕过配额）
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    # 终审修复（P3）：字符串 "false" 不应判为流式（bool("false")==True 会误走流式分支）
    # 大小写归一：str 值统一 lower() 判定，覆盖 "TRUE"/"True"/"true" 等变体
    _stream_raw = body.get("stream")
    is_stream = _stream_raw is True or str(_stream_raw).lower() in ("1", "true")

    # 屏蔽词过滤：检查用户最后一条消息。终审九批（P2）：check_messages 对全部
    # 消息做 177 个关键词子串 + 约 30 条正则的纯 CPU 扫描（请求体上限 2MB），
    # 同步执行会阻塞事件循环——单 worker 部署下全站停顿，移入线程池。
    filter_result = await asyncio.to_thread(check_messages, messages, scene="chat")
    if filter_result and filter_result.blocked:
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        logger.info("内容过滤拦截: student=%s, category=%s, matched=%s",
                     s["id"], filter_result.category_label, filter_result.matched_term)
        if is_stream:
            # 流式：返回单条 SSE 事件
            async def _blocked_stream():
                yield f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': filter_result.wrong_text}, 'finish_reason': 'stop'}]}, ensure_ascii=False)}\n\n".encode()
                yield b"data: [DONE]\n\n"
            return _sse_response(_blocked_stream())
        else:
            return JSONResponse(content={
                "choices": [{"index": 0, "message": {"role": "assistant", "content": filter_result.wrong_text}, "finish_reason": "stop"}],
                "filtered": True,
                "filter_category": filter_result.category_label,
            })

    # 终审修复（P2-9）：tiktoken 估算对长对话可能阻塞 1 秒以上，移入线程池
    prompt_tokens = await asyncio.to_thread(estimate_messages_tokens, messages)

    # ── TPM 令牌桶预扣 + TPD 每日 token 上限检查 ──
    # 命中全局 TPM/TPD 上限时需回退此前预占的学生 RPM/每小时计数器，
    # 否则被拒的请求会白白消耗学生个人配额（与下方失败路径的回退模式一致）。
    # 预扣后所有路径都必须归还/结算（失败与缓存命中归还，成功按实际 usage 修正），
    # 否则 TPD/TPM 预扣永不归还导致虚高（见 _refund/_settle_token_precharges）。
    tpm_bucket = None
    tpm_precharged = False
    day_key = None
    try:
        # P2-12：令牌桶获取含 DB 配置读取，异步化（内部 to_thread）
        tpm_bucket = await _get_tpm_bucket()
        await tpm_bucket.acquire(prompt_tokens)
        tpm_precharged = True
        day_key = await _check_daily_token_limit(database, prompt_tokens)
    except HTTPException:
        # TPM/TPD 上限拒绝发生在请求发往上游之前：归还已预扣的 TPM 额度，
        # 并回退学生 RPM/hourly 计数（本地限流类失败，非上游失败）
        await _refund_token_precharges(database, day_key, tpm_bucket, tpm_precharged, prompt_tokens)
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    # ── LLM 响应缓存：相同 prompt 命中缓存直接返回，减少上游请求 ──
    # 终审修复（P2-8）：默认开启（0→1）——缓存 key 已纳入 sid 与采样参数，
    # 命中时返回的模拟 SSE 流与真实流式响应同构（delta.content + finish_reason
    # + [DONE]），前端解析路径一致，无格式错配风险；管理员可在系统配置中关闭。
    client_ip = _get_client_ip(request)  # 缓存命中分支也写对话记录（审计）
    cache_enabled = await asyncio.to_thread(_get_rate_config, "llm_cache_enabled", 1)
    if cache_enabled:
        # V4.4.6（P1）：key 纳入影响输出的采样参数——相同 prompt 不同
        # temperature/max_tokens/top_p 等不再串缓存
        _sampling = {
            k: body.get(k)
            for k in ("temperature", "top_p", "max_tokens", "max_completion_tokens",
                      "presence_penalty", "frequency_penalty", "stop", "n", "seed")
            if body.get(k) is not None
        }
        # V5.3 审查修复（P2）：缓存 key 纳入协议/URL/1M 开关——切换协议或
         # 上游地址后不得命中旧协议的缓存
        _cache_model_key = (f"{model_id}|{model_config.get('api_format') or 'openai'}"
                            f"|{model_config.get('api_url') or ''}"
                            f"|{bool(model_config.get('enable_1m_context'))}")
        cache_key = _make_llm_cache_key(s["id"], _cache_model_key, messages, _sampling)
    else:
        cache_key = None
    if cache_key:
        cached_response = llm_cache.get(cache_key)
        if cached_response is None:
            _metrics_inc("llm_cache_misses_total")
        else:
            _metrics_inc("llm_cache_hits_total")
            logger.info("LLM 缓存命中: model=%s, key=%s", model_id, cache_key[:20])
            # 缓存命中未消耗上游 token：归还 TPM 预扣并回滚 TPD 预扣
            # （否则命中路径的预扣永不归还，TPD 逐次虚高）
            await _refund_token_precharges(database, day_key, tpm_bucket, tpm_precharged, prompt_tokens)
            # 终审修复（次数结算语义）：缓存命中 = AI 未实际执行请求——不算
            # 一次使用：回滚 RPM/hourly 预占（此前保留限流计数却又不写 usage_log，
            # 学生"次数被扣但使用记录里没有"的口径矛盾）
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)
            if is_stream:
                # 对话记录完整性：学生确实得到了一次 AI 回复（缓存=未花上游 token，
                # 计费口径不变——log_usage=False 不写 usage_log），审计留痕
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""), s.get("class_id", 0),
                    s.get("class_name", ""), vk["id"], client_ip, model_id,
                    messages, cached_response, prompt_tokens, 0, log_usage=False,
                )
                # 流式缓存命中：模拟流式输出
                async def _cached_stream():
                    yield f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': cached_response}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode()
                    yield f"data: {json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}, ensure_ascii=False)}\n\n".encode()
                    yield b"data: [DONE]\n\n"
                return _sse_response(_cached_stream())
            else:
                # 终审修复（P2-9）：count_tokens 对大文本可能阻塞 1 秒以上
                # （tiktoken 全量编码），缓存命中路径同样移入线程池，且只编码一次
                cached_tokens = await asyncio.to_thread(count_tokens, cached_response)
                # 同上：缓存命中写入对话审计，不写 usage_log（不算一次使用）
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""), s.get("class_id", 0),
                    s.get("class_name", ""), vk["id"], client_ip, model_id,
                    messages, cached_response, prompt_tokens, cached_tokens, log_usage=False,
                )
                return {
                    "id": f"chatcmpl-cache-{_time_module.time_ns()}",
                    "object": "chat.completion",
                    "model": model_id,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": cached_response}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": cached_tokens, "total_tokens": prompt_tokens + cached_tokens},
                    "cached": True,
                }

    api_format = model_config.get("api_format", "openai")
    # P2-12：信号量获取与超时配置读取均含 DB 往返，经 to_thread 移出事件循环
    sem = await _get_student_sem(s["id"])
    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)

    # V5.3 迭代：URL 解析含同步 DNS 校验（getaddrinfo），移出事件循环——
    # 单 worker 下上游域名 DNS 抖动时原实现会冻结全站请求
    url, extra_headers = await asyncio.to_thread(_resolve_upstream_url, model_config)
    headers = {
        **extra_headers,
        "Accept": "text/event-stream" if is_stream else "application/json",
    }

    # V5.3：有效协议——最终 URL 后缀（/responses、/messages）优先于 api_format
    proto = effective_chat_protocol(url, api_format)

    # ── Anthropic 格式：转换请求体 ──
    if proto == "anthropic":
        anthropic_messages = []
        system_parts = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "system":
                system_parts.append(str(content))
            elif role == "assistant":
                anthropic_messages.append({"role": "assistant", "content": content})
            else:
                anthropic_messages.append({"role": "user", "content": content})
        orig_temp = body.get("temperature")
        orig_max_tokens = body.get("max_tokens")
        model_max_tokens = model_config.get("max_tokens")
        if model_max_tokens is not None:
            try:
                model_max_tokens = int(model_max_tokens)
            except (TypeError, ValueError):
                model_max_tokens = None
        body = {
            "model": upstream_mid,
            "max_tokens": (
                orig_max_tokens
                if orig_max_tokens is not None
                else (model_max_tokens if model_max_tokens is not None else 8192)
            ),
            "messages": anthropic_messages,
            "stream": is_stream,
        }
        if system_parts:
            body["system"] = "\n\n".join(system_parts)
        if orig_temp is not None:
            body["temperature"] = orig_temp
        from utils import normalize_client_profile
        if normalize_client_profile(model_config.get("client_profile")
                                    or getattr(settings, "UPSTREAM_CLIENT_PROFILE", "")) == "claude_code":
            from .proxy_passthrough import _inject_claude_code_system
            _inject_claude_code_system(body)
    elif proto == "openai_responses":
        # V5.3：OpenAI Responses API——请求体转换为 input/instructions 形状
        body = _to_responses_body(body, messages, upstream_mid, model_config, is_stream)
    else:
        # V6.0：OpenAI 兼容协议原样转发，仅替换为上游真实模型名
        body["model"] = upstream_mid

    async def stream_gen():
        request_failed = False
        stream_ok = False  # 正常完成标志：False 时 finally 归还 TPM/TPD 预扣（含流式中断）
        completion_t = 0
        # 终审修复：流式上游 usage 实际值（OpenAI 兼容上游在最终 chunk 携带
        # usage 字段；可得时按实际值结算 TPM/TPD，否则沿用 completion 估算）
        usage_prompt: int | None = None
        usage_completion: int | None = None
        response_content = ""
        stream_err_msg = ""  # V5.3：Responses 错误事件消息（用于对话审计留痕）
        resp = None
        upstream_sem_held = None
        queue_ticket = None
        async with sem:
            try:
                # 低并发快速路径 / 高并发排队
                upstream_sem_held, queue_sse, queue_ticket = await _fast_acquire_upstream_stream()
                async for sse_line in queue_sse:
                    yield sse_line.encode()
                if upstream_sem_held is None:
                    # 高并发走排队系统，获取已分配的信号量
                    upstream_sem_held = _collect_ticket(queue_ticket)
                    if upstream_sem_held is None:
                        # P2-12：信号量获取含 DB 配置读取（to_thread 内部化）
                        upstream_sem_held = await _get_upstream_sem()
                        await upstream_sem_held.acquire()
                client = _get_shared_client(float(upstream_timeout))
                resp = await _upstream_stream_request(client, url, body, headers)
                if resp.status_code >= 400:
                    request_failed = True
                    if getattr(resp, "_quota_error", False):
                        # 终审修复（V4.4.7）：配额类 429 的响应体已在重试层
                        # （_upstream_stream_request）读取并 aclose()——此处
                        # aread() 必然抛异常落入通用兜底（学生只会看到"上游
                        # 服务异常"而非配额提示）。直接取回缓存属性用于日志，
                        # 不再读响应体；下方按 _quota_error 输出配额不足提示。
                        text = (getattr(resp, "_quota_body", b"") or b"").decode("utf-8", errors="ignore")
                    else:
                        text = (await resp.aread()).decode("utf-8", errors="ignore")
                    if resp.status_code in (429, 503):
                        if getattr(resp, "_quota_error", False):
                            # 上游配额/余额耗尽（insufficient_quota 等）：不是人多的限流，
                            # 重试已被跳过，明确提示学生找老师处理
                            msg = "服务商 API 配额/余额不足，请联系老师充值或更换 API Key"
                        else:
                            # V5.3 补：区分「上游限流」与「渠道不可用/维护」
                            # （new-api 系渠道满载时返回 503 Service Unavailable）
                            msg = _busy_or_unavailable_msg(resp.status_code, text)
                    else:
                        # 常见错误码给出友好中文提示（排查细节保留在 WARNING 日志）
                        if resp.status_code == 401:
                            msg = "上游 API Key 无效或已过期，请联系老师检查配置"
                        elif resp.status_code == 403:
                            msg = _forbidden_hint(text, proto)
                        else:
                            # 尝试从 JSON 中提取更友好的错误信息
                            msg = text[:500]
                            try:
                                err_obj = json.loads(text)
                                if isinstance(err_obj, dict):
                                    # OpenAI 格式: {"error": {"message": "...", "type": "..."}}
                                    if "error" in err_obj:
                                        e = err_obj["error"]
                                        # V5.3 审查修复（P2）：new-api 系常返回
                                        # {"error":"字符串"}——原 e.get 抛 AttributeError
                                        # 被外层吞掉，学生看到原始 JSON
                                        if isinstance(e, dict):
                                            msg = e.get("message") or json.dumps(e, ensure_ascii=False)[:500]
                                        else:
                                            msg = str(e)[:500]
                                    # Anthropic 格式: {"type": "error", "error": {"type": "...", "message": "..."}}
                                    elif err_obj.get("type") == "error":
                                        msg = err_obj.get("error", {}).get("message", msg)
                            except Exception:
                                pass
                            # 终审修复（P1）：抹除密钥/凭证类片段后再回传学生，
                            # 防止上游错误消息回显 Authorization/Key 等内部信息
                            msg = _friendly_upstream_msg(_redact_upstream_msg(msg))
                        # 诊断日志：401 时记录 Key 指纹与 request_id（排查多 worker 旧 Key 混用）
                        if resp.status_code == 401:
                            _req_id = ""
                            try:
                                _req_id = (json.loads(text) or {}).get("request_id", "")
                            except Exception:
                                pass
                            logger.warning(
                                "上游 401 认证失败(流式): model=%s url=%s key_fingerprint=%s request_id=%s",
                                model_id, url,
                                hashlib.sha256((upstream_api_key(model_config) or "").encode()).hexdigest()[:8],
                                _req_id,
                            )
                    # 配额类错误的响应体在重试层已消费，从缓存属性取回用于日志
                    if getattr(resp, "_quota_error", False):
                        log_text = (getattr(resp, "_quota_body", b"") or b"").decode("utf-8", errors="ignore")
                    else:
                        log_text = text
                    # 终审修复：上游响应正文可能回显用户对话/凭据片段，先脱敏再截断——
                    # 原实现直接记录 log_text[:500]，敏感内容（含回显的 Authorization、
                    # sk- 密钥等）会进服务端日志
                    logger.warning("upstream %s: %s", resp.status_code, _redact_upstream_msg(log_text)[:500])
                    # 对话记录完整性：上游 4xx/5xx 失败同样留痕——学生提交的对话
                    # 必须可在"对话记录"中查到（status=error 标记）；失败不算一次
                    # 使用，usage_log 不写（log_usage=False，计费口径不变）
                    await _log_usage_and_conversation(
                        database, s["id"], s.get("name", ""), s.get("class_id", 0),
                        s.get("class_name", ""), vk["id"], client_ip, model_id,
                        messages, msg, prompt_tokens, 0, error=msg, log_usage=False,
                    )
                    yield f"data: {json.dumps({'error': {'code': resp.status_code, 'message': msg}}, ensure_ascii=False)}\n\n".encode()
                    return
                completion_parts: list[str] = []
                # 终审修复（P2-3）：流式文本累计上限——completion_parts 为内存
                # 驻留副本（缓存写入/用量统计用），异常上游流无限吐字时以此封顶
                # 内存增长；超限后停止累积并优雅结束 SSE 流（不抛异常），缓存
                # 写入与用量统计降级为截断前内容。_accum_part 返回 False 表示截断。
                _accum_bytes = 0
                _accum_truncated = False

                def _accum_part(text: str) -> bool:
                    nonlocal _accum_bytes, _accum_truncated
                    if _accum_truncated:
                        return False
                    _accum_bytes += len(text.encode("utf-8", errors="ignore"))
                    if _accum_bytes > _MAX_STREAM_ACCUM_BYTES:
                        _accum_truncated = True
                        logger.warning("流式输出累计超过 %d 字节，已停止累积并结束流",
                                       _MAX_STREAM_ACCUM_BYTES)
                        return False
                    completion_parts.append(text)
                    return True

                if proto == "anthropic":
                    # Anthropic 流式：解析 event: / data: 行，转换为 OpenAI 格式
                    anthropic_buf = ""
                    anthropic_done = False
                    stop_reason = None
                    # 终审十七批（P2）：增量解码——原逐 chunk decode(errors="ignore")
                    # 会把被 TCP/TLS 分块切断的多字节 UTF-8 字符静默丢弃（实测 3 字节
                    # 汉字跨 chunk 边界即丢字，中文流式输出可见缺字）。增量解码器
                    # 自动缓存未完成的字节序列到下一个 chunk。
                    _anthropic_dec = codecs.getincrementaldecoder("utf-8")("replace")
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        anthropic_buf += _anthropic_dec.decode(chunk)
                        # P2：单行缓冲无界增长防御——上游吐超长单行（无 \n）时
                        # 缓冲无限膨胀。超限后清空缓冲并结束流（下方"处理缓冲区
                        # 剩余"为空自动跳过，finish + [DONE] 收尾路径优雅兜底）
                        if len(anthropic_buf) > _MAX_ANTHROPIC_BUF_BYTES:
                            logger.warning(
                                "Anthropic 流式单行缓冲超过 %d 字节，已截断并结束流",
                                _MAX_ANTHROPIC_BUF_BYTES)
                            anthropic_buf = ""
                            break
                        while "\n" in anthropic_buf:
                            line, anthropic_buf = anthropic_buf.split("\n", 1)
                            line = line.strip()
                            if not line:
                                continue
                            if line.startswith("event:"):
                                continue  # 跳过事件类型行
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if not payload:
                                continue
                            try:
                                obj = json.loads(payload)
                            except Exception:
                                continue
                            evt_type = obj.get("type", "")
                            if evt_type == "content_block_delta":
                                delta = obj.get("delta", {})
                                text = delta.get("text", "")
                                if text and not _accum_part(text):
                                    # 累计超限（≥16MB）：补 finish + [DONE] 优雅收尾
                                    oai = {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}
                                    yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                                    yield b"data: [DONE]\n\n"
                                    anthropic_done = True
                                    break
                                if text:
                                    oai = {"choices": [{"index": 0, "delta": {"content": text}}]}
                                    yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                            elif evt_type == "message_delta":
                                stop_reason = obj.get("delta", {}).get("stop_reason") or stop_reason
                            elif evt_type == "message_stop":
                                finish_reason = "length" if stop_reason == "max_tokens" else "stop"
                                oai = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]}
                                yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                                yield b"data: [DONE]\n\n"
                                anthropic_done = True
                                break
                            elif evt_type == "error":
                                request_failed = True
                                # 终审修复（P2-2）：Anthropic 错误事件消息同样经
                                # _redact_upstream_msg 脱敏（含 str(obj) 兜底路径）——
                                # 与 OpenAI 路径一致，防止错误内容回显密钥/凭证片段
                                err_msg = _redact_upstream_msg(obj.get("error", {}).get("message", str(obj)))
                                yield f"data: {json.dumps({'error': {'message': err_msg}}, ensure_ascii=False)}\n\n".encode()
                        if anthropic_done:
                            break
                    # 处理缓冲区剩余
                    if not anthropic_done and anthropic_buf.strip():
                        line = anthropic_buf.strip()
                        if line.startswith("data:"):
                            payload = line[5:].strip()
                            if payload:
                                try:
                                    obj = json.loads(payload)
                                    evt_type = obj.get("type", "")
                                    if evt_type == "content_block_delta":
                                        text = obj.get("delta", {}).get("text", "")
                                        if text:
                                            # P2-3：经累计上限检查（截断后不再累积）
                                            _accum_part(text)
                                            oai = {"choices": [{"index": 0, "delta": {"content": text}}]}
                                            yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                                    elif evt_type == "message_delta":
                                        stop_reason = obj.get("delta", {}).get("stop_reason") or stop_reason
                                except Exception:
                                    pass
                    if not anthropic_done:
                        finish_reason = "length" if stop_reason == "max_tokens" else "stop"
                        oai = {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]}
                        yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                        yield b"data: [DONE]\n\n"
                elif proto == "openai_responses":
                    # Responses 流式（V5.3）：解析 SSE 事件（response.output_text.delta /
                    # response.completed / response.failed），转换为 OpenAI SSE 帧。
                    # 增量解码与单行缓冲上限防御与 Anthropic 路径同型。
                    rsp_buf = ""
                    rsp_done = False
                    rsp_finish = "stop"
                    _rsp_dec = codecs.getincrementaldecoder("utf-8")("replace")
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        rsp_buf += _rsp_dec.decode(chunk)
                        if len(rsp_buf) > _MAX_RESPONSES_BUF_BYTES:
                            logger.warning(
                                "Responses 流式单行缓冲超过 %d 字节，已截断并结束流",
                                _MAX_RESPONSES_BUF_BYTES)
                            rsp_buf = ""
                            break
                        while "\n" in rsp_buf:
                            line, rsp_buf = rsp_buf.split("\n", 1)
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            payload = line[5:].strip()
                            if not payload or payload == "[DONE]":
                                continue
                            try:
                                obj = json.loads(payload)
                            except Exception:
                                continue
                            if not isinstance(obj, dict):
                                continue
                            evt = obj.get("type", "")
                            if evt == "response.output_text.delta":
                                text = obj.get("delta")
                                if not isinstance(text, str) or not text:
                                    continue
                                if not _accum_part(text):
                                    oai = {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}
                                    yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                                    yield b"data: [DONE]\n\n"
                                    rsp_done = True
                                    break
                                oai = {"choices": [{"index": 0, "delta": {"content": text}}]}
                                yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                            elif evt in ("response.completed", "response.incomplete"):
                                _r = obj.get("response") or {}
                                _u = _r.get("usage") or {}
                                if isinstance(_u.get("input_tokens"), int):
                                    usage_prompt = _u["input_tokens"]
                                if isinstance(_u.get("output_tokens"), int):
                                    usage_completion = _u["output_tokens"]
                                # SenseNova 等实现返回 "length"，OpenAI 规范为 "max_output_tokens"
                                if evt == "response.incomplete" and \
                                        ((_r.get("incomplete_details") or {}).get("reason") in ("max_output_tokens", "length")):
                                    rsp_finish = "length"
                                oai = {"choices": [{"index": 0, "delta": {}, "finish_reason": rsp_finish}]}
                                yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                                yield b"data: [DONE]\n\n"
                                rsp_done = True
                                break
                            elif evt in ("response.failed", "error") or obj.get("error"):
                                request_failed = True
                                err_obj = obj.get("error") if isinstance(obj.get("error"), dict) else None
                                err_msg = _friendly_upstream_msg(_redact_upstream_msg(
                                    (err_obj or {}).get("message")
                                    or str((obj.get("response") or {}).get("error") or obj)[:300]))
                                stream_err_msg = err_msg
                                yield f"data: {json.dumps({'error': {'message': err_msg}}, ensure_ascii=False)}\n\n".encode()
                                # V5.3 审查修复（P2）：错误帧已发出，不再补发 finish/[DONE]
                                rsp_done = True
                                break
                        if rsp_done:
                            break
                    # 处理缓冲区剩余（与 Anthropic 路径同型）
                    if not rsp_done and rsp_buf.strip():
                        line = rsp_buf.strip()
                        if line.startswith("data:"):
                            payload = line[5:].strip()
                            if payload and payload != "[DONE]":
                                try:
                                    obj = json.loads(payload)
                                    evt = obj.get("type", "") if isinstance(obj, dict) else ""
                                    if evt == "response.output_text.delta":
                                        text = obj.get("delta")
                                        if isinstance(text, str) and text:
                                            _accum_part(text)
                                            oai = {"choices": [{"index": 0, "delta": {"content": text}}]}
                                            yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                                    elif evt in ("response.completed", "response.incomplete"):
                                        _r = obj.get("response") or {}
                                        _u = _r.get("usage") or {}
                                        if isinstance(_u.get("input_tokens"), int):
                                            usage_prompt = _u["input_tokens"]
                                        if isinstance(_u.get("output_tokens"), int):
                                            usage_completion = _u["output_tokens"]
                                        if evt == "response.incomplete" and \
                                                ((_r.get("incomplete_details") or {}).get("reason") in ("max_output_tokens", "length")):
                                            rsp_finish = "length"
                                except Exception:
                                    pass
                    if not rsp_done:
                        oai = {"choices": [{"index": 0, "delta": {}, "finish_reason": rsp_finish}]}
                        yield f"data: {json.dumps(oai, ensure_ascii=False)}\n\n".encode()
                        yield b"data: [DONE]\n\n"
                else:
                    # OpenAI 流式：直接透传
                    oai_buf = ""
                    # 终审十七批（P2）：增量解码——同 Anthropic 路径，避免跨 chunk
                    # 丢字导致 LLM 缓存与 conversation_logs 内容缺失
                    _oai_dec = codecs.getincrementaldecoder("utf-8")("replace")
                    async for chunk in resp.aiter_bytes():
                        if _accum_truncated:
                            break
                        if not chunk:
                            continue
                        yield chunk
                        oai_buf += _oai_dec.decode(chunk)
                        try:
                            while "\n" in oai_buf:
                                line, oai_buf = oai_buf.split("\n", 1)
                                line = line.strip()
                                if not line.startswith("data:"):
                                    continue
                                payload = line[5:].strip()
                                if not payload or payload == "[DONE]":
                                    continue
                                obj = json.loads(payload)
                                delta = obj.get("choices", [{}])[0].get("delta", {})
                                text = delta.get("content") or delta.get("reasoning_content") or ""
                                if text and not _accum_part(text):
                                    break  # 累计超限：结束解析，下方补 [DONE] 收尾
                                _u = obj.get("usage") or {}
                                _up = _u.get("prompt_tokens")
                                _uc = _u.get("completion_tokens")
                                if isinstance(_up, int) and _up >= 0:
                                    usage_prompt = _up
                                if isinstance(_uc, int) and _uc >= 0:
                                    usage_completion = _uc
                        except Exception:
                            pass
                    if _accum_truncated:
                        # 终审修复（P2-3）：累计超限——此前内容已全部透传，补发
                        # [DONE] 优雅结束 SSE 流（与 Anthropic 路径对称，不抛异常）
                        yield b"data: [DONE]\n\n"
                    elif oai_buf.strip():
                        try:
                            line = oai_buf.strip()
                            if line.startswith("data:"):
                                payload = line[5:].strip()
                                if payload and payload != "[DONE]":
                                    obj = json.loads(payload)
                                    delta = obj.get("choices", [{}])[0].get("delta", {})
                                    text = delta.get("content") or delta.get("reasoning_content") or ""
                                    if text:
                                        _accum_part(text)
                                    _u = obj.get("usage") or {}
                                    _up = _u.get("prompt_tokens")
                                    _uc = _u.get("completion_tokens")
                                    if isinstance(_up, int) and _up >= 0:
                                        usage_prompt = _up
                                    if isinstance(_uc, int) and _uc >= 0:
                                        usage_completion = _uc
                        except Exception:
                            pass
                if request_failed:
                    # Anthropic 上游 error 事件已发出：不按成功结算（完成计数不完整），
                    # 直接结束，由 finally 按失败路径归还 TPM/TPD 预扣
                    # V5.3 审查修复（P2）：Responses 错误事件此前无对话审计留痕，
                    # 与 HTTP 4xx/连接异常路径口径对齐
                    if stream_err_msg:
                        try:
                            await _log_usage_and_conversation(
                                database, s["id"], s.get("name", ""), s.get("class_id", 0),
                                s.get("class_name", ""), vk["id"], client_ip, model_id,
                                messages, stream_err_msg, prompt_tokens, 0,
                                error=stream_err_msg, log_usage=False,
                            )
                        except Exception:
                            pass
                    return
                # P2-9：count_tokens 对截断上限内的大文本（可达 16MB）仍可能阻塞
                # 事件循环（tiktoken 全量编码），移入线程池执行
                completion_t = usage_completion if usage_completion is not None else await asyncio.to_thread(count_tokens, "".join(completion_parts))
                response_content = "".join(completion_parts)
                # ── 流式响应写入 LLM 缓存 ──
                # P2-3：累计超限（截断）时跳过缓存写入——只缓存完整无截断的响应
                if cache_key and response_content and not _accum_truncated:
                    llm_cache.set(cache_key, response_content)
                await _log_usage_and_conversation(
                    database,
                    s["id"],
                    s.get("name", ""),
                    s.get("class_id", 0),
                    s.get("class_name", ""),
                    vk["id"],
                    client_ip,
                    model_id,
                    messages,
                    response_content,
                    prompt_tokens,
                    completion_t,
                )
                stream_ok = True
            except httpx.HTTPError as e:
                request_failed = True
                logger.exception("upstream error")
                logger.warning("流式上游异常: %s", e)
                # 连接类失败同样留痕对话审计（学生提问到达上游的过程失败）
                try:
                    await _log_usage_and_conversation(
                        database, s["id"], s.get("name", ""), s.get("class_id", 0),
                        s.get("class_name", ""), vk["id"], client_ip, model_id,
                        messages, "上游服务异常，请稍后重试", prompt_tokens, 0,
                        error="上游服务异常，请稍后重试", log_usage=False,
                    )
                except Exception:
                    pass
                yield f"data: {json.dumps({'error': {'message': '上游服务异常，请稍后重试'}}, ensure_ascii=False)}\n\n".encode()
            except Exception as e:
                # 流式中断/解析等意外异常（如客户端断连中途取消、响应解析失败）：
                # 交由 finally 统一归还 TPM/TPD 预扣（stream_ok 保持 False）
                request_failed = True
                logger.exception("流式代理异常: %s", e)
            finally:
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                if upstream_sem_held is not None:
                    upstream_sem_held.release()
                elif queue_ticket is not None:
                    # 修复 H1：排队等待期间断连（协程被取消）时，
                    # _collect_ticket 不会执行——兜底回收上游槽位/标记取消
                    leftover = _collect_ticket(queue_ticket)
                    if leftover is not None:
                        leftover.release()
                    else:
                        _mark_ticket_cancelled(queue_ticket)
                if stream_ok:
                    # 终审修复：流式成功路径与非流式对称结算——上游 usage 可得时
                    # 按实际 prompt/completion 修正 TPM/TPD 预扣（归还多余预扣，
                    # 此前仅修正 TPD，TPM 按预扣全额计入导致配额提前耗尽）；
                    # 上游不返回 usage 时维持原行为（按 completion 修正 TPD）
                    if usage_prompt is not None and usage_completion is not None:
                        await _settle_token_precharges(database, day_key, tpm_bucket, tpm_precharged,
                                                       prompt_tokens, usage_prompt, usage_completion)
                    elif day_key and completion_t:
                        await _adjust_daily_token_limit(database, day_key, completion_t)
                else:
                    # 失败/中断：归还 TPM/TPD 预扣；学生 RPM/hourly 计数保留
                    # （终审口径说明：限流计数与"使用记录"分离——失败不写 usage_log
                    # （不算一次使用），但保留限流计数，防止"失败即重试"绕过个人与
                    # 全局配额；学生 hourly_remaining 因此会因失败请求略降，属防滥用
                    # 设计的预期行为而非计费误差）
                    await _refund_token_precharges(database, day_key, tpm_bucket, tpm_precharged, prompt_tokens)

    if is_stream:
        return _sse_response(stream_gen())

    non_stream_ok = False  # 正常返回标志：False 时 finally 归还 TPM/TPD 预扣（含断连/解析异常）
    p_t = prompt_tokens
    c_t = 0
    async with sem:
        # 低并发快速路径 / 高并发排队
        upstream_sem_held = None
        try:
            upstream_sem_held = await _fast_acquire_upstream()
            try:
                client = _get_shared_client(float(upstream_timeout))
                # 终审修复（V4.4.7）：非流式整块响应无大小上限——上游返回超大
                # JSON 时全量读入内存。改用带字节上限的流式读取（4MB，正常对话
                # 响应远低于此；超限抛 413 由 finally 归还 TPM/TPD 预扣）
                resp = await _upstream_request_limited(client, url, body, headers)
            except httpx.HTTPError as e:
                logger.warning("上游服务异常: %s", e)
                # 连接类失败留痕对话审计（见流式路径同注释）
                try:
                    await _log_usage_and_conversation(
                        database, s["id"], s.get("name", ""), s.get("class_id", 0),
                        s.get("class_name", ""), vk["id"], client_ip, model_id,
                        messages, "上游服务异常，请稍后重试", prompt_tokens, 0,
                        error="上游服务异常，请稍后重试", log_usage=False,
                    )
                except Exception:
                    pass
                raise HTTPException(502, "上游服务异常，请稍后重试")
            if resp.status_code >= 400:
                if resp.status_code in (429, 503):
                    if getattr(resp, "_quota_error", False):
                        # 上游配额/余额耗尽：重试已被跳过，明确提示学生找老师处理
                        msg = "服务商 API 配额/余额不足，请联系老师充值或更换 API Key"
                    else:
                        # V5.3 补：区分「上游限流」与「渠道不可用/维护」
                        msg = _busy_or_unavailable_msg(resp.status_code, resp.text)
                else:
                    if resp.status_code == 401:
                        msg = "上游 API Key 无效或已过期，请联系老师检查配置"
                    elif resp.status_code == 403:
                        msg = _forbidden_hint(resp.text, proto)
                    else:
                        msg = f"上游服务返回 HTTP {resp.status_code}"
                        try:
                            err_obj = json.loads(resp.text)
                            if isinstance(err_obj, dict):
                                if "error" in err_obj:
                                    e = err_obj["error"]
                                    msg = (e.get("message") or str(e))[:200] if isinstance(e, dict) else str(e)[:200]
                                elif err_obj.get("type") == "error":
                                    msg = str(err_obj.get("error", {}).get("message", msg))[:200]
                        except Exception:
                            pass
                        # 终审修复（P1）：与流式路径一致，抹除密钥/凭证片段
                        msg = _friendly_upstream_msg(_redact_upstream_msg(msg))
                    # 诊断日志：401 认证失败时记录本 worker 使用的 Key 指纹与上游 request_id，
                    # 便于排查多 worker 下 .env 修改后未完全重启导致的旧 Key 混用
                    if resp.status_code == 401:
                        _req_id = ""
                        try:
                            _req_id = (json.loads(resp.text) or {}).get("request_id", "")
                        except Exception:
                            pass
                        logger.warning(
                            "上游 401 认证失败: model=%s url=%s key_fingerprint=%s request_id=%s",
                            model_id, url,
                            hashlib.sha256((upstream_api_key(model_config) or "").encode()).hexdigest()[:8],
                            _req_id,
                        )
                # 对话记录完整性：上游 4xx/5xx 失败留痕（status=error；失败不算
                # 一次使用，usage_log 不写——计费口径不变）
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""), s.get("class_id", 0),
                    s.get("class_name", ""), vk["id"], client_ip, model_id,
                    messages, msg, prompt_tokens, 0, error=msg, log_usage=False,
                )
                return JSONResponse(status_code=resp.status_code, content={"error": msg})
            # 终审十七批（P3）：非流式响应 dict 守卫——上游返回非法 JSON/数组/标量
            # 时 resp.json() 后的 .get() 抛 JSONDecodeError/AttributeError → 500。
            # 与 proxy_media 非流式端点的既有处理对齐（502"上游返回的数据格式异常"）。
            try:
                data = resp.json()
            except Exception:
                data = None
            if not isinstance(data, dict):
                # 对话记录完整性：上游响应格式异常同样留痕（学生提交的对话有迹可循）
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""), s.get("class_id", 0),
                    s.get("class_name", ""), vk["id"], client_ip, model_id,
                    messages, "上游返回的数据格式异常", prompt_tokens, 0,
                    error="上游返回的数据格式异常", log_usage=False,
                )
                raise HTTPException(502, "上游返回的数据格式异常")
            # ── Anthropic 格式：转换响应体为 OpenAI 格式 ──
            if proto == "anthropic":
                content_blocks = data.get("content", [])
                response_content = ""
                for block in content_blocks:
                    if isinstance(block, dict) and block.get("type") == "text":
                        response_content += block.get("text", "")
                usage_a = data.get("usage", {})
                p_t = int(usage_a.get("input_tokens") or prompt_tokens)
                # P2-9：count_tokens 为 CPU 密集（cl100k 编码），移出事件循环
                c_t = int(usage_a.get("output_tokens") or await asyncio.to_thread(count_tokens, response_content))
                stop_reason = data.get("stop_reason")
                finish_reason = "length" if stop_reason == "max_tokens" else (stop_reason or "stop")
                oai_data = {
                    "id": data.get("id", f"chatcmpl-{_time_module.time_ns()}"),
                    "object": "chat.completion",
                    "model": model_id,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": response_content}, "finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": p_t, "completion_tokens": c_t, "total_tokens": p_t + c_t},
                }
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""),
                    s.get("class_id", 0), s.get("class_name", ""),
                    vk["id"], client_ip, model_id,
                    messages, response_content, p_t, c_t,
                )
                # ── Anthropic 非流式响应写入 LLM 缓存 ──
                if cache_key and response_content:
                    llm_cache.set(cache_key, response_content)
                non_stream_ok = True
                return oai_data
            # ── Responses 格式：转换响应体为 OpenAI 格式（V5.3）──
            if proto == "openai_responses":
                # V5.3 审查修复（P2）：部分中转站以 HTTP 200 + status=failed/error
                # 返回失败——原实现得到空正文仍按成功计一次使用，需按失败处理
                if isinstance(data, dict) and (data.get("error") or data.get("status") in ("failed", "cancelled")):
                    _rerr = data.get("error")
                    if isinstance(_rerr, dict):
                        _rerr = _rerr.get("message")
                    _rmsg = _friendly_upstream_msg(_redact_upstream_msg(str(_rerr or "上游返回失败状态")))
                    logger.warning("Responses 非流式失败状态: model=%s status=%s", model_id, data.get("status"))
                    await _log_usage_and_conversation(
                        database, s["id"], s.get("name", ""), s.get("class_id", 0),
                        s.get("class_name", ""), vk["id"], client_ip, model_id,
                        messages, _rmsg, prompt_tokens, 0, error=_rmsg, log_usage=False,
                    )
                    raise HTTPException(502, _rmsg)
                response_content, _p_usage, c_t, _finish = _responses_parse_full(data)
                p_t = _p_usage or prompt_tokens
                # P2-9：count_tokens 为 CPU 密集（cl100k 编码），移出事件循环
                if not c_t and response_content:
                    c_t = await asyncio.to_thread(count_tokens, response_content)
                oai_data = {
                    "id": data.get("id", f"chatcmpl-{_time_module.time_ns()}"),
                    "object": "chat.completion",
                    "model": model_id,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": response_content}, "finish_reason": _finish}],
                    "usage": {"prompt_tokens": p_t, "completion_tokens": c_t, "total_tokens": p_t + c_t},
                }
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""),
                    s.get("class_id", 0), s.get("class_name", ""),
                    vk["id"], client_ip, model_id,
                    messages, response_content, p_t, c_t,
                )
                # ── Responses 非流式响应写入 LLM 缓存 ──
                if cache_key and response_content:
                    llm_cache.set(cache_key, response_content)
                non_stream_ok = True
                return oai_data
            usage = data.get("usage") or {}
            p_t = int(usage.get("prompt_tokens") or prompt_tokens)
            c_t = int(usage.get("completion_tokens") or 0)
            # V5.1.1 审查修复（P2）：回复正文无条件提取——原实现仅在上游未返回
            # usage（c_t==0）时才读 content，而绝大多数上游都会返回 usage，导致
            # 非流式请求（ChatBox/Cursor 等客户端默认模式）的对话审计记录回复
            # 恒为空串，LLM 缓存也从未写入。tool_calls 等无文本回复时 content 为 None。
            response_content = ""
            try:
                _msg_content = data["choices"][0]["message"].get("content")
                if isinstance(_msg_content, str):
                    response_content = _msg_content
                elif _msg_content is not None:
                    response_content = json.dumps(_msg_content, ensure_ascii=False)
            except (KeyError, IndexError, TypeError, AttributeError):
                response_content = ""
            if not c_t and response_content:
                # P2-9：count_tokens 为 CPU 密集（cl100k 编码），移出事件循环
                c_t = await asyncio.to_thread(count_tokens, response_content)
            await _log_usage_and_conversation(
                database,
                s["id"],
                s.get("name", ""),
                s.get("class_id", 0),
                s.get("class_name", ""),
                vk["id"],
                client_ip,
                model_id,
                messages,
                response_content,
                p_t,
                c_t,
            )
            # ── OpenAI 非流式响应写入 LLM 缓存 ──
            if cache_key and response_content:
                llm_cache.set(cache_key, response_content)
            non_stream_ok = True
            return data
        finally:
            if upstream_sem_held is not None:
                upstream_sem_held.release()
            if non_stream_ok:
                # 成功：按上游实际 usage 结算 TPM/TPD 预扣（prompt 估算差 + completion 计入，
                # 归还 TPM 多余预扣）
                await _settle_token_precharges(database, day_key, tpm_bucket, tpm_precharged,
                                               prompt_tokens, p_t, c_t)
            else:
                # 失败（上游 4xx/5xx/连接错误/断连/解析异常）：归还 TPM/TPD 预扣；
                # 学生 RPM/hourly 计数保留（终审口径说明：同流式路径——失败不写
                # usage_log 不算一次使用，保留限流计数防"失败即重试"绕过配额）
                await _refund_token_precharges(database, day_key, tpm_bucket, tpm_precharged, prompt_tokens)

