"""代理 - 媒体生成与下载（images / videos / music / download）。

从原 proxy.py 拆分：图片代理下载转 base64、视频异步任务轮询、
音乐 hex 数据校验与持久化、SSRF 防护的代理下载与短效签名令牌。
"""
import asyncio
import json
import time as _time_module
from typing import Any
from urllib.parse import urljoin, quote, urlparse

import httpx
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from config import settings, upstream_api_key
from database import get_db
from auth import get_current_student
from models import to_dict
from utils import make_signed_token, parse_signed_token
from services.content_filter import check_text
from .proxy_common import (
    logger,
    _auth_student, _check_model,
    _check_rate_limit, _check_hourly_limit,
    _rollback_rate_limit, _rollback_hourly_limit,
    _get_student_sem, _get_rate_config, _get_client_ip,
    _resolve_upstream_url, _log_usage_and_conversation,
    _fast_acquire_upstream, _get_upstream_sem, _get_shared_client, _validate_public_http_url,
    _validate_and_pin_public_http_url,
    _read_response_limited,
    _rewrite_external_urls, _save_to_student_workspace,
    _media_log_summary,
    MAX_PROXY_DOWNLOAD_BYTES,
)

router = APIRouter(tags=["proxy"])


def _safe_err(text) -> str:
    """回传学生前的上游错误文案脱敏（V5.1.1 审查修复 P2）。

    生图/视频/音乐端点此前把上游 error.message / base_resp.status_msg 原样回传，
    而对话路径早已经 _redact_upstream_msg 抹除回显的 Authorization/API Key 片段
    （部分聚合平台在错误中回显请求头）。媒体端点统一走本函数，与对话口径一致。
    """
    from .proxy_chat import _redact_upstream_msg
    return _redact_upstream_msg(str(text or ""))


async def _post_json_limited(client, url: str, *, json_body: dict, headers: dict,
                             max_bytes: int = 20 * 1024 * 1024):
    """流式 POST 并读取 JSON 响应，响应体上限（审查 P2：原 client.post 默认
    整块读入——上游返回超大 JSON（图片/视频/音乐含 hex 数据）时内存先撑，且
    无大小上限。超限抛 413；非法 JSON 返回 (resp, None)。连接用完即回收。"""
    req = client.build_request("POST", url, json=json_body, headers=headers)
    resp = await client.send(req, stream=True)
    try:
        clen = resp.headers.get("content-length")
        if clen and clen.isdigit() and int(clen) > max_bytes:
            raise HTTPException(413, "上游响应过大，已拒绝")
        total = 0
        chunks = []
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, "上游响应过大，已拒绝")
            chunks.append(chunk)
        if not chunks:
            return resp, None
        # 终审四批（P3）：流式消费后回填 resp._content——调用方错误分支
        # （resp.status_code >= 400 时）用 resp.text 解析上游错误详情，httpx
        # 流式响应未回填时抛 ResponseNotRead/StreamConsumed 被 except 吞掉，
        # 用户只见泛化失败信息、排查困难；回填后三处错误分支均可正常解析。
        resp._content = b"".join(chunks)
        try:
            data = json.loads(resp._content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        return resp, data
    except Exception:
        await resp.aclose()
        raise

# 图片代理下载单张上限（10MB）：防上游返回超大图片时整块读入内存
MAX_IMAGE_DOWNLOAD_BYTES = 10 * 1024 * 1024
# 视频结果轮询响应体上限（20MB）：防上游异常返回超大 JSON 时整块读入内存
MAX_VIDEO_RESULT_BYTES = 20 * 1024 * 1024


@router.post("/images/generations")
async def image_generations(request: Request, database=Depends(get_db)):
    """图片生成代理（兼容 OpenAI / Agnes Image 格式）。
    Agnes Image 差异：
    - response_format 不能放顶层，需放在 extra_body 中
    - 文生图 Base64 用 return_base64: true
    - 图生图用顶层 image 数组
    """
    s, vk = await _auth_student(request, database)
    # 预占时记录 minute_key/hour_key：回滚按原窗口键精确回退（跨分钟/跨小时不重算）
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
        # V6.0：同名模型跨厂商时，上游使用真实模型名（平台内 model_id 为别名）
        _upstream_mid = str(model_config.get("upstream_model_id") or model_id)
        body["model"] = _upstream_mid
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
    except HTTPException:
        # 仅本地参数校验类失败（请求尚未发往上游）回滚学生 RPM/hourly 计数
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    # V5.3 迭代：本地上传的参考图走网盘（image_fp）——服务端读取字节并转为
    # data URL（避免前端把大图转 base64 塞进 2MB 请求体）。仅允许图片扩展名；
    # 失败同属本地参数校验，回滚 RPM/hourly 预占。
    # 粘贴平台自身网盘 raw 链接时同样解析 fp 走本地读取（该链接是内网地址，
    # 上游无法访问；对支持 data URL 的协议直接可行）。
    _img_fp = body.get("image_fp")
    if not _img_fp and isinstance(body.get("image_url"), str) and "/student/workspace/raw" in body["image_url"]:
        from urllib.parse import urlparse as _up, parse_qs as _qs
        _img_fp = (_qs(_up(body["image_url"]).query).get("fp") or [""])[0] or None
    if _img_fp:
        try:
            if not isinstance(_img_fp, str) or not _img_fp or "/" in _img_fp.replace("\\", "/"):
                raise HTTPException(400, "参考图片路径非法")
            if not _img_fp.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")):
                raise HTTPException(400, "参考图片仅支持 png/jpg/jpeg/webp/gif/bmp")
            from routers.student_workspace import _safe_path
            try:
                _fp_path = _safe_path(s["id"], _img_fp)
                _fp_bytes = await asyncio.to_thread(_fp_path.read_bytes)
            except (OSError, ValueError) as e:
                raise HTTPException(400, f"参考图片读取失败：{type(e).__name__}")
            if len(_fp_bytes) > 10 * 1024 * 1024:
                raise HTTPException(400, "参考图片超过 10MB 上限")
            import base64 as _b64
            _mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                         ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}
            _ext = _img_fp.lower()[_img_fp.lower().rfind("."):]
            _mime = _mime_map.get(_ext, "image/png")
            # V5.3 迭代：ModelScope 等上游对内联图片有硬限制（实测：字节 ≤5MB、
            # 输入图 ≤2048×2048，超出报 "image file size exceed limit" /
            # "input size exceed limit"）——字节 >4.5MB 或最长边 >2000 时用
            # Pillow 压缩：缩放至最长边 1600、JPEG 质量 85
            try:
                from PIL import Image as _PILImage
                import io as _io
                _im = _PILImage.open(_io.BytesIO(_fp_bytes))
                _max_edge = max(_im.size)
                if len(_fp_bytes) > 4.5 * 1024 * 1024 or _max_edge > 2000:
                    _im = _im.convert("RGB")
                    _im.thumbnail((1600, 1600))
                    _out = _io.BytesIO()
                    _im.save(_out, format="JPEG", quality=85)
                    _fp_bytes = _out.getvalue()
                    _mime = "image/jpeg"
            except Exception:
                # 无法解析的图片原样透传，由上游给出明确错误
                pass
            body["image_url"] = f"data:{_mime};base64,{_b64.b64encode(_fp_bytes).decode()}"
            body.pop("image_fp", None)
        except HTTPException:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)
            raise

    # P2-12：信号量获取与超时配置读取均含 DB 往返，经 to_thread 移出事件循环
    sem = await _get_student_sem(s["id"])
    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
    client_ip = _get_client_ip(request)
    url, extra_headers = await asyncio.to_thread(_resolve_upstream_url, model_config)
    headers = {**extra_headers, "Content-Type": "application/json"}

    prompt_text = str(body.get("prompt", ""))

    # 屏蔽词过滤：检查图片生成 prompt（使用 media 场景，更严格）。
    # 终审九批（P2）：check_text 为关键词+正则的纯 CPU 扫描（prompt 最大 2MB），
    # 同步执行阻塞事件循环，移入线程池（与 chat 路径 check_messages 同批修复）。
    filter_result = await asyncio.to_thread(check_text, prompt_text, scene="media")
    if filter_result and filter_result.blocked:
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        logger.info("图片生成内容过滤拦截: student=%s, category=%s, matched=%s",
                     s["id"], filter_result.category_label, filter_result.matched_term)
        raise HTTPException(400, filter_result.wrong_text)

    # ── 构建上游请求体：兼容 Agnes Image 格式 ──
    api_format = model_config.get("api_format", "openai")
    upstream_body = dict(body)
    upstream_body.pop("negative_prompt", None)  # OpenAI Images 协议无该字段（适配器按需使用）
    _low_mid = _upstream_mid.lower()

    # Agnes Image 格式：response_format 移入 extra_body；参考图放 extra_body.image；
    # 尺寸按 1K/2K/3K/4K 档位 + ratio 表达（Image 2.x / 2.5 统一协议）
    if api_format == "agnes_image" or "agnes" in _low_mid:
        from services.media_adapters import aspect_of, _parse_size
        _extra = upstream_body.get("extra_body")
        if not isinstance(_extra, dict):
            _extra = {}
        resp_fmt = upstream_body.pop("response_format", None)
        if resp_fmt:
            _extra["response_format"] = resp_fmt
        # 参考图（前端传 image_url；image 键向后兼容）→ extra_body.image 数组
        _ref = ""
        for _rk in ("image_url", "image"):
            _rv = upstream_body.pop(_rk, None)
            if isinstance(_rv, str) and _rv:
                _ref = _rv
        if _ref:
            _imgs = _extra.get("image") if isinstance(_extra.get("image"), list) else []
            if _ref not in _imgs:
                _imgs.append(_ref)
            _extra["image"] = _imgs
        # 尺寸：WxH → 档位（按最大边归档）+ ratio；已为档位时补齐 ratio
        _size = str(upstream_body.get("size") or "1024x1024")
        if "x" in _size.lower():
            _w, _h = _parse_size(_size)
            _max_edge = max(_w, _h)
            _tier = "4K" if _max_edge >= 3000 else "3K" if _max_edge >= 2000 \
                else "2K" if _max_edge >= 1400 else "1K"
            upstream_body["size"] = _tier
            _extra.setdefault("ratio", aspect_of(_size))
        else:
            upstream_body.setdefault("size", "1K")
            if upstream_body.get("aspect_ratio"):
                _extra.setdefault("ratio", str(upstream_body.pop("aspect_ratio")))
        if _extra:
            upstream_body["extra_body"] = _extra
    elif "gpt-image" in _low_mid:
        # V5.1：gpt-image 系列始终返回 b64_json，传 response_format 报 Unknown parameter；
        # 尺寸仅支持 1024x1024 / 1536x1024 / 1024x1536
        from services.media_adapters import _gpt_image_size
        upstream_body.pop("response_format", None)
        upstream_body["size"] = _gpt_image_size(str(upstream_body.get("size") or "1024x1024"))
    elif "dall-e-3" in _low_mid:
        # V5.1：DALL·E 3 仅支持 1024x1024 / 1792x1024 / 1024x1792，任意尺寸按比例归档
        from services.media_adapters import _dalle3_size
        upstream_body["n"] = 1
        upstream_body["size"] = _dalle3_size(str(upstream_body.get("size") or "1024x1024"))

    use_adapter = api_format in ("seedream", "qwen_image", "gemini_image", "chat_image", "grok_image")
    if use_adapter:
        from services.media_adapters import generate_image
        from utils import resolve_chat_url
        from .proxy_common import _upstream_base_url
        _base = _upstream_base_url(model_config)
        _chat_url = resolve_chat_url(_base, "openai")
        # V5.3：完整 URL 模式——创建请求直用 api_url（轮询类协议自动反推查询根）
        _create_url = url if model_config.get("full_url") else None

    # ── 上游全局并发 + QPS 控制（与 chat/completions 对齐，防止打爆聚合平台）──
    upstream_sem_held = None
    # 终审修复（次数结算）：成功标记模式——未显式成功即回滚预占计数
    # （覆盖上游错误、坏 JSON、客户端断连/协程取消等一切非成功路径）
    success = False
    try:
        # V5.3 审查修复（P1）：统一锁序——学生信号量在外、全局槽位在内（与对话
        # 路径一致）。原顺序相反，单学生可构造两方向互等的永久死锁
        async with sem:
            upstream_sem_held = await _fast_acquire_upstream()
            if use_adapter:
                try:
                    data = await generate_image(
                        api_format, _get_shared_client(float(upstream_timeout)), _base, url,
                        headers, body, _chat_url, create_url=_create_url)
                except httpx.HTTPError as e:
                    logger.warning("上游服务异常: %s", e)
                    raise HTTPException(502, "上游服务异常，请稍后重试")
                except HTTPException as e:
                    return JSONResponse(status_code=e.status_code, content={"error": str(e.detail)})
                success = True
            else:
                try:
                    client = _get_shared_client(float(upstream_timeout))
                    resp, data = await _post_json_limited(
                        client, url, json_body=upstream_body, headers=headers)
                except httpx.HTTPError as e:
                    logger.warning("上游服务异常: %s", e)
                    raise HTTPException(502, "上游服务异常，请稍后重试")

        if not use_adapter:
            # V5.3 迭代：openai 直通分支对 ModelScope 异步响应（task_id 无 data）
            # 走与适配器相同的轮询——此前直通把 {task_id} 原样返回学生，
            # 前端拿不到 data 显示"生成完成但无内容"
            if (isinstance(data, dict) and not data.get("data")
                    and data.get("task_id") and "modelscope.cn" in (urlparse(url).netloc or "")):
                try:
                    from services.media_adapters import poll_modelscope_image_task
                    data = await poll_modelscope_image_task(
                        _get_shared_client(float(upstream_timeout)), url, headers, str(data["task_id"]))
                except HTTPException as e:
                    return JSONResponse(status_code=e.status_code, content={"error": _safe_err(str(e.detail))})
            if resp.status_code >= 400:
                # 安全处理：只提取结构化错误信息，不直接透传上游原始响应
                err_msg = "上游服务返回错误"
                try:
                    err_obj = json.loads(resp.text)
                    if isinstance(err_obj, dict):
                        if "error" in err_obj:
                            e = err_obj["error"]
                            err_msg = e.get("message", str(e)[:200]) if isinstance(e, dict) else str(e)[:200]
                        elif "message" in err_obj:
                            err_msg = str(err_obj["message"])[:200]
                except Exception:
                    err_msg = f"上游服务返回 HTTP {resp.status_code}"
                if "渠道" in err_msg or "channel" in err_msg.lower():
                    err_msg += ("——该协议在中转站无可用渠道，可在「模型管理」中改用其它"
                                "图像协议（如 OpenAI 兼容 / chat_image）")
                return JSONResponse(status_code=resp.status_code, content={"error": _safe_err(err_msg)})

            if data is None or not isinstance(data, dict):
                # 终审修复（P2）：HTTP<400 但响应体非法 JSON，或 HTTP 200 返回
                # 数组/标量等非 dict——原逻辑在下方 data.get 抛 AttributeError
                # → 500 且 success=True 已置位导致 finally 不回滚计数。与视频
                # 端点守卫对齐：非 dict 视为"上游数据格式异常"并回滚预占计数。
                logger.warning("上游响应非法 JSON 或非对象: url=%s", url[:120])
                raise HTTPException(502, "上游返回的数据格式异常")
            success = True
    finally:
        if upstream_sem_held is not None:
            upstream_sem_held.release()
        if not success:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)

    # 终审修复（P1-3）：上游业务状态码检查（有 base_resp 字段的上游）——
    # HTTP 200 但业务失败（参数非法/内容审核拒绝等）不能算作使用
    _base_resp = data.get("base_resp") or {}
    if _base_resp.get("status_code", 0) != 0:
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        return JSONResponse(status_code=400, content={"error": _safe_err(_base_resp.get("status_msg") or "图片生成失败")})

    # ── 代理下载图片并转为 base64 ──
    # 学生机可能无外网，由服务器代为下载图片后以 base64 返回前端
    # 跟随重定向并在每次跳转后重新做 SSRF 校验，与 proxy_download 保持一致
    import base64 as _b64
    # 终审十七批（P3）：单次响应图片总下载量上限——原实现仅有单张 10MB 限制，
    # 对一次响应中的图片总数（n 参数原样透传上游）无累计上限，每张 b64_json
    # （≈1.33× 原始体积）全部驻留在返回的 data 中，大 n 下单请求可累积数百 MB
    # 内存尖峰（叠加学生并发上限放大）。累计超限后剩余图片标记 too_large 跳过。
    _MAX_IMAGES_TOTAL_BYTES = 50 * 1024 * 1024
    _images_total_bytes = 0
    _images = data.get("data") or []
    for _img in _images:
        if _images_total_bytes >= _MAX_IMAGES_TOTAL_BYTES:
            _img["error"] = "too_large"
            logger.warning("单次图片代理累计下载已达 %dMB 上限，跳过剩余图片",
                           _MAX_IMAGES_TOTAL_BYTES // (1024 * 1024))
            continue
        _img_url = _img.get("url") if isinstance(_img, dict) else None
        if _img_url and _img_url.startswith(("http://", "https://")):
            try:
                _dl_client = _get_shared_client(60.0)
                _dl_resp = None
                _dl_current = _img_url
                for _ in range(5):
                    # V4.4.6：DNS rebinding 修复——校验并返回固定 IP，以 IP 直连
                    # （保留原 Host 头与 TLS SNI），连接阶段不再解析域名
                    # 终审十八批（P1）：to_thread 下沉——函数含阻塞 DNS，
                    # 直接调用会卡住事件循环
                    _dl_current, _dl_pin = await asyncio.to_thread(
                        _validate_and_pin_public_http_url, _dl_current)
                    _dl_u = httpx.URL(_dl_current)
                    _dl_pinned = str(_dl_u.copy_with(host=_dl_pin))
                    _dl_headers = {"Host": _dl_u.host} if _dl_u.host else None
                    _dl_ext = {"sni_hostname": _dl_u.host} if _dl_u.scheme == "https" else None
                    # 审查 P1：httpx 0.28 便捷方法已移除 stream 参数——原 get()
                    # 默认立即读完整 body，无 Content-Length 的超大响应在下方
                    # 10MB 截断生效前已全部驻留内存。改用 send(stream=True)
                    # 流式读取（与同文件 /download 端点的写法对齐）。
                    _dl_req = _dl_client.build_request(
                        "GET", _dl_pinned, headers=_dl_headers, extensions=_dl_ext)
                    _dl_resp = await _dl_client.send(
                        _dl_req, stream=True, follow_redirects=False)
                    if _dl_resp.status_code in (301, 302, 303, 307, 308):
                        _loc = _dl_resp.headers.get("location")
                        if not _loc:
                            await _dl_resp.aclose()
                            break
                        _dl_current = urljoin(_dl_current, _loc)
                        # 终审修复（P2）：跳转前关闭响应体，避免连接池悬挂 fd 缓慢泄漏
                        await _dl_resp.aclose()
                        continue
                    break
                # 终审修复：重定向循环结束后最终状态必须是 2xx——5 次内仍以
                # 3xx 收尾（如 location 缺失中断）时，原 status_code < 400 判定
                # 会把 302 的空/HTML 响应体当作图片保存
                if (
                    _dl_resp is not None
                    and 200 <= _dl_resp.status_code < 300
                ):
                    # 修复：图片下载无大小上限会整体读入内存，上游返回超大图片时
                    # 可打爆进程内存。Content-Length 预检 + 流式读取截断（10MB）。
                    _clen = _dl_resp.headers.get("content-length")
                    if _clen and _clen.isdigit() and int(_clen) > MAX_IMAGE_DOWNLOAD_BYTES:
                        _img["error"] = "too_large"
                        logger.warning("图片过大(%s bytes)已拒绝: %s", _clen, _img_url[:80])
                        # 终审修复（V4.4.7）：超限分支 continue 前关闭响应体，
                        # 防连接池悬挂 fd 缓慢泄漏（与重定向分支的关闭写法一致）
                        await _dl_resp.aclose()
                        continue
                    _chunks: list[bytes] = []
                    _total = 0
                    _too_large = False
                    async for _chunk in _dl_resp.aiter_bytes():
                        _total += len(_chunk)
                        if _total > MAX_IMAGE_DOWNLOAD_BYTES:
                            _too_large = True
                            break
                        _chunks.append(_chunk)
                    if _too_large:
                        _img["error"] = "too_large"
                        logger.warning("图片下载超过 10MB 上限已截断: %s", _img_url[:80])
                        # 终审修复（V4.4.7）：流式读取中途截断后关闭响应体，回收连接
                        await _dl_resp.aclose()
                        continue
                    _img["b64_json"] = _b64.b64encode(b"".join(_chunks)).decode("ascii")
                    _img.pop("url", None)  # 移除外部 URL，前端直接使用 b64_json
                    _images_total_bytes += int((_clen and _clen.isdigit() and int(_clen)) or _total)
                    logger.info("图片代理下载成功: %s (%d bytes)", _img_url[:80], _total)
                else:
                    # 终审修复（P2）：4xx/5xx 响应体未读也未 aclose——httpx
                    # 连接不被归还连接池（悬挂 fd 缓慢泄漏，与重定向分支的
                    # 关闭写法一致）
                    if _dl_resp is not None:
                        try:
                            await _dl_resp.aclose()
                        except Exception:
                            pass
                    _img["error"] = "download_failed"
                    _status = _dl_resp.status_code if _dl_resp is not None else 0
                    logger.warning("图片代理下载失败(%d): %s", _status, _img_url[:80])
            except Exception as _e:
                _img["error"] = "download_failed"
                logger.warning("图片代理下载异常: %s - %s", _img_url[:80], _e)
                # 保留原始 url，前端仍可尝试直接加载

    # ── 持久化：将下载的图片保存到学生工作区 ──
    _img_idx = 0
    for _img in _images:
        # 跳过已标记错误的图片
        if isinstance(_img, dict) and _img.get("error"):
            continue
        # 从 b64_json 获取二进制数据
        _b64_data = _img.get("b64_json") if isinstance(_img, dict) else None
        if not _b64_data:
            # 如果 b64_json 不存在（可能直接返回了 url），跳过持久化
            _img_idx += 1
            continue
        try:
            _img_bytes = _b64.b64decode(_b64_data)
            _ext = ".png"  # 图片生成默认 PNG
            _ts = int(_time_module.time() * 1000)
            _img_filename = f"img_{_ts}_{_img_idx}{_ext}"
            # 终审修复（P2）：工作区写入为同步磁盘 IO（rglob 目录大小统计 +
            # write_bytes），移出事件循环避免阻塞并发请求
            _wsp = await asyncio.to_thread(_save_to_student_workspace, s["id"], _img_bytes, "generated_images", _img_filename)
            _img["workspace_path"] = _wsp
            logger.info("图片已持久化到工作区: student=%s, path=%s, size=%d", s["id"], _wsp, len(_img_bytes))
        except Exception as _e:
            logger.warning("图片工作区持久化失败: %s", _e)
            # 持久化失败不阻断流程，前端仍可用 b64_json
        _img_idx += 1

    # 记录用量（图片生成：prompt 按字符估算，completion 固定 500）
    p_t = max(len(prompt_text) // 4, 1)
    c_t = 500
    # 终审修复（V4.4.7）：响应含 base64 大图，json.dumps 全量序列化造成瞬时
    # 内存尖峰——入库前经 _media_log_summary 替换为摘要（保留 workspace_path/
    # 数量/错误标记，审计字段契约不变，完整图片可经 workspace_path 找回）
    await _log_usage_and_conversation(
        database,
        s["id"], s.get("name", ""),
        s.get("class_id", 0), s.get("class_name", ""),
        vk["id"], client_ip, model_id,
        [{"role": "user", "content": prompt_text}],
        json.dumps(_media_log_summary(data), ensure_ascii=False),
        p_t, c_t,
    )
    return data
@router.post("/videos/generations")
async def video_generations(request: Request, database=Depends(get_db)):
    """视频生成代理（兼容 Agnes Video 异步任务模式）。
    流程：创建任务 → 返回 task_id / video_id → 前端轮询 /videos/result 查询结果。
    """
    s, _vk = await _auth_student(request, database)
    # 预占时记录 minute_key/hour_key：回滚按原窗口键精确回退（跨分钟/跨小时不重算）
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
        # V6.0：同名模型跨厂商时，上游使用真实模型名（平台内 model_id 为别名）
        _upstream_mid = str(model_config.get("upstream_model_id") or model_id)
        body["model"] = _upstream_mid
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
    except HTTPException:
        # 仅本地参数校验类失败（请求尚未发往上游）回滚学生 RPM/hourly 计数
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    # P2-12：配置读取含 DB 往返，经 to_thread 移出事件循环
    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
    url, extra_headers = await asyncio.to_thread(_resolve_upstream_url, model_config)
    headers = {**extra_headers, "Content-Type": "application/json"}

    prompt_text = str(body.get("prompt", ""))

    # 屏蔽词过滤（终审九批 P2：同步 CPU 扫描移入线程池，防阻塞事件循环）
    filter_result = await asyncio.to_thread(check_text, prompt_text, scene="media")
    if filter_result and filter_result.blocked:
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise HTTPException(400, filter_result.wrong_text)

    # 屏蔽词过滤：negative_prompt
    negative_prompt_text = str(body.get("negative_prompt", ""))
    if negative_prompt_text:
        np_filter_result = await asyncio.to_thread(check_text, negative_prompt_text, scene="media")
        if np_filter_result and np_filter_result.blocked:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)
            raise HTTPException(400, f"negative_prompt {np_filter_result.wrong_text}")

    # V5.1：主流视频协议（Sora / 可灵 / Seedance / 万相 / 海螺 / Veo）走适配器
    from services.media_adapters import LEGACY_VIDEO_FORMATS, create_video
    _vfmt = model_config.get("api_format", "openai") or "openai"
    if _vfmt not in LEGACY_VIDEO_FORMATS:
        from .proxy_common import _upstream_base_url
        _vsem = await _get_student_sem(s["id"])
        _vheld = None
        _vok = False
        try:
            # V5.3 审查修复（P1）：统一锁序（学生在外、全局在内）
            async with _vsem:
                _vheld = await _fast_acquire_upstream()
                try:
                    data = await create_video(_vfmt, _get_shared_client(float(upstream_timeout)),
                                              _upstream_base_url(model_config), headers, body,
                                              create_url=url if model_config.get("full_url") else None)
                except httpx.HTTPError as e:
                    logger.warning("上游服务异常: %s", e)
                    raise HTTPException(502, "上游服务异常，请稍后重试")
                except HTTPException as e:
                    return JSONResponse(status_code=e.status_code, content={"error": str(e.detail)})
            _vok = True
        finally:
            if _vheld is not None:
                _vheld.release()
            if not _vok:
                await _rollback_rate_limit(database, s["id"], minute_key)
                await _rollback_hourly_limit(database, s["id"], hour_key)
        try:
            from utils import utcnow as _utcnow
            await asyncio.to_thread(
                database["video_tasks"].update_one,
                {"student_id": s["id"], "task_key": data["task_id"]},
                {"$setOnInsert": {
                    "student_id": s["id"], "task_key": data["task_id"], "model_id": model_id,
                    "format": _vfmt, "minute_key": minute_key, "hour_key": hour_key,
                    "created_at": _utcnow(), "settled": False,
                }},
                upsert=True,
            )
        except Exception:
            logger.warning("视频任务结算记录写入失败: student=%s", s["id"])
        return data

    # 构建上游请求体
    upstream_body = {
        "model": _upstream_mid,
        "prompt": prompt_text,
    }
    # 可选参数
    for key in ("image", "height", "width", "num_frames", "frame_rate",
                "num_inference_steps", "seed", "negative_prompt", "extra_body"):
        if key in body:
            upstream_body[key] = body[key]

    # ── 上游全局并发 + QPS 控制 ──
    upstream_sem_held = None
    # 终审修复（次数结算）：成功标记模式——未显式成功即回滚预占计数
    # （覆盖上游错误、坏 JSON、客户端断连/协程取消等一切非成功路径）
    success = False
    # P2-12：信号量获取含 DB 配置读取（to_thread 内部化）
    sem = await _get_student_sem(s["id"])
    try:
        # V5.3 审查修复（P1）：统一锁序（学生在外、全局在内）
        async with sem:
            upstream_sem_held = await _fast_acquire_upstream()
            try:
                client = _get_shared_client(float(upstream_timeout))
                resp, data = await _post_json_limited(
                    client, url, json_body=upstream_body, headers=headers)
            except httpx.HTTPError as e:
                logger.warning("上游服务异常: %s", e)
                raise HTTPException(502, "上游服务异常，请稍后重试")

            if resp.status_code >= 400:
                # 安全处理：只提取结构化错误信息，不直接透传上游原始响应
                err_msg = f"上游服务返回 HTTP {resp.status_code}"
                try:
                    err_obj = json.loads(resp.text)
                    if isinstance(err_obj, dict) and "error" in err_obj:
                        err_msg = err_obj["error"].get("message", err_msg) if isinstance(err_obj["error"], dict) else str(err_obj["error"])[:200]
                        err_msg = err_msg[:200]
                except Exception:
                    pass
                return JSONResponse(status_code=resp.status_code, content={"error": _safe_err(err_msg)})

            if data is None:
                # 终审修复（P2）：HTTP<400 但响应体非法 JSON——回滚计数
                logger.warning("上游响应非法 JSON: url=%s", url[:120])
                raise HTTPException(502, "上游返回的数据格式异常")
            success = True
    finally:
        if upstream_sem_held is not None:
            upstream_sem_held.release()
        if not success:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)

    # 终审修复（P1-3）：上游业务状态码检查（与音乐端点对齐）——HTTP 200 但
    # 业务失败（参数非法/内容审核拒绝等）不能算作使用
    if isinstance(data, dict):
        _base_resp = data.get("base_resp") or {}
        if _base_resp.get("status_code", 0) != 0:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)
            return JSONResponse(status_code=400, content={"error": _safe_err(_base_resp.get("status_msg") or "视频任务创建失败")})

    # 终审修复（次数结算语义）：创建任务不结算"1 次使用"——写入 video_tasks
    # 结算记录（(student_id, task_key) 唯一索引防重复），任务轮询到 completed
    # 时结算一次、failed/error 时按记录的原窗口键回滚创建时预占的计数。
    # 原"创建成功即写 usage_log"逻辑移除（与完成时结算双计，且完成轮询
    # 重复写日志导致同一任务被多次计数）。
    try:
        from utils import utcnow as _utcnow
        _task_key = str(data.get("video_id") or data.get("task_id") or data.get("id") or "").strip()
        if _task_key:
            # 终审修复：async 路径同步 pymongo 调用移入线程池，不阻塞事件循环
            await asyncio.to_thread(
                database["video_tasks"].update_one,
                {"student_id": s["id"], "task_key": _task_key},
                {"$setOnInsert": {
                    "student_id": s["id"],
                    "task_key": _task_key,
                    "model_id": model_id,  # 终审修复（P2-16）：结算归属取创建时模型
                    "minute_key": minute_key,
                    "hour_key": hour_key,
                    "created_at": _utcnow(),
                    "settled": False,
                }},
                upsert=True,
            )
    except Exception:
        logger.warning("视频任务结算记录写入失败: student=%s", s["id"])

    data = _rewrite_external_urls(data)
    return data


async def _settle_video_task(database, request, s, vk, task_key: str, status_val: str,
                             model_id: str, result_text: str) -> None:
    """视频任务终态结算（与旧流程同口径）：completed 幂等计 1 次使用；failed 回滚创建时预占。"""
    try:
        if status_val == "completed":
            _rec = await asyncio.to_thread(
                database["video_tasks"].find_one_and_update,
                {"student_id": s["id"], "task_key": task_key, "settled": False},
                {"$set": {"settled": True}},
            )
            if _rec:
                await _log_usage_and_conversation(
                    database, s["id"], s.get("name", ""), s.get("class_id", 0), s.get("class_name", ""),
                    vk["id"], _get_client_ip(request), _rec.get("model_id") or model_id,
                    [{"role": "user", "content": f"[video task] {task_key}"}], result_text, 1, 500,
                )
        elif status_val == "failed":
            _rec = await asyncio.to_thread(
                database["video_tasks"].find_one_and_delete,
                {"student_id": s["id"], "task_key": task_key, "settled": False})
            if _rec and _rec.get("minute_key"):
                await _rollback_rate_limit(database, _rec["student_id"], _rec["minute_key"])
                await _rollback_hourly_limit(database, _rec["student_id"], _rec.get("hour_key"))
    except Exception:
        logger.exception("视频任务结算失败: task=%s", task_key)


@router.get("/videos/content")
async def video_content(request: Request, task_id: str = "", model_id: str = "",
                        database=Depends(get_db)):
    """V5.1：需上游鉴权才能下载的视频成品（Sora / Veo）由服务端携带密钥代理。

    下载地址取自本人任务记录；上游响应也不可信，逐跳验证公网地址并固定解析 IP。
    仅向配置的上游同源地址，或官方 Veo 的 Google API 下载地址发送鉴权头。
    """
    s, _vk = await _auth_student(request, database)
    if not task_id or not model_id:
        raise HTTPException(400, "缺少 task_id 或 model_id")
    rec = await asyncio.to_thread(database["video_tasks"].find_one,
                                  {"student_id": s["id"], "task_key": task_id})
    if not rec or not rec.get("content_uri"):
        raise HTTPException(404, "视频不存在或尚未完成")
    model_config = await _check_model(database, rec.get("model_id") or model_id)
    from services.media_adapters import content_headers
    _u0, _hdrs = await asyncio.to_thread(_resolve_upstream_url, model_config)
    uri = rec["content_uri"]
    # 上游给出的成品地址也需防 SSRF：复用公网下载的逐跳 DNS 固定与大小限制。
    # 鉴权信任来源是管理员配置的上游，而不是上游响应中的首个 content_uri。
    _max_dl_rpm = await asyncio.to_thread(_get_rate_config, "max_download_rpm", 30)
    await _check_rate_limit(database, s["id"], max_rpm=_max_dl_rpm, kind="download")
    _dl_sem = await _get_upstream_sem()
    await _dl_sem.acquire()
    try:
        upstream = httpx.URL(_u0)
        def auth_allowed(target):
            same_origin = (target.scheme, target.host, target.port) == (upstream.scheme, upstream.host, upstream.port)
            google_api = lambda host: host == "googleapis.com" or host.endswith(".googleapis.com")
            official_veo = (rec.get("format") == "veo" and upstream.scheme == "https"
                            and target.scheme == "https" and target.port in (None, 443)
                            and google_api(upstream.host) and google_api(target.host))
            return same_origin or official_veo

        headers = content_headers(rec.get("format", ""), uri, _hdrs)
        client = _get_shared_client(300.0)
        current = uri
        resp = None
        for _ in range(5):
            current, pin_ip = await asyncio.to_thread(_validate_and_pin_public_http_url, current)
            target = httpx.URL(current)
            if target.username or target.password:
                raise HTTPException(400, "下载地址不允许包含认证信息")
            send_headers = dict(headers) if auth_allowed(target) else {}
            send_headers["Host"] = target.netloc.decode("ascii")
            extensions = {"sni_hostname": target.host} if target.scheme == "https" else {}
            req = client.build_request("GET", target.copy_with(host=pin_ip),
                                       headers=send_headers, extensions=extensions)
            resp = await client.send(req, stream=True, follow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                await resp.aclose()
                if not location:
                    raise HTTPException(502, "上游重定向缺少 Location")
                current = urljoin(current, location)
                continue
            break
        else:
            raise HTTPException(502, "重定向次数过多")
        if resp is None or resp.status_code >= 400:
            status = resp.status_code if resp is not None else 0
            if resp is not None:
                await resp.aclose()
            raise HTTPException(502, f"上游返回 {status}")
        length = resp.headers.get("content-length", "")
        if length.isdigit() and int(length) > MAX_PROXY_DOWNLOAD_BYTES:
            await resp.aclose()
            raise HTTPException(413, "文件过大，无法代理下载")
    except httpx.HTTPError as e:
        _dl_sem.release()
        logger.warning("视频成品下载异常: %s", e)
        raise HTTPException(502, "下载失败，请稍后重试")
    except BaseException:
        # 请求阶段失败（含 HTTPException / 取消）：归还信号量后原样上抛
        _dl_sem.release()
        raise

    async def _stream():
        total = 0
        try:
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_PROXY_DOWNLOAD_BYTES:
                    break
                yield chunk
        finally:
            await resp.aclose()
            _dl_sem.release()  # 流结束（含客户端断开）后归还并发信号量

    return StreamingResponse(_stream(), media_type=resp.headers.get("content-type", "video/mp4"),
                             headers={"Content-Disposition": 'attachment; filename="video.mp4"',
                                      "X-Content-Type-Options": "nosniff"})


@router.get("/videos/result")
async def video_result(
    request: Request,
    video_id: str = "",
    task_id: str = "",
    model_id: str = "",
    database=Depends(get_db),
):
    """查询视频生成结果（Agnes Video 异步轮询）。
    优先使用 video_id 查询，兼容 task_id 查询。
    注意：轮询不再套用生成配额（max_rpm / max_student_hourly）——视频异步生成期间
    前端每 2-5 秒轮询一次，标准配额会被轮询本身耗尽。改用独立的轮询专用每分钟上限
    （max_video_poll_rpm，默认 30 次/分钟）：既防单学生高频打上游 GET，又不破坏轮询。
    仅本地参数校验类失败（请求发往上游之前）回滚轮询计数；上游失败保留计数（防刷配额）。
    """
    s, vk = await _auth_student(request, database)
    # 轮询防滥用：套用 _check_rate_limit 预占模式，但使用独立更高的每分钟上限，
    # 且使用独立 kind="video_poll" 计数域（V4.4.6 修复 S1：此前与生成/对话共用
    # kind="proxy" 计数器，视频生成期间的高频轮询会耗尽聊天配额导致 429 误拦）
    poll_minute_key = await _check_rate_limit(
        database, s["id"],
        max_rpm=await asyncio.to_thread(_get_rate_config, "max_video_poll_rpm", 30), kind="video_poll")

    poll_upstream_failed = False
    try:
        if not video_id and not task_id:
            raise HTTPException(400, "缺少 video_id 或 task_id")

        # 安全检查：拒绝 task_id 中的路径穿越字符
        if task_id and ("/" in task_id or ".." in task_id):
            raise HTTPException(400, "task_id 包含非法字符")

        # 终审修复（P2）：轮询任务归属校验——video_tasks 记录存在但归属其他
        # 学生时返回 404（原实现无归属校验，拿到任意 video_id/task_id 即可
        # 轮询他人任务并驱动次数结算）。无记录视为历史遗留任务放行：老任务
        # 创建时未写 video_tasks，且轮询仅展示/结算，无记录时无可泄露字段。
        _tk = str(video_id or task_id)
        try:
            # 终审修复：async 路径同步 pymongo 调用移入线程池，不阻塞事件循环
            _tk_rec = await asyncio.to_thread(database["video_tasks"].find_one, {"task_key": _tk})
        except Exception:
            # 测试桩/DB 异常时按"无记录"处理，不阻断历史任务轮询（安全方向）
            _tk_rec = None
        if _tk_rec is not None and str(_tk_rec.get("student_id", "")) != str(s["id"]):
            raise HTTPException(404, "视频任务不存在")

        # 获取模型配置以确定上游 URL 和 Key
        if not model_id:
            raise HTTPException(400, "缺少 model_id")
        model_config = await _check_model(database, model_id)

        from services.media_adapters import LEGACY_VIDEO_FORMATS, poll_video
        _vfmt = model_config.get("api_format", "openai") or "openai"
        if _vfmt not in LEGACY_VIDEO_FORMATS:
            # V5.1 新协议：任务必须有本人创建记录（任务标识来自上游，防伪造轮询）
            if _tk_rec is None:
                raise HTTPException(404, "视频任务不存在")
            from .proxy_common import _upstream_base_url
            _ut = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
            _u0, _hdrs = await asyncio.to_thread(_resolve_upstream_url, model_config)
            try:
                result = await poll_video(_vfmt, _get_shared_client(float(_ut)),
                                          _upstream_base_url(model_config), _hdrs, _tk,
                                          _tk_rec.get("model_id") or model_id)
            except httpx.HTTPError as e:
                poll_upstream_failed = True
                logger.warning("上游服务异常: %s", e)
                raise HTTPException(502, "上游服务异常，请稍后重试")
            except HTTPException:
                poll_upstream_failed = True
                raise
            if result.get("content_uri"):
                await asyncio.to_thread(
                    database["video_tasks"].update_one, {"_id": _tk_rec["_id"]},
                    {"$set": {"content_uri": result["content_uri"]}})
                result["video_url"] = (f"/v1/videos/content?task_id={quote(_tk, safe='')}"
                                       f"&model_id={quote(model_id, safe='')}")
            result.pop("content_uri", None)
            result["task_id"] = _tk
            await _settle_video_task(database, request, s, vk, _tk, result["status"], model_id,
                                     json.dumps({k: v for k, v in result.items()}, ensure_ascii=False))
            return result

        # P2-12：配置读取含 DB 往返，经 to_thread 移出事件循环
        upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
        url_base, extra_headers = await asyncio.to_thread(_resolve_upstream_url, model_config)
        headers = {**extra_headers, "Content-Type": "application/json"}

        # 构建查询 URL（参数做 URL 编码）
        if video_id:
            # 推荐方式：/agnesapi?video_id=xxx
            # 终审修复：仅当 url_base 以 /videos 结尾时剥掉后缀再拼 /agnesapi——
            # 原 replace("/v1/videos","") 是全串替换，管理员把 api_url 配成
            # …/v1 时生成 URL 为 …/v1/videos，轮询 URL 会变成 …/v1/agnesapi
            # 而非约定的 {base}/agnesapi，导致轮询 404（与生成 URL 规范化逻辑对称）
            _poll_base = url_base.rstrip("/")
            if _poll_base.endswith("/videos"):
                _poll_base = _poll_base[: -len("/videos")]
            query_url = _poll_base + f"/agnesapi?video_id={quote(video_id, safe='')}"
            if model_id:
                query_url += f"&model_name={quote(model_id, safe='')}"
        else:
            # 兼容旧方式：/v1/videos/{task_id}
            query_url = url_base.rstrip("/") + f"/{quote(task_id, safe='')}"

        try:
            client = _get_shared_client(float(upstream_timeout))
            # 终审修复（P2）：视频结果查询响应无大小上限——上游异常返回超大
            # 响应时整块读入内存无上限（每 2-5 秒轮询一次，可反复撑内存）。
            # 改流式读取：Content-Length 预检 + 边读边截断，超限抛 413
            # （_read_response_limited 内部已关闭连接回收）。读取完成后回填
            # resp._content，下方 status/result 解析路径不变。
            _req = client.build_request("GET", query_url, headers=headers)
            resp = await client.send(_req, stream=True)
            try:
                _resp_bytes = await _read_response_limited(resp, MAX_VIDEO_RESULT_BYTES)
            except HTTPException:
                # 上游返回超大响应（异常行为）：与上游失败同语义保留轮询计数，
                # 由外层 except HTTPException 统一回滚逻辑处理（此处置位不回滚）
                poll_upstream_failed = True
                raise
            resp._content = _resp_bytes
        except httpx.HTTPError as e:
            poll_upstream_failed = True
            logger.warning("上游服务异常: %s", e)
            raise HTTPException(502, "上游服务异常，请稍后重试")

        if resp.status_code >= 400:
            # 上游失败保留轮询计数（防"失败即回滚"绕过限流），无需回滚
            # 安全处理：只提取结构化错误信息，不直接透传上游原始响应
            err_msg = f"上游服务返回 HTTP {resp.status_code}"
            try:
                err_obj = json.loads(resp.text)
                if isinstance(err_obj, dict):
                    if "error" in err_obj:
                        e = err_obj["error"]
                        err_msg = e.get("message", str(e)[:200]) if isinstance(e, dict) else str(e)[:200]
                    elif "message" in err_obj:
                        err_msg = str(err_obj["message"])[:200]
                    elif "base_resp" in err_obj:
                        base_resp = err_obj.get("base_resp", {})
                        if base_resp.get("status_code", 0) != 0:
                            err_msg = str(base_resp.get("status_msg", err_msg))[:200]
            except Exception:
                pass
            return JSONResponse(status_code=resp.status_code, content={"error": _safe_err(err_msg)})

        result = resp.json()

        # ── 任务终态处理：次数结算（终审修复，次数结算语义）──
        # 视频任务在上游异步执行，用户离开页面后仍会完成；任务创建时的预占计数
        # 记录在 video_tasks（见 video_generations）。
        #   completed → 幂等结算 1 次使用：仅首次（settled=False 且查无则改）写
        #     usage_log/conversation_log，标记 settled 后重复轮询不再计数——
        #     原实现每次轮询命中 completed 都写日志（同一任务多计 + 日志无限膨胀）。
        #   failed/error → 失败不算使用：按创建时记录的原窗口键回滚 RPM/hourly
        #     预占计数并删除记录（find_one_and_delete 幂等，记录不存在不重复回滚；
        #     老任务无记录时保持原计数不变，安全方向）。
        try:
            status_val = ""
            if isinstance(result, dict):
                status_val = str(result.get("status", ""))
                inner = result.get("data")
                if not status_val and isinstance(inner, dict):
                    status_val = str(inner.get("status", ""))

            if status_val == "completed":
                # 终审修复：async 路径同步 pymongo 调用移入线程池，不阻塞事件循环
                _rec = await asyncio.to_thread(
                    database["video_tasks"].find_one_and_update,
                    {"student_id": s["id"], "task_key": _tk, "settled": False},
                    {"$set": {"settled": True}},
                )
                if _rec:
                    client_ip = _get_client_ip(request)
                    # 终审修复（P2-16）：结算归属 model 名取创建任务时的记录
                    # （老任务无记录字段时回退轮询参数）——原取客户端轮询参数，
                    # 同一任务被以任意 model_id 轮询即可污染用量统计
                    _settle_model = _rec.get("model_id") or model_id
                    await _log_usage_and_conversation(
                        database,
                        s["id"], s.get("name", ""),
                        s.get("class_id", 0), s.get("class_name", ""),
                        vk["id"], client_ip, _settle_model,
                        [{"role": "user", "content": f"[video task] {video_id or task_id}"}],
                        json.dumps(result, ensure_ascii=False),
                        1, 500,
                    )
            elif status_val in ("failed", "error", "failure"):
                # 终审修复：async 路径同步 pymongo 调用移入线程池，不阻塞事件循环
                _rec = await asyncio.to_thread(
                    database["video_tasks"].find_one_and_delete,
                    {"student_id": s["id"], "task_key": _tk})
                if _rec and _rec.get("minute_key"):
                    await _rollback_rate_limit(database, _rec["student_id"], _rec["minute_key"])
                    await _rollback_hourly_limit(database, _rec["student_id"], _rec.get("hour_key"))
                    logger.info("视频任务失败已回滚创建时计数: student=%s, task=%s", s["id"], _tk)
        except Exception:
            logger.exception("视频结果持久化失败: video_id=%s task_id=%s", video_id, task_id)

        return result
    except HTTPException:
        # 仅本地参数校验类失败（发往上游前，如缺 video_id/model_id、非法 task_id）
        # 回滚轮询计数；上游失败（httpx 异常 → 502）保留计数（防"失败即回滚"绕过）
        if not poll_upstream_failed:
            await _rollback_rate_limit(database, s["id"], poll_minute_key, kind="video_poll")
        raise


@router.post("/music/generation")
async def music_generation(request: Request, database=Depends(get_db)):
    """音乐生成代理（MiniMax Music 格式）。
    支持文本生成音乐（music-2.6）和翻唱（music-cover）两种模式。

    注意（MiniMax 官方限制）：翻唱（music-cover）无音色/性别参数——人声音色
    跟随参考音频，prompt 仅描述风格（10-300 字符），其中性别描述不保证生效；
    文生乐（music-01）指定音色需上传干声样本（refer_voice）或声音克隆
    （refer_vocal）。前端已在翻唱界面提示此限制。
    """
    s, vk = await _auth_student(request, database)
    # 预占时记录 minute_key/hour_key：回滚按原窗口键精确回退（跨分钟/跨小时不重算）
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
        # V6.0：同名模型跨厂商时，上游使用真实模型名（平台内 model_id 为别名）
        _upstream_mid = str(model_config.get("upstream_model_id") or model_id)
        body["model"] = _upstream_mid
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
    except HTTPException:
        # 仅本地参数校验类失败（请求尚未发往上游）回滚学生 RPM/hourly 计数
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    # P2-12：信号量获取与超时配置读取均含 DB 往返，经 to_thread 移出事件循环
    sem = await _get_student_sem(s["id"])
    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
    client_ip = _get_client_ip(request)
    url, extra_headers = await asyncio.to_thread(_resolve_upstream_url, model_config)
    headers = {**extra_headers, "Content-Type": "application/json"}

    # ── 翻唱模型两步流程（MiniMax）──
    # music-cover 系列需要先 POST /v1/music_cover_preprocess（上传音频拿 cover_feature_id），
    # 再 POST /v1/music_generation（携带 cover_feature_id 生成翻唱）。
    # 修复：api_url 可能直接配置为完整端点（如 .../music_cover_preprocess），
    # 原 _resolve_upstream_url 会二次拼接导致 404。
    is_cover_model = "cover" in str(_upstream_mid).lower() or "music_cover" in (model_config.get("api_url") or "")
    preprocess_url = None
    if is_cover_model:
        _api_raw = (model_config.get("api_url") or "").rstrip("/")
        # V5.3 审查修复（P2）：按 URL 路径判定，完整 URL 带查询串时同样生效
        from urllib.parse import urlparse as _urlparse, urlunparse as _urlunparse
        _p = _urlparse(_api_raw)
        _path = (_p.path or "").rstrip("/")
        if _path.endswith("/music_cover_preprocess"):
            preprocess_url = _api_raw
            url = _urlunparse(_p._replace(path=_path[: -len("/music_cover_preprocess")]
                                          + "/music_generation", query="", fragment="")).rstrip("/")
        elif _path.endswith("/music_generation"):
            preprocess_url = _urlunparse(_p._replace(path=_path[: -len("/music_generation")]
                                                     + "/music_cover_preprocess", query="", fragment="")).rstrip("/")
            url = _api_raw
        else:
            preprocess_url = _api_raw.rstrip("/") + "/v1/music_cover_preprocess"
            url = _api_raw.rstrip("/") + "/v1/music_generation"
    prompt_text = str(body.get("prompt", ""))
    lyrics_text = str(body.get("lyrics", ""))

    # 屏蔽词过滤：检查音乐描述和歌词（终审九批 P2：同步 CPU 扫描移入线程池）
    for text_to_check, label in [(prompt_text, "描述"), (lyrics_text, "歌词")]:
        if not text_to_check:
            continue
        filter_result = await asyncio.to_thread(check_text, text_to_check, scene="media")
        if filter_result and filter_result.blocked:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)
            logger.info("音乐生成内容过滤拦截: student=%s, field=%s, category=%s, matched=%s",
                         s["id"], label, filter_result.category_label, filter_result.matched_term)
            raise HTTPException(400, f"音乐{label}{filter_result.wrong_text}")

    # 确保非流式且输出格式为 hex（前端需要 hex 数据来构造 Blob 用于播放和下载）
    body.setdefault("stream", False)
    body.setdefault("output_format", "hex")

    # ── 翻唱模式：如果 audio_url 指向本平台网盘，自动转为 base64 ──
    # MiniMax 不认平台 /raw URL（路径不带音频扩展名），需由后端读取文件后以 base64 发送
    audio_url = body.get("audio_url", "")
    if audio_url:
        try:
            import urllib.parse as _up
            from pathlib import Path as _Path
            _parsed = _up.urlparse(audio_url)
            if _parsed.path.endswith("/student/workspace/raw"):
                _qp = _up.parse_qs(_parsed.query)
                _fp = (_qp.get("fp", [""])[0] or "").strip()
                if _fp:
                    _ws_root = (_Path(__file__).resolve().parent.parent.parent / "data" / "workspaces" / s["id"]).resolve()
                    _file_path = (_ws_root / _fp).resolve()
                    try:
                        _file_path.relative_to(_ws_root)
                    except ValueError:
                        raise HTTPException(403, "文件路径非法")
                    if not _file_path.exists() or not _file_path.is_file():
                        raise HTTPException(400, f"网盘文件不存在: {_fp}")
                    if _file_path.stat().st_size > 50 * 1024 * 1024:
                        raise HTTPException(400, "参考音频不能超过 50MB")
                    import base64 as _b64
                    # P2-10：大文件（≤50MB）读取为同步磁盘 IO，移入线程池避免阻塞事件循环
                    _audio_bytes = await asyncio.to_thread(_file_path.read_bytes)
                    body["audio_base64"] = _b64.b64encode(_audio_bytes).decode("ascii")
                    body.pop("audio_url", None)
                    logger.info("翻唱参考音频从网盘读取: student=%s, file=%s, size=%d",
                                 s["id"], _fp, len(_audio_bytes))
        except HTTPException:
            # 本地参数/文件校验类失败（请求尚未发往上游）：归还 RPM/hourly 预占后 re-raise
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)
            raise

    # ── 上游全局并发 + QPS 控制 ──
    upstream_sem_held = None
    # 终审修复（次数结算）：成功标记模式——未显式成功即回滚预占计数
    # （覆盖上游错误、坏 JSON、客户端断连/协程取消等一切非成功路径）
    success = False
    try:
        # V5.3 审查修复（P1）：统一锁序（学生在外、全局在内）
        async with sem:
            upstream_sem_held = await _fast_acquire_upstream()
            try:
                client = _get_shared_client(float(upstream_timeout))
                # ── 翻唱两步流程：先预处理拿 cover_feature_id ──
                if preprocess_url:
                    if not body.get("audio_base64"):
                        # 本地参数校验失败：raise 走 finally 回滚 RPM/hourly 预占
                        raise HTTPException(400, "翻唱模式需要参考音频（请选择网盘音频文件）")
                    # MiniMax 官方 music_cover_preprocess 必填：model="music-cover" + audio_base64
                    # （修复：缺 model 参数返回 invalid params）
                    pre_body = {
                        "model": "music-cover",
                        "audio_base64": body["audio_base64"],
                        "audio_format": body.get("audio_format") or "mp3",
                    }
                    logger.info("翻唱预处理: url=%s", preprocess_url)
                    # 终审修复（P2）：预处理响应加大小上限——原 client.post 整块
                    # 读入，上游异常返回超大 JSON 时内存先撑且无上限。复用
                    # _post_json_limited 流式读取+截断（超限抛 413，由 finally
                    # 回滚预占计数，与本地参数校验失败同路径）
                    pre_resp, pre_data = await _post_json_limited(
                        client, preprocess_url, json_body=pre_body, headers=headers)
                    if pre_resp.status_code >= 400:
                        _pre_err = f"HTTP {pre_resp.status_code}"
                        if isinstance(pre_data, dict):
                            _br = pre_data.get("base_resp", {}) or {}
                            if _br.get("status_code", 0) != 0:
                                _pre_err = str(_br.get("status_msg", _pre_err))
                        raise HTTPException(502, f"翻唱音频预处理失败：{_safe_err(_pre_err)}")
                    if not isinstance(pre_data, dict):
                        # 终审修复（P2）：预处理返回非法 JSON/非对象——明确失败
                        # （原 pre_resp.json() 抛异常 → 500）
                        raise HTTPException(502, "翻唱音频预处理返回的数据格式异常")
                    _data_obj = pre_data.get("data")
                    _cover_fid = _data_obj.get("cover_feature_id") if isinstance(_data_obj, dict) else None
                    if not _cover_fid:
                        _cover_fid = pre_data.get("cover_feature_id")
                    if not _cover_fid:
                        _pre_err = ""
                        _br = pre_data.get("base_resp", {}) or {}
                        if _br.get("status_code", 0) != 0:
                            _pre_err = str(_br.get("status_msg", ""))
                        raise HTTPException(502, f"翻唱音频预处理未返回特征ID{('：' + _safe_err(_pre_err)) if _pre_err else ''}")
                    # 第二步请求体：携带 cover_feature_id + lyrics，移除音频数据字段。
                    # MiniMax 翻唱必填 lyrics：优先用前端提供的，否则用 preprocess 识别的
                    # formatted_lyrics；都没有时明确提示（修复：缺 lyrics 返回 invalid params）。
                    _pre_lyrics = (pre_data.get("formatted_lyrics") or "") if isinstance(pre_data, dict) else ""
                    _cover_lyrics = str(body.get("lyrics") or "").strip() or str(_pre_lyrics).strip()
                    body = {k: v for k, v in body.items() if k not in ("audio_base64", "audio_format", "file_name")}
                    body["cover_feature_id"] = _cover_fid
                    if _cover_lyrics:
                        body["lyrics"] = _cover_lyrics
                    else:
                        raise HTTPException(400, "未能从参考音频识别歌词，请手动填写歌词后再生成翻唱")
                # ── 第二步：音乐生成请求 ──
                logger.info("音乐生成请求: url=%s, model=%s, body_keys=%s", url, model_id, list(body.keys()))
                resp, data = await _post_json_limited(client, url, json_body=body, headers=headers)
                logger.info("音乐生成响应: status=%d, content_length=%s", resp.status_code, resp.headers.get("content-length", "unknown"))
            except httpx.HTTPError as e:
                logger.warning("上游服务异常: %s", e)
                raise HTTPException(502, "上游服务异常，请稍后重试")

            if resp.status_code >= 400:
                # 安全处理：只提取结构化错误信息，不直接透传上游原始响应
                err_msg = f"上游服务返回 HTTP {resp.status_code}"
                try:
                    err_obj = json.loads(resp.text)
                    if isinstance(err_obj, dict):
                        base_resp = err_obj.get("base_resp", {})
                        if base_resp.get("status_code", 0) != 0:
                            err_msg = str(base_resp.get("status_msg", err_msg))[:200]
                        elif "error" in err_obj:
                            err_msg = err_obj["error"].get("message", err_msg) if isinstance(err_obj["error"], dict) else str(err_obj["error"])[:200]
                            err_msg = err_msg[:200]
                except Exception:
                    pass
                return JSONResponse(status_code=resp.status_code, content={"error": _safe_err(err_msg)})

            if data is None or not isinstance(data, dict):
                # 终审修复（P2）：HTTP<400 但响应体非法 JSON，或 HTTP 200 返回
                # 数组/标量等非 dict——原逻辑在下方 data.get 抛 AttributeError
                # → 500 且 success=True 已置位导致 finally 不回滚计数。与视频
                # 端点守卫对齐：非 dict 视为"上游数据格式异常"并回滚预占计数。
                logger.warning("上游响应非法 JSON 或非对象: url=%s", url[:120])
                raise HTTPException(502, "上游返回的数据格式异常")
            success = True
    finally:
        if upstream_sem_held is not None:
            upstream_sem_held.release()
        if not success:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)

    # 检查 MiniMax 业务状态码（data 经上方守卫保证为 dict）
    base_resp = data.get("base_resp", {})
    if base_resp.get("status_code", 0) != 0:
        # 业务失败（上游返回成功 HTTP 但业务码非 0）：归还 RPM/hourly 预占后再返回
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        return JSONResponse(status_code=400, content={"error": _safe_err(base_resp.get("status_msg") or "音乐生成失败")})

    # 校验音频十六进制数据合法性，并统一为列表格式
    import re as _hex_re
    _raw_data = data.get("data")
    # MiniMax 响应 data 可能是单曲 dict 或多曲 list，统一为 list
    music_data_list = [_raw_data] if isinstance(_raw_data, dict) else (_raw_data or [])
    for _music_item in music_data_list:
        if isinstance(_music_item, dict):
            _audio_hex = _music_item.get("audio", "")
            if _audio_hex and not _hex_re.fullmatch(r'[0-9a-fA-F]*', _audio_hex):
                logger.warning("音乐响应 audio 包含非法字符，已置空")
                _music_item["audio"] = ""
                _music_item["error"] = "invalid_hex"

    # ── 持久化：将音频解码并保存到学生工作区 ──
    # 前端之前需要把 hex 数据存 localStorage（有 5MB 上限），大文件会被截断。
    # 现在后端解码后直接写入工作区，前端历史只存 workspace_path，可靠且无限容。
    _audio_idx = 0
    for _music_item in music_data_list:
        if not isinstance(_music_item, dict):
            continue
        _audio_hex = _music_item.get("audio", "")
        if not _audio_hex or _music_item.get("error"):
            continue
        try:
            _audio_bytes = bytes.fromhex(_audio_hex)
            _fmt = str(body.get("audio_setting", {}).get("format", "mp3")).lower().strip()
            if _fmt not in {"mp3", "wav", "m4a", "flac", "ogg"}:
                _fmt = "mp3"
            _ts = int(_time_module.time() * 1000)
            _ext = f".{_fmt}"
            _audio_filename = f"music_{_ts}_{_audio_idx}{_ext}"
            # 终审修复（P2）：工作区写入为同步磁盘 IO（rglob 目录大小统计 +
            # write_bytes），移出事件循环避免阻塞并发请求
            _wsp = await asyncio.to_thread(_save_to_student_workspace, s["id"], _audio_bytes, "generated_audio", _audio_filename)
            _music_item["workspace_path"] = _wsp
            logger.info("音频已持久化到工作区: student=%s, path=%s, size=%d", s["id"], _wsp, len(_audio_bytes))
        except Exception as _e:
            logger.warning("音频工作区持久化失败: %s", _e)
            # 持久化失败不阻断流程，前端仍可用 hex 数据
        _audio_idx += 1

    # 记录用量
    p_t = max((len(prompt_text) + len(lyrics_text)) // 4, 1)
    c_t = 500
    # 终审修复（V4.4.7）：响应含 hex 音频大字段，入库前经 _media_log_summary
    # 替换为摘要（保留 workspace_path/数量/错误标记，完整音频可经 workspace_path 找回）
    await _log_usage_and_conversation(
        database,
        s["id"], s.get("name", ""),
        s.get("class_id", 0), s.get("class_name", ""),
        vk["id"], client_ip, model_id,
        [{"role": "user", "content": f"[音乐生成] prompt: {prompt_text}\nlyrics: {lyrics_text}"}],
        json.dumps(_media_log_summary(data), ensure_ascii=False),
        p_t, c_t,
    )
    return data


@router.post("/download-token")
async def generate_download_token(
    request: Request,
    database=Depends(get_db),
    s: dict = Depends(get_current_student),
):
    """为媒体下载生成短效 HMAC 签名令牌。

    前端将 <img>/<video> 标签的 src 指向 /api/download?signed=TOKEN，
    避免在 URL 中暴露真实 API key。令牌 5 分钟后过期且与签发用户绑定。
    """
    # 终审修复（P1）：与其余 /v1/* 端点对齐——请求体 ≤2MB（原为 body: dict
    # 直读，数百 MB JSON 即可 OOM 打挂 worker）；url 截断防超长令牌
    from .proxy_common import _read_body_limited
    body: dict[str, Any] = await _read_body_limited(request)
    url = str(body.get("url", "")).strip()
    if not url:
        raise HTTPException(400, "缺少 url 参数")
    if len(url) > 2048:
        raise HTTPException(400, "url 过长")
    import time
    # get_current_student 返回 to_dict 结果（_id 已改名 id），取 s["id"]
    sid = str(s.get("id") or s.get("_id") or "")
    if not sid:
        raise HTTPException(401, "Token 无效：缺少用户标识")
    return {
        "signed": make_signed_token("dl", {
            "u": url,
            "s": sid,
            "e": int(time.time()) + 300,  # 5 分钟过期
        }),
        "expires_in": 300,
    }


@router.get("/download")
async def proxy_download(
    request: Request,
    url: str = "",
    signed: str = "",
    database=Depends(get_db),
):
    """代理下载跨域资源（图片/视频等），支持两种认证方式：
    - Authorization 头（fetch 调用，优先）
    - ?signed=HMAC_TOKEN（<img>/<video> 标签，短效安全令牌，不泄露 API key）

    安全修复：?token=API_KEY 认证方式已下线——完整虚拟 Key 出现在 URL 中，
    会被 nginx/gunicorn 访问日志、浏览器历史、Referer 头记录（安全报告 #5）。
    """
    import time as _time

    # ── 方式 1: HMAC 短签令牌（推荐，不泄露 API key） ──
    _signed_ok = False
    if signed:
        try:
            payload = parse_signed_token("dl", signed)
        except Exception:
            raise HTTPException(401, "下载令牌无效或已过期")
        if not payload.get("u") or not payload.get("s"):
            raise HTTPException(401, "下载令牌不完整")
        if _time.time() > payload.get("e", 0):
            raise HTTPException(401, "下载令牌已过期，请刷新页面重试")
        url = payload["u"]
        _signed_ok = True  # HMAC 签名验证通过，跳过下游 API key 查找

    if not _signed_ok:
        # 方式 2：Authorization 头（fetch）
        auth = request.headers.get("Authorization", "")
        if not auth.lower().startswith("bearer "):
            raise HTTPException(401, "缺少认证信息")
        s, vk = await _auth_student(request, database)
    else:
        # HMAC 签名已验证 → 从 payload 取 student_id 做快捷查找（无需 API key）
        # 终审修复（P2）：学生 ID 可能为 int/str（_auth_student 兼容），
        # 非 24 位 hex 时 ObjectId 抛 InvalidId → 500，改回 401
        try:
            student_oid = ObjectId(payload["s"])
        except Exception:
            raise HTTPException(401, "下载令牌无效或已过期")
        s = await asyncio.get_running_loop().run_in_executor(None, lambda: database["students"].find_one({"_id": student_oid}))
        if not s or not s.get("is_active", True):
            raise HTTPException(403, "学生账号无效或已停用")
        # 修复：补查班级启用状态（与 _auth_student 的行为一致）
        _coid = s.get("class_id")
        if _coid:
            try:
                _coid = ObjectId(_coid)
            except Exception:
                _coid = None
            _cls = await asyncio.get_running_loop().run_in_executor(
                None, lambda: database["classes"].find_one({"_id": _coid})) if _coid else None
            if _cls is None or not _cls.get("is_active", True):
                raise HTTPException(403, "所在班级已停用")
        s = to_dict(s)  # 转为统一格式（_id→id），下游 _check_rate_limit 及日志依赖 s["id"]
        vk = None  # 签名路径不关联 virtual_key

    # 修复：下载是只读资源获取，不扣减生成配额（max_rpm / max_student_hourly）。
    # 原实现每次图片/视频下载都 +1 计数——一次生成 4 张图前端逐张下载即扣 4 次，
    # 历史图片回看再扣，与视频轮询同类问题（生成配额被只读操作耗尽）。
    # 终审修复：但仍需独立的 kind="download" 分钟级限流 + 上游并发信号量——
    # 原注释称"防滥用由 upstream_sem 兜底"但下载路径从未 acquire（仅取共享连接池），
    # 学生脚本并发拉取最高 200MB 公网文件可耗尽出口带宽，并饥饿共享连接池
    # （AI 生成请求同池排队）。限流与生成配额解耦，不影响正常只读回看。
    # 终审修复：显式传独立上限 max_download_rpm（默认 30，可后台配置）——
    # 原实现不传 max_rpm 回退到生成配额 6 次/分钟，一次生成 4 张图逐张下载
    # 即占 4/6，再回看/播放 2 个视频即触发 429，只读回看被误拦。
    _max_dl_rpm = await asyncio.to_thread(_get_rate_config, "max_download_rpm", 30)
    await _check_rate_limit(database, s["id"], max_rpm=_max_dl_rpm, kind="download")
    # P2-12：信号量获取含 DB 配置读取（to_thread 内部化）
    _dl_sem = await _get_upstream_sem()
    await _dl_sem.acquire()
    try:
        if not url:
            raise HTTPException(400, "缺少 url 参数")
        # 终审十八批（P2）：删除首行预校验——_validate_public_http_url 是
        # _validate_and_pin 的兼容包装（含 DNS），循环首跳已做完整校验+固定，
        # 原写法同一 URL 解析两次；且校验含阻塞 DNS，统一经 to_thread 下沉
        current_url = url
        try:
            client = _get_shared_client(60.0)
            resp = None
            for _ in range(5):
                # V4.4.6：DNS rebinding 修复——校验并返回固定 IP，以 IP 直连
                # （保留原 Host 头与 TLS SNI），连接阶段不再解析域名
                current_url, pin_ip = await asyncio.to_thread(
                    _validate_and_pin_public_http_url, current_url)
                _u = httpx.URL(current_url)
                _pinned_url = str(_u.copy_with(host=pin_ip))
                _pin_headers = {"Host": _u.host} if _u.host else None
                _pin_ext = {"sni_hostname": _u.host} if _u.scheme == "https" else None
                req = client.build_request("GET", _pinned_url, headers=_pin_headers, extensions=_pin_ext)
                resp = await client.send(req, stream=True, follow_redirects=False)
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    await resp.aclose()
                    if not location:
                        raise HTTPException(502, "上游重定向缺少 Location")
                    current_url = urljoin(current_url, location)
                    continue
                break
            else:
                raise HTTPException(502, "重定向次数过多")
        except HTTPException:
            raise
        except httpx.HTTPError as e:
            logger.warning("代理下载httpx异常: %s", e)
            raise HTTPException(502, "下载失败，请稍后重试")
        except Exception:
            logger.exception("代理下载异常: url=%s", url[:200])
            raise HTTPException(502, "下载失败，请稍后重试")
        if resp is None:
            raise HTTPException(502, "下载失败")
        if resp.status_code >= 400:
            await resp.aclose()
            raise HTTPException(502, f"上游返回 {resp.status_code}")
        content_length = resp.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_PROXY_DOWNLOAD_BYTES:
                    await resp.aclose()
                    raise HTTPException(413, "文件过大，无法代理下载")
            except ValueError:
                pass
        content_type = resp.headers.get("content-type", "application/octet-stream")
        async def _stream():
            total = 0
            try:
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_PROXY_DOWNLOAD_BYTES:
                        # 修复：生成器内抛 HTTPException 无法转为标准响应（客户端只会
                        # 看到截断流）→ 记录日志后截断结束
                        logger.warning("代理下载超过 %dMB 上限已截断: %s",
                                       MAX_PROXY_DOWNLOAD_BYTES // (1024 * 1024), url[:120])
                        break
                    yield chunk
            finally:
                await resp.aclose()
                _dl_sem.release()  # 流结束（含客户端断开）后归还并发信号量
        return StreamingResponse(
            _stream(),
            media_type=content_type,
            headers={"Content-Disposition": 'attachment; filename="download"'},
        )
    except HTTPException:
        # 请求阶段失败：归还信号量（下载未预占生成配额，无需回滚）
        _dl_sem.release()
        raise
    except Exception:
        # 未预期异常：归还信号量后交由全局异常处理器
        _dl_sem.release()
        raise