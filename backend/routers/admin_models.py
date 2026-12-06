"""模型管理。"""
import json
import logging
from fastapi import APIRouter, Depends, HTTPException, Query

logger = logging.getLogger(__name__)
from pymongo import ASCENDING
from bson import ObjectId
from bson.errors import InvalidId
from database import get_db
from cache import model_cache
from auth import get_current_admin
from schemas import ModelIn
from preset_models import CHINESE_PROVIDERS
from datetime import datetime
from services.model_sync import fetch_aggregator_models, sync_models_to_database
from utils import (mask_key, CLIENT_PROFILES, parse_extra_headers, normalize_client_profile,
                   detect_endpoint_protocol)
from services.media_adapters import SUPPORTED_API_FORMATS

router = APIRouter(prefix="/admin/models", tags=["admin-models"])

MAX_PAGE_SIZE = 200  # 单页上限，防止误用返回过大数据


def _parse_model_object_id(mid: str) -> ObjectId:
    try:
        return ObjectId(mid)
    except (InvalidId, TypeError):
        raise HTTPException(400, f"非法的模型 ID：{mid}")


def _to_out(m: dict) -> dict:
    return {
        "id": str(m.get("_id", "")),
        "model_id": m.get("model_id", ""),
        "upstream_model_id": m.get("upstream_model_id") or "",
        "model_name": m.get("model_name", ""),
        "provider": m.get("provider", ""),
        "model_type": m.get("model_type", ""),
        "api_format": m.get("api_format", "openai"),
        "api_key": mask_key(str(m.get("api_key", ""))),  # API Key 脱敏
        "api_url": m.get("api_url"),  # 返回自定义API URL（可能为空）
        "max_tokens": m.get("max_tokens"),
        "client_profile": m.get("client_profile") or "",
        "extra_headers": m.get("extra_headers") or {},
        # V5.3：完整 URL 开关与 1M 上下文开关（编辑回显）
        "full_url": bool(m.get("full_url", False)),
        "enable_1m_context": bool(m.get("enable_1m_context", False)),
        "is_active": bool(m.get("is_active", False)),
        "is_chinese": m.get("provider", "") in CHINESE_PROVIDERS,
        "has_custom_api": bool(m.get("api_key") or m.get("api_url")),  # 是否有自定义配置
    }


def _list_models_raw(database, model_type: str | None) -> list:
    """模型列表原始查询（仅做查询+序列化，不缓存）。"""
    match_filter = {}
    if model_type:
        match_filter["model_type"] = model_type
    cursor = database["model_configs"].find(match_filter).sort([("display_order", ASCENDING), ("_id", ASCENDING)])
    return [_to_out(m) for m in cursor]


def _validate_model_body(body: ModelIn) -> None:
    # 修复：model_id 首尾空格会导致上游按错误 ID 匹配渠道失败
    # （如 " agnes-image-2.1-flash" → 上游报 No available channel），
    # 创建/更新时强制去除首尾空白。
    body.model_id = body.model_id.strip()
    # V6.0：上游模型 ID 可空（空=与 model_id 相同）；有值时去除首尾空白，
    # 允许不同厂商复用同一上游模型名，平台内靠 model_id 唯一别名区分。
    if body.upstream_model_id is not None:
        body.upstream_model_id = body.upstream_model_id.strip() or None
        if body.upstream_model_id and "*" in body.upstream_model_id:
            raise HTTPException(400, "上游模型 ID 不能包含 * 字符")
    # 修复（P2）：model_id 含 * 时缓存失效会把它当通配符——invalidate 对含 *
    # 的 key 走正则匹配（cache.py），"model:{a*b}" 会连带失效形如 model:aXb
    # 的其他模型缓存（甚至全量），且失效语义不可控。创建/更新一律拒绝；
    # 缓存侧已加"字面 key 优先精确匹配"兜底（cache.py invalidate），双保险。
    if "*" in body.model_id:
        raise HTTPException(400, "model_id 不能包含 * 字符")
    if body.api_url is not None and body.api_url.strip():
        u = body.api_url.strip()
        # V5.3：放行 wss://（讯飞等语音 WebSocket 端点）
        if not u.startswith(("http://", "https://", "wss://")):
            raise HTTPException(400, "api_url 必须以 http://、https:// 或 wss:// 开头")
        # V5.3 审查修复（P2）：wss 仅用于讯飞语音——其它类型保存后只会在
        # httpx 得到 UnsupportedProtocol（能存不能用、难以诊断）
        if u.startswith("wss://") and not (
                body.model_type == "audio"
                and body.api_format in ("iflytek_asr", "iflytek_tts")):
            raise HTTPException(400, "wss:// 端点仅用于讯飞语音协议（音频模型）")
        if any(c in u for c in ("\x00", " ", "\t", "\n", "\r")):
            raise HTTPException(400, "api_url 含非法字符")
        # SSRF 防护：拒绝本机回环/链路本地/云元数据地址（内网私有 IP 放行，
        # 学校内网聚合平台是合法部署场景）；与请求端 _validate_upstream_url 同口径
        from .proxy_common import _validate_upstream_url
        _validate_upstream_url(u)
    # V5.3：完整 URL 模式必须提供自定义 api_url（无地址可"原样使用"）
    if body.full_url and not (body.api_url or "").strip():
        raise HTTPException(400, "勾选「完整URL」时必须填写自定义 Base URL")
    if body.max_tokens is not None and body.max_tokens < 0:
        raise HTTPException(400, "max_tokens 必须为空或非负整数")
    body.client_profile = normalize_client_profile(body.client_profile)
    if body.client_profile not in CLIENT_PROFILES:
        raise HTTPException(400, f"不支持的客户端标识：{body.client_profile}")
    try:
        body.extra_headers = parse_extra_headers(body.extra_headers)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if body.api_format not in SUPPORTED_API_FORMATS:
        raise HTTPException(400, f"不支持的 API 格式：{body.api_format}")


@router.get("")
def list_models(
    model_type: str | None = None,
    page: int = Query(1, ge=1, description="页码（从1开始）"),
    page_size: int = Query(0, ge=0, le=MAX_PAGE_SIZE, description="每页条数；0=不分页（兼容旧调用）"),
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """模型列表（支持按类型筛选 + 可选分页）。命中 model_cache 减少 DB 压力。"""
    if page_size <= 0:
        # 兼容旧调用：不分页，走缓存
        cache_key = f"model:list:{model_type or 'all'}"
        return model_cache.get_or_set(cache_key, lambda: _list_models_raw(database, model_type), ttl=60)
    # 分页模式不缓存（避免大缓存+组合爆炸）
    total = database["model_configs"].count_documents(
        {"model_type": model_type} if model_type else {}
    )
    match_filter = {}
    if model_type:
        match_filter["model_type"] = model_type
    cursor = (
        database["model_configs"]
        .find(match_filter)
        .sort([("display_order", ASCENDING), ("_id", ASCENDING)])
        .skip((page - 1) * page_size)
        .limit(page_size)
    )
    items = [_to_out(m) for m in cursor]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("")
def create_model(body: ModelIn, database=Depends(get_db), _=Depends(get_current_admin)):
    _validate_model_body(body)
    # 修复：model_id 查重（原无查重，同步接口并发可插入重复模型，切换时行为不确定）
    if database["model_configs"].find_one({"model_id": body.model_id}):
        raise HTTPException(400, f"模型 ID「{body.model_id}」已存在")
    m = {
        "model_id": body.model_id,
        "upstream_model_id": body.upstream_model_id,
        "model_name": body.model_name,
        "provider": body.provider,
        "model_type": body.model_type,
        "api_format": body.api_format,
        "api_key": body.api_key,  # 可选：自定义API Key
        "api_url": body.api_url,  # 可选：自定义API URL
        "max_tokens": body.max_tokens,
        "client_profile": body.client_profile,
        "extra_headers": body.extra_headers,
        # V5.3：完整 URL 与 1M 上下文开关
        "full_url": bool(body.full_url),
        "enable_1m_context": bool(body.enable_1m_context),
        "is_active": False,  # 新添加的模型默认停用，需管理员授权
        "created_at": datetime.now(),
    }
    result = database["model_configs"].insert_one(m)
    m["_id"] = result.inserted_id
    model_cache.invalidate_prefix("model:list:")
    return _to_out(m)


@router.put("/{mid}")
def update_model(mid: str, body: ModelIn, database=Depends(get_db), _=Depends(get_current_admin)):
    oid = _parse_model_object_id(mid)
    m = database["model_configs"].find_one({"_id": oid})
    if not m:
        raise HTTPException(404, "模型不存在")
    _validate_model_body(body)
    # 终审修复（P2）：update 缺 model_id 查重——改成已存在 ID 时两个文档同
    # model_id，_check_model 的 find_one 返回不定 → 学生请求路由到错误渠道
    _dup = database["model_configs"].find_one({"model_id": body.model_id, "_id": {"$ne": oid}})
    if _dup:
        raise HTTPException(400, "model_id 已存在，请更换")
    old_model_id = m.get("model_id")
    # 修复：列表接口返回的是脱敏后的 api_key（如 sk-a****defg），前端编辑回填后
    # 未重输直接保存会把脱敏串当真实 Key 写回，导致模型认证失效（契约审计 F2）。
    # 含掩码特征（****）的回传值视为"未修改"，保留数据库中的原密钥。
    upd = {
        "model_id": body.model_id,
        "upstream_model_id": body.upstream_model_id,
        "model_name": body.model_name,
        "provider": body.provider,
        "model_type": body.model_type,
        "api_format": body.api_format,
        "api_url": body.api_url,  # 可选：自定义API URL
        "max_tokens": body.max_tokens,
        "client_profile": body.client_profile,
        "extra_headers": body.extra_headers,
        # V5.3：完整 URL 与 1M 上下文开关
        "full_url": bool(body.full_url),
        "enable_1m_context": bool(body.enable_1m_context),
    }
    # 语义（配合前端）：勾选自定义并输入新值 → 提交值；
    # 勾选但留空 → 不提交 api_key 字段（保留原密钥）；
    # 不勾选 → 显式 null（清除自定义 Key）；含掩码特征（****）→ 忽略（防脱敏回写覆盖）
    if "api_key" in body.model_fields_set:
        if body.api_key is None:
            upd["api_key"] = None
        elif "****" not in str(body.api_key):
            upd["api_key"] = body.api_key
    database["model_configs"].update_one(
        {"_id": oid},
        {"$set": upd}
    )
    m = database["model_configs"].find_one({"_id": oid})
    # 精准失效：仅清除该模型的缓存和所有列表缓存
    if old_model_id:
        model_cache.invalidate(f"model:{old_model_id}")
    if not m:
        # 修复：并发删除后 find_one 返回 None，原写法 _to_out(None) 抛 AttributeError
        raise HTTPException(404, "模型不存在或已被删除")
    model_cache.invalidate(f"model:{m['model_id']}")
    model_cache.invalidate_prefix("model:list:")
    return _to_out(m)


@router.delete("/{mid}")
def delete_model(mid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    oid = _parse_model_object_id(mid)
    m = database["model_configs"].find_one({"_id": oid})
    if not m:
        raise HTTPException(404, "模型不存在")
    database["model_configs"].delete_one({"_id": oid})
    model_cache.invalidate(f"model:{m['model_id']}")
    model_cache.invalidate_prefix("model:list:")
    return {"ok": True}


@router.put("/{mid}/toggle")
def toggle_model(mid: str, is_active: bool, database=Depends(get_db), _=Depends(get_current_admin)):
    oid = _parse_model_object_id(mid)
    m = database["model_configs"].find_one({"_id": oid})
    if not m:
        raise HTTPException(404, "模型不存在")
    database["model_configs"].update_one({"_id": oid}, {"$set": {"is_active": is_active}})
    model_cache.invalidate()
    model_cache.invalidate_prefix("model:list:")
    return {"ok": True}


@router.post("/sync")
async def sync_from_aggregator(database=Depends(get_db), _=Depends(get_current_admin)):
    """从聚合器 API 同步模型列表。"""
    from config import upstream_api_key
    if not upstream_api_key():
        raise HTTPException(503, "请先在系统配置中填写主 API Key，再同步模型")
    models = await fetch_aggregator_models()
    if not models:
        raise HTTPException(500, "无法获取模型列表，请检查系统配置中至少填写了一个 Base URL（聚合器默认 / 对话模型 / 编程模型等）且 MASTER_API_KEY 正确")

    result = sync_models_to_database(models, database)
    model_cache.invalidate()
    model_cache.invalidate_prefix("model:list:")
    return result


@router.post("/batch-delete")
def batch_delete_models(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除模型。"""
    model_ids = body.get("model_ids", [])
    if not model_ids:
        raise HTTPException(400, "请提供要删除的模型 ID 列表")

    deleted = 0
    failures = []
    for mid in model_ids:
        try:
            result = database["model_configs"].delete_one({"_id": ObjectId(mid)})
            if result.deleted_count > 0:
                deleted += 1
            else:
                failures.append(mid)
        except Exception as e:
            # 审查 P2：原静默吞异常——批量操作失败无感知，改为记录并回报明细
            logger.warning("批量删除模型失败: id=%s error=%s", mid, e)
            failures.append(mid)

    model_cache.invalidate()
    model_cache.invalidate_prefix("model:list:")
    return {"deleted": deleted, "total": len(model_ids), "failures": failures}


@router.post("/batch-toggle")
def batch_toggle_models(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量启用/停用模型。"""
    model_ids = body.get("model_ids", [])
    is_active = body.get("is_active", True)
    # 终审十七批（P3）：bool 类型校验（与 admin_students.batch_toggle 对齐）——
    # 原 "false"/"0" 等 truthy 字符串会以 $set 写入，模型实际仍可被学生调用
    # （_check_model 的 not cached.get("is_active") 对非空字符串为假），"停用"静默失效。
    if not isinstance(is_active, bool):
        raise HTTPException(400, "is_active 必须为布尔值")
    if not model_ids:
        raise HTTPException(400, "请提供要操作的模型 ID 列表")

    toggled = 0
    failures = []
    for mid in model_ids:
        try:
            result = database["model_configs"].update_one(
                {"_id": ObjectId(mid)},
                {"$set": {"is_active": is_active}}
            )
            if result.modified_count > 0:
                toggled += 1
            else:
                failures.append(mid)
        except Exception as e:
            # 审查 P2：原静默吞异常，改为记录并回报明细
            logger.warning("批量切换模型失败: id=%s error=%s", mid, e)
            failures.append(mid)

    model_cache.invalidate()
    model_cache.invalidate_prefix("model:list:")
    return {"toggled": toggled, "total": len(model_ids), "failures": failures}



def _classify_test_error(status: int, text: str) -> tuple[str, str]:
    """连通性测试错误分类（V5.3 补）：返回 (kind, friendly_detail)。

    kind ∈ needs_1m / service_unavailable / wrong_protocol / auth / gateway / quota / other。
    覆盖 new-api 系中转站（如 anyrouter）的典型错误体：
    - Anthropic 形状：{"error": "字符串", "type": "error"}
      （new-api 渠道报错也常用此形状，如「当前 API 不支持所选模型」）
    - OpenAI 形状：{"error": {"message": ..., "type": ...}}
    """
    msg = ""
    try:
        obj = json.loads(text or "")
        if isinstance(obj, dict):
            err = obj.get("error")
            if isinstance(err, str):
                msg = err
            elif isinstance(err, dict):
                msg = str(err.get("message") or "")
    except (ValueError, TypeError):
        pass
    low_text, low_msg = (text or "").lower(), msg.lower()
    if "1m 上下文" in msg or "1m context" in low_msg:
        return "needs_1m", (msg or "上游要求启用 1M 上下文")
    if ("service unavailable" in low_msg or "service unavailable" in low_text
            or "负载已经达到上限" in msg or "get_channel_failed" in low_text
            or "no available channel" in low_text
            or "一个能用的渠道都没有" in (msg or text) or "渠道都没有" in (msg or text)):
        return "service_unavailable", (msg or "Service Unavailable")
    if ("当前 api 不支持所选模型" in low_msg or "不支持所选模型" in msg
            or "不支持的模型" in msg or "模型不存在" in msg
            or "invalid_responses_request" in low_text or "invalid codex request" in low_msg):
        return "wrong_protocol", (msg or "当前协议不支持该模型")
    if status == 401 or ("invalid" in low_msg and "key" in low_msg):
        return "auth", (msg or "认证失败")
    if status == 403 and ("cloudflare" in low_text or "<html" in low_text):
        return "gateway", "网关（Cloudflare/WAF）拦截"
    if status == 429 or "insufficient_quota" in low_text or "余额" in msg:
        return "quota", (msg or "配额/限流")
    return "other", (msg or (f"HTTP {status}" if status else "连接失败"))


@router.post("/{mid}/test")
async def test_model(mid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """V5.1：连通性测试——按当前配置发一条极短请求；失败时自动尝试其余对话协议并给出建议。

    仅对话/编程模型；消耗上游极少 token（max_tokens=8），不计入学生次数。
    V5.3 补：错误分类与自愈重试——new-api 系中转站（如 anyrouter）的典型错误
    各有精确建议：「1m 上下文」（自动带 beta 重试验证，通后建议勾选模型开关）、
    「Service Unavailable/负载达到上限」（渠道繁忙/维护，非平台配置问题）、
    「当前 API 不支持所选模型」（协议与渠道不匹配，按已测通协议给建议）。
    """
    import asyncio
    import time as _t
    from .proxy_common import _resolve_upstream_url, _get_shared_client, _read_response_limited
    from .proxy_chat import _redact_upstream_msg
    from utils import effective_chat_protocol
    oid = _parse_model_object_id(mid)
    m = await asyncio.to_thread(database["model_configs"].find_one, {"_id": oid})
    if not m:
        raise HTTPException(404, "模型不存在")
    _mtype = m.get("model_type")
    if _mtype not in ("chat", "code", "image"):
        raise HTTPException(400, "连通性测试仅支持对话/编程/图像模型；视频/音频模型请在学生端实际生成验证")
    _is_image = _mtype == "image"

    _test_mid = m.get("upstream_model_id") or m["model_id"]

    async def _try(fmt: str, enable_1m: bool | None = None) -> dict:
        cfg = {**m, "api_format": fmt}
        if enable_1m is not None:
            cfg["enable_1m_context"] = enable_1m
        try:
            # V5.3 迭代：URL 解析含同步 DNS 校验，移出事件循环（与请求路径同口径）
            url, headers = await asyncio.to_thread(_resolve_upstream_url, cfg)
        except HTTPException as e:
            return {"format": fmt, "ok": False, "status": e.status_code,
                    "kind": "other", "detail": str(e.detail), "url": ""}
        # V5.3 审查修复（P2）：按最终 URL 的"有效协议"构造请求体——运行时以
        # URL 后缀优先（如 api_format=openai + api_url 以 /responses 结尾会自动走
        # Responses 协议），测试此前按声明格式发错请求体，误报失败
        proto = effective_chat_protocol(url, fmt)
        if proto == "openai_responses":
            body = {"model": _test_mid, "input": "ping", "max_output_tokens": 16}
        else:
            body = {"model": _test_mid, "max_tokens": 8, "messages": [{"role": "user", "content": "ping"}]}
        # V5.1.1 审查修复（P3）：与真实请求路径一致——claude_code 渠道的 Anthropic
        # 请求在 proxy_chat / 透传中都会注入 Claude Code 首段 system 声明；测试
        # 不注入会让仅放行 Claude Code 的中转站误报"不可用"
        from utils import normalize_client_profile
        from config import settings as _s
        if proto == "anthropic" and normalize_client_profile(
                m.get("client_profile") or getattr(_s, "UPSTREAM_CLIENT_PROFILE", "")) == "claude_code":
            from .proxy_passthrough import _inject_claude_code_system
            _inject_claude_code_system(body)
        t0 = _t.monotonic()
        try:
            # 20s 短超时：渠道挂起时测试按钮不应让管理员干等 60 秒（V5.3 补）
            client = _get_shared_client(20.0)
            req = client.build_request("POST", url, json=body, headers=headers)
            resp = await client.send(req, stream=True)
            try:
                # V5.3 审查修复（P2）：响应体 512KB 上限，防异常上游超大响应
                raw = await _read_response_limited(resp, 512 * 1024)
            finally:
                await resp.aclose()
            txt = raw.decode("utf-8", "replace")[:400]
            status = resp.status_code
        except Exception as e:  # 连接/TLS/DNS/超时等
            return {"format": fmt, "ok": False, "status": 0, "kind": "other",
                    "url": url, "detail": f"{type(e).__name__}: {str(e)[:200]}"}
        ms = int((_t.monotonic() - t0) * 1000)
        kind, friendly = _classify_test_error(status, txt)
        # V5.3 审查修复（P2）：3xx（WAF/登录跳转）不算连通成功
        out = {"format": fmt, "ok": 200 <= status < 300, "status": status, "latency_ms": ms,
               "url": url, "kind": kind,
               "detail": (_redact_upstream_msg(txt)[:300] if kind == "other"
                          else _redact_upstream_msg(friendly)[:200])}
        # V5.3 补：1M 上下文错误自愈——Anthropic 渠道要求 context-1m beta 头，
        # 自动带上重试一次；通了则把"勾选模型开关"写进建议。带 beta 后错误
        # 发生变化（如渠道 503）时保留重试结果——它比 1m 检查更接近真实故障
        # （1m 检查已通过，渠道确实不可用），供建议逻辑给出准确判断。
        if not out["ok"] and kind == "needs_1m" and fmt == "anthropic" and enable_1m is not True:
            retry = await _try(fmt, enable_1m=True)
            if retry["ok"]:
                # V5.3 审查修复（P1）：标记"beta 后才可用"——顶层不能报"连通正常"，
                # 否则管理员不会勾选开关，学生实际对话仍被 400 拒绝
                retry["requires_1m"] = True
                retry["detail"] = f"（自动附加 1M 上下文 beta 后可用）{retry.get('detail', '')}"[:300]
                return retry
            if retry.get("kind") != "needs_1m":
                retry["detail"] = f"（附加 1M 上下文 beta 后）{retry.get('detail', '')}"[:300]
                return retry
        return out

    async def _try_image() -> dict:
        """图像模型连通性测试（V5.3 迭代）：真实生成一张极小图，按错误分类给建议。

        qwen_image 为异步任务（服务端轮询可达 150s），不在测试范围；其余协议
        直接走 media_adapters.generate_image 的请求构造（响应只判成败，不解析）。
        """
        import time as _t2
        from services.media_adapters import generate_image
        from utils import resolve_chat_url
        from .proxy_common import _upstream_base_url
        fmt = m.get("api_format") or "openai"
        if fmt == "qwen_image":
            return {"format": fmt, "ok": False, "status": 0, "kind": "other",
                    "url": "", "detail": "通义万相为异步任务（服务端轮询），请到学生端实际生成验证"}
        try:
            url, headers = await asyncio.to_thread(_resolve_upstream_url, m)
        except HTTPException as e:
            return {"format": fmt, "ok": False, "status": e.status_code,
                    "kind": "other", "detail": str(e.detail), "url": ""}
        body = {"model": m.get("upstream_model_id") or m["model_id"], "prompt": "ping", "size": "1024x1024", "n": 1}
        t0 = _t2.monotonic()
        try:
            client = _get_shared_client(20.0)
            data = await generate_image(
                fmt, client, _upstream_base_url(m), url, headers, body,
                resolve_chat_url(_upstream_base_url(m), "openai"))
            ok = isinstance(data, dict) and bool(data.get("data"))
            status = 200 if ok else 502
            txt = "返回图像数据" if ok else "上游未返回图像数据"
            kind = "other"
        except HTTPException as e:
            status, txt, ok = e.status_code, str(e.detail), False
            kind, _friendly = _classify_test_error(status, txt)
            txt = _redact_upstream_msg(_friendly)[:200]
        except Exception as e:  # 连接/TLS/超时
            status, txt, ok, kind = 0, f"{type(e).__name__}: {str(e)[:120]}", False, "other"
        ms = int((_t2.monotonic() - t0) * 1000)
        return {"format": fmt, "ok": ok, "status": status, "latency_ms": ms,
                "url": url, "kind": kind, "detail": _redact_upstream_msg(txt)[:300]}

    if _is_image:
        r = await _try_image()
        if r["ok"]:
            suggestion = "连通正常（已实际生成一张小图，会消耗上游少量额度）"
        elif r["kind"] == "service_unavailable":
            suggestion = ("上游渠道暂不可用（渠道负载已满/无可用渠道）：这不是平台配置问题，"
                          "请稍后重试；若持续出现，请在中转站后台检查该渠道或联系站方")
        elif r["kind"] == "wrong_protocol":
            suggestion = ("该协议在当前中转站不可用（渠道只认其它协议）——请把「API 协议格式」改为"
                          "「OpenAI 兼容格式」（ModelScope/聚合平台的图像与编辑模型实测走"
                          "/v1/images/generations，聊天端点常被 403 拒绝）")
        elif r["kind"] == "auth":
            suggestion = "上游返回 401：API Key 无效，请核对模型密钥"
        else:
            suggestion = ("未连通：请检查 Base URL 与模型名；聚合平台（ModelScope 等）的图像模型"
                          "请优先使用「OpenAI 兼容格式」，聊天出图/官方直连协议在聚合站常不可用")
        return {"model_id": m["model_id"], "ok": r["ok"],
                "results": [r], "suggestion": suggestion}

    cur = m.get("api_format") or "openai"
    chat_fmts = ("openai", "anthropic", "openai_responses")
    # V5.3 补：备选协议按当前格式优先、URL 后缀其次，最多试 3 个（去重）
    order = [f for f in (cur, "openai", "anthropic", "openai_responses") if f in chat_fmts]
    try:
        _probe, _ = await asyncio.to_thread(
            _resolve_upstream_url, {**m, "api_format": cur if cur in chat_fmts else "openai"})
        if detect_endpoint_protocol(_probe) == "openai_responses":
            order = [f for f in (cur, "openai_responses", "openai", "anthropic") if f in chat_fmts]
    except HTTPException:
        pass
    order = list(dict.fromkeys(order))[:3]

    results: list[dict] = []
    suggestion = ""
    for fmt in order:
        r = await _try(fmt)
        results.append(r)
        if r["ok"]:
            break

    if results[0]["ok"]:
        if results[0].get("requires_1m"):
            suggestion = ("可以连通，但该渠道要求 1M 上下文 beta——请编辑该模型勾选"
                          "「启用 1M 上下文」并保存后重新测试；未勾选时学生对话会被上游拒绝")
        else:
            suggestion = "连通正常"
    else:
        kinds = {r.get("kind") for r in results}
        # 优先级：1M 自愈建议 > 协议不匹配 > 渠道不可用 > 认证 > 网关 > 兜底
        if any(r["ok"] for r in results[1:]):
            ok_r = next(r for r in results[1:] if r["ok"])
            if ok_r.get("kind") == "needs_1m" or any(r.get("kind") == "needs_1m" for r in results):
                suggestion = ("当前配置被上游「1M 上下文」检查拦截；平台已自动验证附加 beta 后可用——"
                              "请编辑该模型勾选「启用 1M 上下文」（仅 Anthropic 格式生效），保存后即可正常使用")
            else:
                _labels = {"anthropic": "Anthropic 兼容格式", "openai": "OpenAI 兼容格式",
                           "openai_responses": "OpenAI Responses 格式"}
                suggestion = (f"当前格式不可用，但「{_labels.get(ok_r['format'], ok_r['format'])}」"
                              f"可用——请编辑模型把 API 协议格式改为该项")
        elif "service_unavailable" in kinds:
            suggestion = ("上游渠道暂不可用（Service Unavailable / 渠道负载已满）：这不是平台配置问题，"
                          "请稍后重试；若持续出现，请在中转站后台检查该渠道状态或联系站方")
        elif "wrong_protocol" in kinds and len(results) >= 2:
            suggestion = ("该模型在当前协议下无法访问（渠道只认其它协议），且备选协议也未能连通"
                          "（渠道响应超时/不稳定时也会如此）——请核对模型名是否属于该渠道，"
                          "或联系中转站确认该模型支持的协议")
        elif "auth" in kinds:
            suggestion = "上游返回 401：API Key 无效，或中转站只认 Bearer/x-api-key 其中一种（平台已双发），请核对密钥"
        elif "gateway" in kinds:
            suggestion = "请求被上游网关拦截：尝试为模型选择「客户端标识」（Claude Code / Codex / 浏览器），或联系中转站确认放行规则"
        elif "quota" in kinds:
            suggestion = "上游配额/余额不足或限流：请检查中转站账户余额与限流设置"
        else:
            suggestion = "均未连通，请检查 Base URL（是否需要 /v1）、模型 ID 与上游账户余额"
    ok_final = bool(results[0]["ok"]) and not results[0].get("requires_1m")
    return {"model_id": m["model_id"], "ok": ok_final,
            "results": results, "suggestion": suggestion}


@router.post("/disable-embedding")
def disable_embedding_models(database=Depends(get_db), _=Depends(get_current_admin)):
    """批量停用所有embedding模型。"""
    result = database["model_configs"].update_many(
        {"model_id": {"$regex": "embedding", "$options": "i"}},
        {"$set": {"is_active": False}}
    )
    model_cache.invalidate()
    model_cache.invalidate_prefix("model:list:")
    return {
        "disabled": result.modified_count,
        "matched": result.matched_count,
        "message": f"已停用 {result.modified_count} 个 embedding 模型"
    }
