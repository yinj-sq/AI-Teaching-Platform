"""媒体生成协议适配（V5.1）：主流生图 / 视频模型的请求与结果归一化。

前端只发统一参数（prompt / size / n / negative_prompt / image / aspect_ratio /
resolution / duration），本模块按模型的 api_format 翻译为各家协议，并把结果
归一化为：
  图片：{"created": ts, "data": [{"url": ...} | {"b64_json": ...}]}（OpenAI 同构，
        后续代理下载与网盘持久化逻辑不变）
  视频任务创建：{"task_id": ..., "status": "queued"}
  视频轮询：{"status": "processing|completed|failed", "progress": 0-100,
            "video_url": ..., "error": ...}

图片 api_format：
  openai        OpenAI Images（DALL·E / gpt-image-1 / 各聚合平台 /v1/images/generations）
                gpt-image 系列自动去掉 response_format 并映射尺寸
  agnes_image   Agnes Image（response_format 放 extra_body，原有逻辑）
  seedream      火山方舟 Seedream（/api/v3/images/generations，关闭水印）
  qwen_image    阿里百炼 通义万相 / Qwen-Image（DashScope 异步任务，服务端轮询）
  gemini_image  Google Gemini 原生（Nano Banana：generateContent 返回 inlineData）
  chat_image    经 /chat/completions 出图（OpenRouter / 聚合平台的 Nano Banana 等）
  grok_image    xAI Grok 图像（OpenAI Images 兼容：仅 url 格式、无 size、n≤10）
视频 api_format：
  agnes_video   Agnes Video（原有逻辑，/v1/videos + /agnesapi 轮询）
  agnes_video_25 Agnes Video 2.5 / 2.5 Flash（/v1/videos → /agnesapi?video_id=…
                &model_name=… 轮询，seconds 4–12、size 720P/1080P/1K/2K）
  openai_video  OpenAI Sora 2（/v1/videos，成品经 /v1/videos/{id}/content 鉴权下载）
  kling         可灵（/v1/videos/text2video|image2video）
  seedance      火山方舟 Seedance（/api/v3/contents/generations/tasks）
  wan_video     阿里百炼 通义万相 Wan（DashScope video-synthesis 异步任务）
  minimax_video MiniMax 海螺 Hailuo（/v1/video_generation → 查询 → 文件下载地址）
  minimax_video_v2 MiniMax H3 视频 V2（/v2/video_generation，多模态 content[]，
                768P/2K、4–15s；查询 /v2/query/video_generation/{task_id}）
  veo           Google Veo（predictLongRunning 长任务，成品经鉴权下载）
"""
import asyncio
import base64
import json
import re
import time
from urllib.parse import quote, urlparse

import httpx
from fastapi import HTTPException

# V5.3：语音识别/合成格式并入统一白名单（现由 audio_adapters 持有定义）
from services.audio_adapters import AUDIO_FORMATS

IMAGE_FORMATS = ("openai", "agnes_image", "seedream", "qwen_image", "gemini_image",
                 "chat_image", "grok_image")
VIDEO_FORMATS = ("agnes_video", "agnes_video_25", "openai_video", "kling", "seedance",
                 "wan_video", "minimax_video", "minimax_video_v2", "veo")
SUPPORTED_API_FORMATS = tuple(dict.fromkeys(
    ("openai", "anthropic", "openai_responses", "minimax_music")
    + IMAGE_FORMATS + VIDEO_FORMATS + AUDIO_FORMATS))
# 旧视频流程（agnes 协议）：未声明新格式的视频模型保持原行为
LEGACY_VIDEO_FORMATS = ("openai", "agnes_video", "")

_MAX_JSON = 20 * 1024 * 1024
_ASPECTS = {"1:1": 1.0, "16:9": 16 / 9, "9:16": 9 / 16, "4:3": 4 / 3, "3:4": 3 / 4, "3:2": 1.5, "2:3": 2 / 3, "5:4": 1.25, "4:5": 0.8, "21:9": 21 / 9}


def infer_media_format(model_id: str, model_type: str) -> str | None:
    """按模型 ID 推断媒体协议（模型同步时用；None=保持默认 openai）。"""
    mid = (model_id or "").lower()
    if model_type == "video":
        if "agnes-video-2.5" in mid or "agnes-video-25" in mid:
            return "agnes_video_25"
        if "sora" in mid:
            return "openai_video"
        if "kling" in mid:
            return "kling"
        if "seedance" in mid:
            return "seedance"
        if mid.startswith("wan") or "wanx" in mid:
            return "wan_video"
        if "minimax-h3" in mid and "image" not in mid:
            return "minimax_video_v2"
        if "hailuo" in mid or ("minimax" in mid and "video" in mid):
            return "minimax_video"
        if "veo" in mid:
            return "veo"
        if "agnes" in mid:
            return "agnes_video"
    if model_type == "image":
        if "seedream" in mid:
            return "seedream"
        # V5.3 迭代：Image-Edit（图生图编辑）模型在聚合器上走 OpenAI Images
        # 协议（image_url 参数），此前被 "qwen-image" 关键字误判为 DashScope 原生
        # 协议，请求发到聚合器不存在的路径。编辑类模型一律回退 openai。
        if "image-edit" in mid or "-edit" in mid:
            return None
        if "qwen-image" in mid or "wanx" in mid or re.match(r"wan2\.\d.*t2i", mid):
            return "qwen_image"
        if "grok" in mid and ("image" in mid or "imagine" in mid):
            return "grok_image"
        # V5.3：Gemini 图像模型（含 Nano Banana）经聚合站几乎只支持经
        # /chat/completions 出图，同步默认推断 chat_image 最安全；
        # gemini_image（Google 官方 generateContent 直连）保留为管理员手动选择。
        if (("gemini" in mid and "image" in mid) or "banana" in mid
                or mid.startswith("nano-banana")):
            return "chat_image"
        if "agnes" in mid:
            return "agnes_image"
    return None


# ── 通用工具 ──────────────────────────────────────────────────────────────

def _root(base: str, suffixes: tuple[str, ...]) -> str:
    """剥离已知后缀返回根地址。

    V5.3 审查修复（P2）：按 urlparse().path 判定并重组——原 str.endswith 遇到
    带查询串的完整 URL（Azure 风格 ?api-version=...）不会剥离，派生出的轮询
    地址非法（...?api-version=2024/api/v1/tasks/...）。未匹配时原样保留查询串。
    """
    from urllib.parse import urlunparse
    b = (base or "").rstrip("/")
    changed = True
    while changed:
        changed = False
        parsed = urlparse(b)
        path = (parsed.path or "").rstrip("/")
        for s in suffixes:
            if path.endswith(s):
                path = path[: -len(s)].rstrip("/")
                b = urlunparse(parsed._replace(path=path, query="", fragment="")).rstrip("/")
                changed = True
                break
    return b


def _parse_data_url(u: str) -> tuple[bytes, str] | None:
    """解析 data URL → (bytes, mime)。非 data URL 返回 None。"""
    if not u.startswith("data:"):
        return None
    try:
        meta, b64 = u.split(",", 1)
        mime = meta[5:].split(";")[0] or "image/png"
        return base64.b64decode(b64), mime
    except (ValueError, TypeError):
        return None


async def _fetch_reference_bytes(client, u: str) -> tuple[bytes, str]:
    """参考图 → (bytes, mime)：data URL 直接解码；http(s) 服务端下载
    （公网校验 + 固定 IP + 10MB 上限，与代理下载同口径）。"""
    _parsed = _parse_data_url(u)
    if _parsed:
        return _parsed
    if not u.startswith(("http://", "https://")):
        raise HTTPException(400, "参考图片仅支持 http(s) URL 或 data URL")
    from routers.proxy_common import _validate_and_pin_public_http_url, _read_response_limited
    try:
        pinned, ip = _validate_and_pin_public_http_url(u)
    except HTTPException:
        raise HTTPException(400, "参考图片地址不可用")
    _pu = httpx.URL(pinned)
    req = client.build_request(
        "GET", str(_pu.copy_with(host=ip)),
        headers={"Host": _pu.host} if _pu.host else None,
        extensions={"sni_hostname": _pu.host} if _pu.scheme == "https" else None)
    resp = await client.send(req, stream=True)
    try:
        raw = await _read_response_limited(resp, 10 * 1024 * 1024)
    finally:
        await resp.aclose()
    if resp.status_code >= 400 or not raw:
        raise HTTPException(400, "参考图片下载失败")
    mime = (resp.headers.get("content-type") or "image/png").split(";")[0]
    return raw, mime


def _parse_size(size) -> tuple[int, int]:
    try:
        w, h = str(size or "1024x1024").lower().replace("*", "x").split("x", 1)
        return max(64, int(w)), max(64, int(h))
    except (ValueError, TypeError):
        return 1024, 1024


def aspect_of(size=None, aspect=None) -> str:
    if aspect in _ASPECTS:
        return aspect
    w, h = _parse_size(size)
    r = w / h
    return min(_ASPECTS, key=lambda k: abs(_ASPECTS[k] - r))


def _nearest_aspect(aspect: str, supported: tuple[str, ...]) -> str:
    """把请求比例归一到协议支持的集合（如 3:2 → 4:3）。"""
    if aspect in supported:
        return aspect
    r = _ASPECTS.get(aspect, 16 / 9)
    return min(supported, key=lambda k: abs(_ASPECTS[k] - r))


def _is_host(url: str, suffix: str) -> bool:
    return (urlparse(url).hostname or "").lower().endswith(suffix)


def _bearer_key(headers: dict) -> str:
    a = headers.get("Authorization", "")
    return a[7:] if a.lower().startswith("bearer ") else headers.get("x-api-key", "")


def _gemini_headers(url: str, headers: dict) -> dict:
    """Gemini 官方只认 x-goog-api-key（带 Bearer 会被当 OAuth 校验失败）；中转站多认 Bearer。"""
    h = {k: v for k, v in headers.items() if k.lower() not in ("x-api-key", "anthropic-version")}
    h["x-goog-api-key"] = _bearer_key(headers)
    if _is_host(url, "googleapis.com"):
        h.pop("Authorization", None)
    return h


def _err_text(data, fallback: str) -> str:
    """提取上游错误文案（出口统一脱敏，V5.1.1：该文案会回传学生端）。"""
    if isinstance(data, dict):
        for path in (("error", "message"), ("message",), ("msg",), ("base_resp", "status_msg"),
                     ("output", "message"), ("error",), ("detail",)):
            cur = data
            for p in path:
                cur = cur.get(p) if isinstance(cur, dict) else None
            if isinstance(cur, str) and cur:
                return _redact(cur[:300])
    return _redact(fallback)


async def request_json(client: httpx.AsyncClient, method: str, url: str, headers: dict,
                       json_body=None, max_bytes: int = _MAX_JSON):
    """流式请求 + 响应体上限，返回 (status_code, data|None, text)。"""
    req = client.build_request(method, url, json=json_body, headers=headers)
    resp = await client.send(req, stream=True)
    try:
        chunks, total = [], 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, "上游响应过大，已拒绝")
            chunks.append(chunk)
    finally:
        await resp.aclose()
    raw = b"".join(chunks)
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if raw else None
    except json.JSONDecodeError:
        data = None
    return resp.status_code, data, text


async def poll_modelscope_image_task(client, images_url: str, headers: dict, task_id: str) -> dict:
    """轮询 ModelScope 异步图像任务（V5.3 迭代，适配器与平台直通分支共用）。

    协议：GET /v1/tasks/{task_id}（X-ModelScope-Task-Type: image_generation 头），
    SUCCEED 时结果在 output_images[]（URL 字符串数组）；150 秒超时。
    """
    deadline = time.monotonic() + 150
    _p = urlparse(images_url)
    while time.monotonic() < deadline:
        await asyncio.sleep(3)
        _st, _d, _t = await request_json(
            client, "GET", f"{_p.scheme}://{_p.netloc}/v1/tasks/{quote(task_id)}",
            dict(headers, **{"X-ModelScope-Task-Type": "image_generation"}), None)
        _status = str((_d or {}).get("task_status", "")).upper()
        if _status == "SUCCEED":
            _imgs = (_d or {}).get("output_images") or []
            return {"created": int(time.time()), "data": [
                {"url": u} for u in _imgs if isinstance(u, str) and u.startswith(("http://", "https://"))]}
        if _status in ("FAILED", "CANCELED"):
            _msg = ((_d or {}).get("errors") or {}).get("message") if isinstance((_d or {}).get("errors"), dict) else ""
            raise HTTPException(502, _redact(str(_msg or "ModelScope 图像任务失败")))
    raise HTTPException(504, "图像生成超时，请稍后重试")


async def _read_response_limited_local(resp, max_bytes: int) -> bytes:
    """流式读取响应并限长（本模块内使用，避免与 routers 层的循环导入）。"""
    chunks, total = [], 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, "上游响应过大，已拒绝")
        chunks.append(chunk)
    return b"".join(chunks)


def _redact(text: str) -> str:
    """上游错误文案脱敏（与 proxy_chat._redact_upstream_msg 同口径；延迟导入避免循环依赖）。"""
    from routers.proxy_chat import _redact_upstream_msg
    return _redact_upstream_msg(text)


def _upstream_fail(status: int, data, text: str) -> HTTPException:
    # V5.1.1 审查修复（P2）：上游错误原文（聚合平台常回显 Authorization/Key 片段，
    # 或是 HTML 网关页）经 _err_text 出口脱敏后再回传学生，与对话路径同口径
    return HTTPException(status if 400 <= status < 600 else 502,
                         _err_text(data, f"上游服务返回 HTTP {status}：{text[:150]}"))


# ── 图片 ──────────────────────────────────────────────────────────────────

def _gpt_image_size(size: str) -> str:
    w, h = _parse_size(size)
    if w == h:
        return "1024x1024"
    return "1536x1024" if w > h else "1024x1536"


def _dalle3_size(size: str) -> str:
    w, h = _parse_size(size)
    if w == h:
        return "1024x1024"
    return "1792x1024" if w > h else "1024x1792"


def _seedream_size(size: str) -> str:
    """Seedream 4.x 按档位出图（1K/2K/4K），显式尺寸按最大边归档。"""
    w, h = _parse_size(size)
    m = max(w, h)
    if m >= 2560:
        return "4K"
    if m >= 1536:
        return "2K"
    return "1K"


# 通义万相 / Qwen-Image 官方仅支持以下固定像素（* 分隔），其余比例归一到最近档
_QWEN_SIZES = {"1:1": "1328*1328", "16:9": "1664*928", "9:16": "928*1664",
               "4:3": "1472*1140", "3:4": "1140*1472"}


def _dashscope_size(model: str, size: str) -> str:
    a = aspect_of(size)
    if "qwen-image" in model.lower():
        return _QWEN_SIZES[_nearest_aspect(a, tuple(_QWEN_SIZES))]
    w, h = _parse_size(size)
    w, h = min(max(w, 512), 1440), min(max(h, 512), 1440)
    return f"{w}*{h}"


def _extract_images_from_chat(data: dict) -> list[dict]:
    out = []
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return out
    for img in msg.get("images") or []:
        u = (img.get("image_url") or {}).get("url") if isinstance(img, dict) else None
        if u:
            out.append(u)
    content = msg.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                u = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) \
                    else part.get("image_url")
                if u:
                    out.append(u)
                if part.get("type") == "text":
                    content_text = part.get("text", "")
                    out += re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", content_text)
    elif isinstance(content, str):
        out += re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", content)
        out += re.findall(r"(data:image/[a-zA-Z]+;base64,[A-Za-z0-9+/=]+)", content)
    result, seen = [], set()
    for u in out:
        if u in seen:
            continue
        seen.add(u)
        m = re.match(r"data:image/[a-zA-Z]+;base64,(.+)$", u, re.S)
        if m:
            result.append({"b64_json": m.group(1)})
        elif u.startswith(("http://", "https://")):
            result.append({"url": u})
    return result


def _gemini_image_size(model: str, size: str) -> str | None:
    """Gemini 3 图像模型（Nano Banana 2 / Pro）的 imageSize 档位。

    官方 imageConfig.imageSize 取值 512 / 1K / 2K / 4K（大写 K）；
    gemini-3-pro-image 不支持 512。旧版 gemini-2.5-flash-image 不传该字段。
    """
    mid = (model or "").lower()
    if not (mid.startswith("gemini-3") or "nano-banana" in mid):
        return None
    w, h = _parse_size(size)
    m = max(w, h)
    if m <= 768:
        tier = "512"
    elif m <= 1536:
        tier = "1K"
    elif m <= 2560:
        tier = "2K"
    else:
        tier = "4K"
    if "pro-image" in mid and tier == "512":
        tier = "1K"
    return tier


async def _fetch_gemini_ref_inline(client, url: str) -> dict:
    """下载公网参考图并以 inline_data 传给 Gemini（file_data 只接受 Google File URI）。"""
    from routers.proxy_common import _validate_and_pin_public_http_url
    try:
        pinned, pin_ip = await asyncio.to_thread(_validate_and_pin_public_http_url, url)
        u = httpx.URL(pinned)
        req = client.build_request(
            "GET", str(u.copy_with(host=pin_ip)),
            headers={"Host": u.host or ""},
            extensions={"sni_hostname": u.host} if u.scheme == "https" else None,
        )
        resp = await client.send(req, stream=True)
        try:
            if resp.status_code >= 400:
                raise HTTPException(400, "参考图片下载失败，请改用上传/网盘图片")
            cl = resp.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > 10 * 1024 * 1024:
                raise HTTPException(400, "参考图片超过 10MB 上限")
            ct = (resp.headers.get("content-type") or "image/png").split(";")[0].strip().lower()
            if not ct.startswith("image/"):
                raise HTTPException(400, "参考图片 URL 返回的不是图片")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > 10 * 1024 * 1024:
                    raise HTTPException(400, "参考图片超过 10MB 上限")
                chunks.append(chunk)
            if not chunks:
                raise HTTPException(400, "参考图片内容为空")
            return {"mime_type": ct, "data": base64.b64encode(b"".join(chunks)).decode()}
        finally:
            await resp.aclose()
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "参考图片下载失败，请改用上传/网盘图片")


async def generate_image(fmt: str, client, base: str, images_url: str, headers: dict,
                         body: dict, chat_url: str, create_url: str | None = None) -> dict:
    """按协议生成图片并返回 OpenAI 同构结果（data[].url | data[].b64_json）。

    create_url（V5.3 完整 URL 模式）：非 None 时创建请求直用它，跳过内部拼接；
    依赖任务查询的协议（qwen_image）从 create_url 反推查询根（经扩展的 _root 剥离表）。
    """
    model = str(body.get("model", ""))
    prompt = str(body.get("prompt", ""))
    size = str(body.get("size") or "1024x1024")
    try:
        n = max(1, min(int(body.get("n") or 1), 4))
    except (TypeError, ValueError):
        n = 1
    neg = str(body.get("negative_prompt") or "")
    # V5.3 迭代：统一参考图入口（前端传 image_url；image 键向后兼容）
    ref_image = ""
    for _rk in ("image_url", "image"):
        _rv = body.get(_rk)
        if isinstance(_rv, str) and _rv:
            ref_image = _rv
            break

    if fmt == "seedream":
        url = create_url or (_root(base, ("/images/generations", "/api/v3", "/v1")) + "/api/v3/images/generations")
        payload = {"model": model, "prompt": prompt, "size": _seedream_size(size),
                   "response_format": "url", "watermark": False}
        if ref_image:
            if ref_image.startswith("data:"):
                raise HTTPException(400, "豆包 Seedream 图生图需要公网可访问的图片 URL——"
                                         "请将图片上传到外部图床后粘贴链接（本地上传仅支持"
                                         "OpenAI 兼容/聚合器/MiniMax 等协议）")
            payload["image"] = ref_image
        if n > 1:
            payload["sequential_image_generation"] = "auto"
            payload["sequential_image_generation_options"] = {"max_images": n}
        st, data, text = await request_json(client, "POST", url, headers, payload)
        if st >= 400 or not isinstance(data, dict):
            raise _upstream_fail(st if st >= 400 else 502, data, text)
        return {"created": int(time.time()), "data": [
            {"url": d["url"]} if d.get("url") else {"b64_json": d.get("b64_json", "")}
            for d in data.get("data") or [] if isinstance(d, dict) and (d.get("url") or d.get("b64_json"))]}

    if fmt == "qwen_image":
        # V5.3：剥离表含创建端点后缀——完整 URL 模式下轮询根自动反推
        root = _root(base, ("/services/aigc/text2image/image-synthesis",
                            "/services/aigc/image2image/image-synthesis",
                            "/compatible-mode/v1", "/api/v1", "/v1"))
        h = {**headers, "X-DashScope-Async": "enable"}
        params = {"size": _dashscope_size(model, size), "n": n, "watermark": False}
        if ref_image:
            # V5.3 迭代：图生图（通义万相 image2image 协议）——function 默认
            # description_edit（按描述编辑），base_image_url 为参考图。
            # DashScope 仅接受公网可访问的图片 URL（不接受 data URL）
            if ref_image.startswith("data:"):
                raise HTTPException(400, "通义万相图生图需要公网可访问的图片 URL——"
                                         "请将图片上传到外部图床后粘贴链接（本地上传仅支持"
                                         "OpenAI 兼容/聚合器/MiniMax 等协议）")
            url = create_url or (root + "/api/v1/services/aigc/image2image/image-synthesis")
            inp = {"function": "description_edit", "prompt": prompt,
                   "base_image_url": ref_image}
        else:
            url = create_url or (root + "/api/v1/services/aigc/text2image/image-synthesis")
            inp = {"prompt": prompt}
        if neg:
            inp["negative_prompt"] = neg
        st, data, text = await request_json(client, "POST", url, h,
                                            {"model": model, "input": inp, "parameters": params})
        if st >= 400 or not isinstance(data, dict):
            raise _upstream_fail(st if st >= 400 else 502, data, text)
        task_id = (data.get("output") or {}).get("task_id")
        if not task_id:
            raise HTTPException(502, _err_text(data, "通义万相未返回任务 ID"))
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            await asyncio.sleep(3)
            st, data, text = await request_json(client, "GET", f"{root}/api/v1/tasks/{quote(task_id)}", headers)
            out = (data or {}).get("output") or {}
            status = str(out.get("task_status", "")).upper()
            if status == "SUCCEEDED":
                return {"created": int(time.time()), "data": [
                    {"url": r["url"]} for r in out.get("results") or [] if isinstance(r, dict) and r.get("url")]}
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                raise HTTPException(502, _redact(str(out.get("message") or "")) or _err_text(data, "图片生成失败"))
        raise HTTPException(504, "图片生成超时，请稍后重试")

    if fmt == "gemini_image":
        root = _root(base, ("/v1beta", "/v1"))
        url = create_url or f"{root}/v1beta/models/{quote(model, safe='')}:generateContent"
        parts: list = []
        if ref_image:
            # 图生图：data URL → inline_data；Google File API/GCS URI → file_data；
            # 其他公网 http(s) 参考图由服务端安全下载后转 inline_data（file_data
            # 的 fileUri 只接受 Google File API / GCS，不支持任意公网 URL）。
            _du = _parse_data_url(ref_image)
            if _du:
                parts.append({"inline_data": {"mime_type": _du[1], "data": base64.b64encode(_du[0]).decode()}})
            elif ref_image.startswith("gs://") or (
                    _is_host(ref_image, "googleapis.com") and "/files/" in (urlparse(ref_image).path or "")):
                parts.append({"file_data": {"mime_type": "image/png", "file_uri": ref_image}})
            elif ref_image.startswith(("http://", "https://")):
                _inline = await _fetch_gemini_ref_inline(client, ref_image)
                parts.append({"inline_data": _inline})
            else:
                raise HTTPException(400, "参考图片仅支持 http(s) URL、Google File URI 或 data URL")
        parts.append({"text": prompt})
        _img_cfg: dict = {"aspectRatio": aspect_of(size)}
        _img_size = _gemini_image_size(model, size)
        if _img_size:
            _img_cfg["imageSize"] = _img_size
        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"],
                                 "imageConfig": _img_cfg},
        }
        results = []
        for _ in range(n):
            st, data, text = await request_json(client, "POST", url, _gemini_headers(url, headers), payload)
            if st >= 400 or not isinstance(data, dict):
                raise _upstream_fail(st if st >= 400 else 502, data, text)
            for cand in data.get("candidates") or []:
                for part in ((cand or {}).get("content") or {}).get("parts") or []:
                    inline = part.get("inlineData") or part.get("inline_data") if isinstance(part, dict) else None
                    if isinstance(inline, dict) and inline.get("data"):
                        results.append({"b64_json": inline["data"]})
        if not results:
            raise HTTPException(502, "模型未返回图片（可能被安全策略拦截，请修改描述后重试）")
        return {"created": int(time.time()), "data": results}

    if fmt == "chat_image":
        _content = prompt
        if ref_image:
            # V5.3 迭代：图生图——OpenAI 多模态 content 数组
            _content = [{"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": ref_image}}]
        payload = {"model": model, "messages": [{"role": "user", "content": _content}],
                   "modalities": ["image", "text"], "stream": False}
        results = []
        for _ in range(n):
            st, data, text = await request_json(client, "POST", create_url or chat_url, headers, payload)
            if st >= 400 or not isinstance(data, dict):
                raise _upstream_fail(st if st >= 400 else 502, data, text)
            results += _extract_images_from_chat(data)
        if not results:
            raise HTTPException(502, "模型未返回图片（请确认该模型支持图片输出）")
        return {"created": int(time.time()), "data": results}

    if fmt == "grok_image":
        # V5.3：xAI Grok 图像（OpenAI Images 兼容）——仅 url 输出格式、
        # 不支持 size 参数（尺寸由模型决定）、n 上限 10
        url = create_url or (_root(base, ("/images/generations", "/v1")) + "/v1/images/generations")
        payload = {"model": model, "prompt": prompt, "n": min(n, 10), "response_format": "url"}
        if ref_image:
            # V5.3 迭代：图生图——聚合器兼容语义透传 image_url
            # （xAI 官方 Imagine 支持参考图时同样生效）
            payload["image_url"] = ref_image
        st, data, text = await request_json(client, "POST", url, headers, payload)
        if st >= 400 or not isinstance(data, dict):
            raise _upstream_fail(st if st >= 400 else 502, data, text)
        return {"created": int(time.time()), "data": [
            {"url": d["url"]} if d.get("url") else {"b64_json": d.get("b64_json", "")}
            for d in data.get("data") or [] if isinstance(d, dict) and (d.get("url") or d.get("b64_json"))]}

    # openai / agnes_image：OpenAI Images 协议
    # V5.3 迭代：OpenAI 官方 gpt-image 图生图走 /v1/images/edits（multipart），
    # 仅在官方域名且带参考图时启用；聚合器仍走 generations + image_url 透传
    if (fmt == "openai" and ref_image and "gpt-image" in model.lower()
            and _is_host(images_url, "openai.com")):
        _img_bytes, _img_mime = await _fetch_reference_bytes(client, ref_image)
        _edit_url = images_url.replace("/images/generations", "/images/edits")
        _fh = {k: v for k, v in headers.items() if k.lower() != "content-type"}
        req = client.build_request(
            "POST", _edit_url, headers=_fh,
            files={"image": ("reference.png", _img_bytes, _img_mime)},
            data={"model": model, "prompt": prompt, "size": size,
                  "n": str(max(1, min(int(n), 4)))},
        )
        resp = await client.send(req, stream=True)
        try:
            raw = await _read_response_limited_local(resp, 20 * 1024 * 1024)
        finally:
            await resp.aclose()
        if resp.status_code >= 400:
            raise _upstream_fail(resp.status_code, None, raw.decode("utf-8", "replace")[:300])
        try:
            data = json.loads(raw)
        except ValueError:
            raise HTTPException(502, "上游返回的数据格式异常")
        if not isinstance(data, dict):
            raise HTTPException(502, "上游返回的数据格式异常")
        return data
    payload = {k: v for k, v in body.items() if k not in ("negative_prompt",)}
    payload["prompt"] = prompt
    low = model.lower()
    if fmt == "agnes_image" or "agnes" in low:
        _extra = payload.get("extra_body") if isinstance(payload.get("extra_body"), dict) else {}
        resp_fmt = payload.pop("response_format", None)
        if resp_fmt:
            _extra["response_format"] = resp_fmt
        if ref_image:
            _imgs = _extra.get("image") if isinstance(_extra.get("image"), list) else []
            if ref_image not in _imgs:
                _imgs.append(ref_image)
            _extra["image"] = _imgs
            payload.pop("image_url", None)
            payload.pop("image", None)
        _size = str(payload.get("size") or "1024x1024")
        if "x" in _size.lower():
            _w, _h = _parse_size(_size)
            _max_edge = max(_w, _h)
            payload["size"] = "4K" if _max_edge >= 3000 else "3K" if _max_edge >= 2000 \
                else "2K" if _max_edge >= 1400 else "1K"
            _extra.setdefault("ratio", aspect_of(_size))
        else:
            payload.setdefault("size", "1K")
            if payload.get("aspect_ratio"):
                _extra.setdefault("ratio", str(payload.pop("aspect_ratio")))
        if _extra:
            payload["extra_body"] = _extra
    elif "gpt-image" in low:
        payload.pop("response_format", None)  # gpt-image 始终返回 b64_json，传该参数报错
        payload["size"] = _gpt_image_size(size)
    elif "dall-e-3" in low:
        payload["n"] = 1
    _ms_headers = dict(headers)
    if _is_host(images_url, "modelscope.cn"):
        # V5.3 迭代：ModelScope 推理 API 为异步任务协议——提交须带该头，
        # 且不接受 OpenAI 的 n/response_format 参数
        _ms_headers["X-ModelScope-Async-Mode"] = "true"
        payload.pop("n", None)
        payload.pop("response_format", None)
    st, data, text = await request_json(client, "POST", images_url, _ms_headers, payload)
    if st >= 400:
        raise _upstream_fail(st, data, text)
    if not isinstance(data, dict):
        raise HTTPException(502, "上游返回的数据格式异常")
    # V5.3 迭代：ModelScope 异步自适应（响应为 {task_id} 无 data）——轮询逻辑
    # 抽为共享函数，平台 openai 直通分支与适配器共用（避免两条路径行为漂移）
    if _is_host(images_url, "modelscope.cn") and data.get("task_id") and not data.get("data"):
        return await poll_modelscope_image_task(client, images_url, headers, str(data["task_id"]))
    return data


# ── 视频 ──────────────────────────────────────────────────────────────────

def _duration(body: dict, default: int = 5) -> int:
    try:
        return max(1, min(int(body.get("duration") or default), 30))
    except (TypeError, ValueError):
        return default


def _resolution(body: dict) -> str:
    r = str(body.get("resolution") or "720p").lower()
    return r if r in ("480p", "720p", "768p", "1080p", "1k", "2k") else "720p"


def encode_task(kind: str, raw: str) -> str:
    """把上游任务标识编码为 URL 安全的平台 task_id（Veo 的 operations/... 含斜杠）。"""
    if re.fullmatch(r"[A-Za-z0-9_\-.:]{1,200}", raw or ""):
        return raw
    return "b64_" + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_task(task_id: str) -> str:
    if task_id.startswith("b64_"):
        s = task_id[4:]
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()
    return task_id


async def create_video(fmt: str, client, base: str, headers: dict, body: dict,
                       create_url: str | None = None) -> dict:
    """创建视频任务，返回 {"task_id", "status"}（task_id 为平台可轮询标识）。

    create_url（V5.3 完整 URL 模式）：非 None 时创建请求直用它，跳过内部拼接；
    各协议的轮询/查询地址从 base（即完整 URL）经扩展剥离表自动反推。
    """
    model = str(body.get("model", ""))
    prompt = str(body.get("prompt", ""))
    neg = str(body.get("negative_prompt") or "")
    image = body.get("image") if isinstance(body.get("image"), str) else ""
    aspect = aspect_of(aspect=body.get("aspect_ratio")) if body.get("aspect_ratio") else "16:9"
    dur = _duration(body)
    res = _resolution(body)

    if fmt == "openai_video":
        url = create_url or (_root(base, ("/videos", "/v1")) + "/v1/videos")
        size = {"16:9": "1280x720", "9:16": "720x1280"}.get(aspect, "1280x720")
        if res == "1080p":
            size = {"16:9": "1792x1024", "9:16": "1024x1792"}.get(aspect, "1792x1024")
        sec = "4" if dur <= 5 else ("8" if dur <= 9 else "12")
        st, data, text = await request_json(client, "POST", url, headers,
                                            {"model": model, "prompt": prompt, "seconds": sec, "size": size})
        task = (data or {}).get("id") if isinstance(data, dict) else None
    elif fmt == "kling":
        root = _root(base, ("/v1",))
        path = "/v1/videos/image2video" if image else "/v1/videos/text2video"
        payload = {"model_name": model, "prompt": prompt, "duration": "10" if dur > 5 else "5",
                   "aspect_ratio": aspect if aspect in ("16:9", "9:16", "1:1") else "16:9",
                   "mode": "pro" if res == "1080p" else "std"}
        if neg:
            payload["negative_prompt"] = neg
        if image:
            payload["image"] = image
        st, data, text = await request_json(client, "POST", create_url or (root + path), headers, payload)
        task = ((data or {}).get("data") or {}).get("task_id") if isinstance(data, dict) else None
        if task:
            task = ("i2v:" if image else "t2v:") + task
    elif fmt == "seedance":
        url = create_url or (_root(base, ("/api/v3", "/v1")) + "/api/v3/contents/generations/tasks")
        text_cmd = f"{prompt} --ratio {aspect} --duration {min(dur, 12)} --resolution {res} --watermark false"
        content = [{"type": "text", "text": text_cmd}]
        if image:
            content.append({"type": "image_url", "image_url": {"url": image}})
        st, data, text = await request_json(client, "POST", url, headers, {"model": model, "content": content})
        task = (data or {}).get("id") if isinstance(data, dict) else None
    elif fmt == "wan_video":
        root = _root(base, ("/services/aigc/video-generation/video-synthesis",
                            "/compatible-mode/v1", "/api/v1", "/v1"))
        url = create_url or (root + "/api/v1/services/aigc/video-generation/video-synthesis")
        inp = {"prompt": prompt}
        if neg:
            inp["negative_prompt"] = neg
        if image:
            inp["img_url"] = image
        w_h = {"16:9": "1280*720", "9:16": "720*1280", "1:1": "960*960", "4:3": "1088*832",
               "3:4": "832*1088"}.get(aspect, "1280*720")
        if res == "1080p":
            w_h = {"16:9": "1920*1080", "9:16": "1080*1920", "1:1": "1440*1440"}.get(aspect, "1920*1080")
        params = {"duration": 10 if dur > 5 else 5}
        if image:
            params["resolution"] = "1080P" if res == "1080p" else "720P"
        else:
            params["size"] = w_h
        st, data, text = await request_json(client, "POST", url, {**headers, "X-DashScope-Async": "enable"},
                                            {"model": model, "input": inp, "parameters": params})
        task = ((data or {}).get("output") or {}).get("task_id") if isinstance(data, dict) else None
    elif fmt == "minimax_video":
        url = create_url or (_root(base, ("/video_generation", "/v1")) + "/v1/video_generation")
        payload = {"model": model, "prompt": prompt, "duration": 10 if dur > 6 else 6,
                   "resolution": "1080P" if res == "1080p" else "768P"}
        if image:
            payload["first_frame_image"] = image
        st, data, text = await request_json(client, "POST", url, headers, payload)
        task = (data or {}).get("task_id") if isinstance(data, dict) else None
        br = (data or {}).get("base_resp") if isinstance(data, dict) else None
        if isinstance(br, dict) and br.get("status_code", 0) != 0:
            raise HTTPException(400, _redact(str(br.get("status_msg") or "")) or "视频任务创建失败")
    elif fmt == "minimax_video_v2":
        # MiniMax H3 视频 V2：/v2/video_generation（多模态 content[]，768P/2K，4–15s）
        url = create_url or (_root(base, ("/v2/video_generation", "/v2", "/v1")) + "/v2/video_generation")
        content: list[dict] = [{"type": "text", "text": prompt}]
        if image:
            content.append({"type": "image_url", "image_url": {"url": image}, "role": "first_frame"})
        v2_res = {"480p": "480P", "720p": "768P", "768p": "768P",
                  "1080p": "768P", "1k": "768P", "2k": "2K"}.get(res, "768P")
        payload = {"model": model, "content": content,
                   "resolution": v2_res, "duration": max(4, min(dur, 15)),
                   "ratio": aspect, "generate_audio": True}
        st, data, text = await request_json(client, "POST", url, headers, payload)
        task = ((data or {}).get("task_id") or (data or {}).get("id")) if isinstance(data, dict) else None
        br = (data or {}).get("base_resp") if isinstance(data, dict) else None
        if isinstance(br, dict) and br.get("status_code", 0) != 0:
            raise HTTPException(400, _redact(str(br.get("status_msg") or "")) or "视频任务创建失败")
    elif fmt == "agnes_video_25":
        # Agnes Video 2.5 / 2.5 Flash：/v1/videos，seconds "4"–"12"
        url = create_url or (_root(base, ("/videos", "/v1")) + "/v1/videos")
        a_res = {"480p": "720P", "720p": "720P", "768p": "720P",
                 "1080p": "1080P", "1k": "1K", "2k": "2K"}.get(res, "720P")
        payload = {"model": model, "prompt": prompt,
                   "seconds": str(max(4, min(dur, 12))),
                   "mode": "keyframe" if image else "text",
                   "size": a_res, "aspect_ratio": aspect}
        if image:
            payload["first_frame"] = image
        if neg:
            payload["prompt"] = f"{prompt}\n\n避免出现：{neg}"
        st, data, text = await request_json(client, "POST", url, headers, payload)
        task = ((data or {}).get("video_id") or (data or {}).get("task_id")
                or (data or {}).get("id")) if isinstance(data, dict) else None
    elif fmt == "veo":
        root = _root(base, ("/v1beta", "/v1"))
        url = create_url or f"{root}/v1beta/models/{quote(model, safe='')}:predictLongRunning"
        inst = {"prompt": prompt}
        if image:
            _img_du = _parse_data_url(image)
            if _img_du:
                # Veo 3.1 原生接口内联图片字段（bytesBase64Encoded + mimeType）
                inst["image"] = {"bytesBase64Encoded": base64.b64encode(_img_du[0]).decode(),
                                 "mimeType": _img_du[1]}
            else:
                inst["image"] = {"imageUri": image}
        _v_res = "1080p" if res == "1080p" else "720p"
        _v_dur = 8 if _v_res == "1080p" else min((4, 6, 8), key=lambda x: abs(x - dur))
        params = {
            "aspectRatio": aspect if aspect in ("16:9", "9:16") else "16:9",
            "resolution": _v_res,
            "durationSeconds": _v_dur,
        }
        if "veo-3" in model.lower():
            params["generateAudio"] = True
        if neg:
            params["negativePrompt"] = neg
        st, data, text = await request_json(client, "POST", url, _gemini_headers(url, headers),
                                            {"instances": [inst], "parameters": params})
        task = (data or {}).get("name") if isinstance(data, dict) else None
    else:
        raise HTTPException(400, f"不支持的视频协议：{fmt}")

    if st >= 400:
        raise _upstream_fail(st, data, text)
    if not task:
        raise HTTPException(502, _err_text(data, "上游未返回任务 ID"))
    return {"task_id": encode_task(fmt, str(task)), "status": "queued"}


async def poll_video(fmt: str, client, base: str, headers: dict, task_id: str, model: str) -> dict:
    """查询视频任务，返回归一化状态；需鉴权下载的成品返回 content_uri（由调用方代理）。"""
    raw = decode_task(task_id)
    # V5.3 审查修复（P2）：任务标识字符集校验（纵深防御）——拒绝路径穿越/注入
    # 字符，避免解码后的 raw 被拼进 URL 时访问上游任意路径
    if (not raw or len(raw) > 300 or ".." in raw
            or any(c in raw for c in "\r\n?# \t")):
        raise HTTPException(400, "非法的任务标识")
    out = {"status": "processing", "progress": 0, "video_url": "", "error": "", "content_uri": ""}

    if fmt == "openai_video":
        root = _root(base, ("/videos", "/v1"))
        st, data, text = await request_json(client, "GET", f"{root}/v1/videos/{quote(raw)}", headers)
        d = data or {}
        s = str(d.get("status", ""))
        out["progress"] = int(d.get("progress") or 0)
        if s == "completed":
            out["status"] = "completed"
            out["content_uri"] = f"{root}/v1/videos/{quote(raw)}/content"
        elif s == "failed":
            out.update(status="failed", error=_err_text(d, "视频生成失败"))
    elif fmt == "kling":
        # V5.3：剥离表含创建端点后缀——完整 URL 模式下轮询根自动反推
        root = _root(base, ("/videos/text2video", "/videos/image2video", "/v1"))
        kind, _, tid = raw.partition(":")
        path = "image2video" if kind == "i2v" else "text2video"
        st, data, text = await request_json(client, "GET", f"{root}/v1/videos/{path}/{quote(tid or raw)}", headers)
        d = (data or {}).get("data") or {}
        s = str(d.get("task_status", ""))
        if s == "succeed":
            vids = (d.get("task_result") or {}).get("videos") or []
            out.update(status="completed", progress=100, video_url=(vids[0] or {}).get("url", "") if vids else "")
        elif s == "failed":
            out.update(status="failed", error=_redact(str(d.get("task_status_msg") or "")) or "视频生成失败")
        else:
            out["progress"] = 50 if s == "processing" else 10
    elif fmt == "seedance":
        root = _root(base, ("/contents/generations/tasks", "/api/v3", "/v1"))
        st, data, text = await request_json(
            client, "GET", f"{root}/api/v3/contents/generations/tasks/{quote(raw)}", headers)
        d = data or {}
        s = str(d.get("status", ""))
        if s == "succeeded":
            out.update(status="completed", progress=100, video_url=(d.get("content") or {}).get("video_url", ""))
        elif s in ("failed", "cancelled", "expired"):
            out.update(status="failed", error=_err_text(d, "视频生成失败"))
        else:
            out["progress"] = 50 if s == "running" else 10
    elif fmt == "wan_video":
        root = _root(base, ("/services/aigc/video-generation/video-synthesis",
                            "/compatible-mode/v1", "/api/v1", "/v1"))
        st, data, text = await request_json(client, "GET", f"{root}/api/v1/tasks/{quote(raw)}", headers)
        o = (data or {}).get("output") or {}
        s = str(o.get("task_status", "")).upper()
        if s == "SUCCEEDED":
            out.update(status="completed", progress=100, video_url=o.get("video_url", ""))
        elif s in ("FAILED", "CANCELED", "UNKNOWN"):
            out.update(status="failed", error=_redact(str(o.get("message") or "")) or "视频生成失败")
        else:
            out["progress"] = 50 if s == "RUNNING" else 10
    elif fmt == "minimax_video":
        root = _root(base, ("/video_generation", "/v1"))
        st, data, text = await request_json(
            client, "GET", f"{root}/v1/query/video_generation?task_id={quote(raw)}", headers)
        d = data or {}
        s = str(d.get("status", ""))
        if s == "Success" and d.get("file_id"):
            st2, fdata, _ = await request_json(
                client, "GET", f"{root}/v1/files/retrieve?file_id={quote(str(d['file_id']))}", headers)
            out.update(status="completed", progress=100,
                       video_url=((fdata or {}).get("file") or {}).get("download_url", ""))
        elif s == "Fail":
            out.update(status="failed", error=_err_text(d, "视频生成失败"))
        else:
            out["progress"] = {"Queueing": 10, "Preparing": 20, "Processing": 60}.get(s, 30)
    elif fmt == "minimax_video_v2":
        # 响应形态取决于创建时的 response_format：task 包一层或平铺
        root = _root(base, ("/v2/video_generation", "/v2", "/v1"))
        st, data, text = await request_json(
            client, "GET", f"{root}/v2/query/video_generation/{quote(raw)}", headers)
        d = data or {}
        task = d.get("task") if isinstance(d.get("task"), dict) else d
        s = str(task.get("status", "")).lower()
        if s in ("succeeded", "success", "completed"):
            out.update(status="completed", progress=100,
                       video_url=((task.get("content") or {}).get("url") or ""))
        elif s in ("failed", "cancelled", "expired"):
            out.update(status="failed", error=_err_text(task, "视频生成失败"))
        else:
            out["progress"] = {"queued": 10, "processing": 60, "running": 60}.get(s, 30)
    elif fmt == "agnes_video_25":
        # Agnes Video 2.5：GET /agnesapi?video_id=…&model_name=…
        root = _root(base, ("/videos", "/v1"))
        st, data, text = await request_json(
            client, "GET",
            f"{root}/agnesapi?video_id={quote(raw, safe='')}&model_name={quote(model, safe='')}",
            headers)
        d = data or {}
        s = str(d.get("status", "")).lower()
        if s in ("completed", "succeeded", "success"):
            out.update(status="completed", progress=100, video_url=str(d.get("url") or ""))
        elif s in ("failed", "error", "cancelled"):
            out.update(status="failed", error=_err_text(d, "视频生成失败"))
        else:
            try:
                out["progress"] = int(d.get("progress") or 0)
            except (TypeError, ValueError):
                out["progress"] = 30
    elif fmt == "veo":
        # V5.3：完整 URL 模式下 base 为 .../v1beta/models/{model}:predictLongRunning，
        # 先剥模型路径再做版本前缀剥离
        _veo_base = (base or "").rstrip("/")
        _veo_m = re.search(r"/v1beta/models/[^/]+$", _veo_base)
        if _veo_m:
            _veo_base = _veo_base[: _veo_m.start()]
        root = _root(_veo_base, ("/v1beta", "/v1"))
        url = f"{root}/v1beta/{raw}"
        st, data, text = await request_json(client, "GET", url, _gemini_headers(url, headers))
        d = data or {}
        if d.get("error"):
            out.update(status="failed", error=_err_text(d, "视频生成失败"))
        elif d.get("done"):
            samples = (((d.get("response") or {}).get("generateVideoResponse") or {})
                       .get("generatedSamples") or [])
            uri = ((samples[0] or {}).get("video") or {}).get("uri", "") if samples else ""
            if uri:
                out.update(status="completed", progress=100, content_uri=uri)
            else:
                out.update(status="failed", error="视频生成失败（可能被安全策略拦截）")
        else:
            out["progress"] = 50
    else:
        raise HTTPException(400, f"不支持的视频协议：{fmt}")

    if st >= 400 and out["status"] == "processing":
        raise _upstream_fail(st, data, text)
    return out


def content_headers(fmt: str, uri: str, headers: dict) -> dict:
    """成品下载（需鉴权）的请求头。"""
    if fmt == "veo":
        return _gemini_headers(uri, headers)
    return {k: v for k, v in headers.items() if k.lower() != "content-type"}
