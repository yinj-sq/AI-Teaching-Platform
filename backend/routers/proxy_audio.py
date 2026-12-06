"""语音识别 / 语音合成代理（V5.3）。

端点（OpenAI 形状，便于前端与用量记录复用）：
  POST /v1/audio/transcriptions  multipart(file, model[, language]) → {"text": ...}
  POST /v1/audio/speech          JSON{model, input, voice?, response_format?}
                                 → 音频二进制（X-Workspace-Path 响应头携带落盘路径）

骨架与图片/视频/音乐端点一致：学生鉴权 → RPM/hourly 预占 → 模型校验 →
上游全局并发 → success 标记（一切非成功路径回滚预占计数）。

口径说明：
- ASR 识别结果不过滤（是学生上传音频的转录，过滤会破坏可用性）；
- TTS 合成文本走 check_text(media) 过滤（与生图/音乐 prompt 同口径）；
- 厂商专用协议（腾讯/阿里/火山/讯飞）的端点与凭证解析见 services/audio_adapters，
  凭证在模型「API Key」以纯 token 或 JSON（{"secret_id","secret_key"} 等）填写。
"""
import asyncio
import time as _time_module
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from config import upstream_api_key
from database import get_db
from services.audio_adapters import (AUDIO_ASR_FORMATS, AUDIO_TTS_FORMATS,
                                     DEFAULT_ENDPOINTS, parse_credentials,
                                     synthesize, transcribe)
from services.content_filter import check_text

from .proxy_common import (
    logger,
    _auth_student, _check_model,
    _check_rate_limit, _check_hourly_limit,
    _rollback_rate_limit, _rollback_hourly_limit,
    _get_student_sem, _get_rate_config, _get_client_ip,
    _resolve_upstream_url, _validate_upstream_url,
    _get_shared_client, _fast_acquire_upstream,
    _log_usage_and_conversation, _save_to_student_workspace,
)

router = APIRouter(tags=["proxy"])

# 与 audio_adapters._MAX_AUDIO_BYTES 一致（上传与适配器双层限制）
_MAX_AUDIO_UPLOAD = 25 * 1024 * 1024
_ALLOWED_AUDIO_EXT = ("wav", "mp3", "m4a", "aac", "flac", "ogg", "opus",
                      "pcm", "amr", "webm", "silk", "speex")


async def _read_upload_limited(file: UploadFile) -> bytes:
    """分块读取上传音频并限制大小（不复用 _read_body_limited——其只解析 JSON）。"""
    size = 0
    chunks: list[bytes] = []
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > _MAX_AUDIO_UPLOAD:
            raise HTTPException(413, "音频文件超过 25MB 上限")
        chunks.append(chunk)
    return b"".join(chunks)


def _audio_endpoint_and_creds(model_config: dict, fmt: str) -> tuple[str, dict, dict]:
    """返回 (endpoint, headers, creds)。

    - openai_* / minimax_* / deepseek_*：走通用 URL 解析（支持完整 URL 与系统
      Base URL），头部含鉴权与自定义附加头；
    - 厂商专用格式：api_url 或厂商官方默认端点（不回退系统 AUDIO_BASE_URL），
      鉴权在适配器内按凭证构造。
    """
    if fmt in ("openai_asr", "openai_tts", "minimax_asr", "minimax_tts",
               "deepseek_asr", "deepseek_tts"):
        url, headers = _resolve_upstream_url(model_config)
        return url, headers, {}
    endpoint = (model_config.get("api_url") or "").strip() or DEFAULT_ENDPOINTS.get(fmt, "")
    if not endpoint:
        raise HTTPException(503, f"该音频协议缺少可用端点配置（{fmt}）")
    if (model_config.get("api_url") or "").strip():
        # 与其它模型 api_url 同口径的运行时 SSRF 校验
        _validate_upstream_url(endpoint)
    return endpoint, {}, parse_credentials(upstream_api_key(model_config))


@router.post("/audio/transcriptions")
async def audio_transcriptions(request: Request,
                               file: UploadFile = File(...),
                               model: str = Form(...),
                               language: str = Form("zh"),
                               database=Depends(get_db)):
    """语音识别：上传音频文件 → 识别文本。"""
    s, vk = await _auth_student(request, database)
    minute_key = await _check_rate_limit(database, s["id"])
    try:
        hour_key = await _check_hourly_limit(database, s["id"])
    except HTTPException:
        await _rollback_rate_limit(database, s["id"], minute_key)
        raise

    try:
        model_config = await _check_model(database, model)
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
        fmt = model_config.get("api_format", "") or "openai_asr"
        if fmt not in AUDIO_ASR_FORMATS:
            raise HTTPException(400, "该模型不是语音识别模型（请在模型管理中选择「语音识别」类协议）")
        filename = file.filename or "audio.wav"
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        if ext not in _ALLOWED_AUDIO_EXT:
            raise HTTPException(400, f"不支持的音频格式 .{ext or '未知'}（支持 wav/mp3/m4a/flac/ogg/pcm 等）")
        audio_bytes = await _read_upload_limited(file)
        if not audio_bytes:
            raise HTTPException(400, "音频内容为空")
    except HTTPException:
        # 本地参数校验/读取类失败（请求尚未发往上游）回滚 RPM/hourly 预占
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
    client_ip = _get_client_ip(request)
    mid = model_config.get("model_id", model)
    upstream_mid = str(model_config.get("upstream_model_id") or mid)
    sem = await _get_student_sem(s["id"])
    held = None
    success = False
    try:
        # V5.3 审查修复（P2）：端点/凭证解析可能抛 400/503（SSRF/缺端点）——移入
        # 回滚保护区，避免配置类失败误扣学生配额；解析含 DNS 校验，放线程池执行
        endpoint, headers, creds = await asyncio.to_thread(_audio_endpoint_and_creds, model_config, fmt)
        # V5.3 审查修复（P1）：统一锁序——学生信号量在外、全局槽位在内（与对话
        # 路径一致）。原顺序相反，单学生可构造两方向互等的永久死锁
        async with sem:
            held = await _fast_acquire_upstream()
            try:
                result = await transcribe(fmt, _get_shared_client(float(upstream_timeout)),
                                          endpoint, headers, creds, upstream_mid,
                                          audio_bytes, filename, language or "zh")
            except httpx.HTTPError as e:
                logger.warning("语音识别上游服务异常: %s", e)
                raise HTTPException(502, "上游服务异常，请稍后重试")
        success = True
    finally:
        if held is not None:
            held.release()
        if not success:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)

    text = str(result.get("text") or "")
    # 用量记录（与音乐生成同口径的简化计量：文本按 4 字符≈1 token 估算）
    await _log_usage_and_conversation(
        database, s["id"], s.get("name", ""), s.get("class_id", 0),
        s.get("class_name", ""), vk["id"], client_ip, mid,
        [{"role": "user", "content": f"[语音识别] {filename}（{len(audio_bytes)} 字节）"}],
        text, 0, max(len(text) // 4, 1),
    )
    return {"text": text}


@router.post("/audio/speech")
async def audio_speech(request: Request, database=Depends(get_db)):
    """语音合成：文本 → 音频二进制（同时持久化到学生工作区）。"""
    s, vk = await _auth_student(request, database)
    minute_key = await _check_rate_limit(database, s["id"])
    try:
        hour_key = await _check_hourly_limit(database, s["id"])
    except HTTPException:
        await _rollback_rate_limit(database, s["id"], minute_key)
        raise

    try:
        from .proxy_common import _read_body_limited
        body: dict[str, Any] = await _read_body_limited(request)
        model_id = body.get("model")
        if not model_id:
            raise HTTPException(400, "缺少 model 字段")
        text = str(body.get("input") or "").strip()
        if not text:
            raise HTTPException(400, "缺少 input 文本")
        model_config = await _check_model(database, model_id)
        if not upstream_api_key(model_config):
            raise HTTPException(503, "尚未配置上游 API Key，请老师登录管理后台的系统配置填写后再使用 AI")
        fmt = model_config.get("api_format", "") or "openai_tts"
        if fmt not in AUDIO_TTS_FORMATS:
            raise HTTPException(400, "该模型不是语音合成模型（请在模型管理中选择「语音合成」类协议）")
    except HTTPException:
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise

    # 屏蔽词过滤：合成文本（media 场景，与生图/音乐 prompt 同口径）
    filter_result = await asyncio.to_thread(check_text, text, scene="media")
    if filter_result and filter_result.blocked:
        await _rollback_rate_limit(database, s["id"], minute_key)
        await _rollback_hourly_limit(database, s["id"], hour_key)
        raise HTTPException(400, filter_result.wrong_text)

    voice = str(body.get("voice") or "")
    audio_format = str(body.get("response_format") or body.get("format") or "mp3").lower()
    if audio_format in ("opus", "ogg_opus", "ogg"):
        audio_format = "ogg_opus"
    elif audio_format not in ("mp3", "wav", "pcm"):
        audio_format = "mp3"

    upstream_timeout = await asyncio.to_thread(_get_rate_config, "upstream_timeout", 300)
    client_ip = _get_client_ip(request)
    mid = model_config.get("model_id", model_id)
    upstream_mid = str(model_config.get("upstream_model_id") or mid)
    sem = await _get_student_sem(s["id"])
    held = None
    success = False
    try:
        # V5.3 审查修复（P2）：同 ASR——配置类失败也走回滚保护区；DNS 校验移出事件循环
        endpoint, headers, creds = await asyncio.to_thread(_audio_endpoint_and_creds, model_config, fmt)
        # V5.3 审查修复（P1）：统一锁序（学生在外、全局在内）
        async with sem:
            held = await _fast_acquire_upstream()
            try:
                audio_bytes, mime = await synthesize(
                    fmt, _get_shared_client(float(upstream_timeout)),
                    endpoint, headers, creds, upstream_mid, text, voice, audio_format)
            except httpx.HTTPError as e:
                logger.warning("语音合成上游服务异常: %s", e)
                raise HTTPException(502, "上游服务异常，请稍后重试")
        success = True
    finally:
        if held is not None:
            held.release()
        if not success:
            await _rollback_rate_limit(database, s["id"], minute_key)
            await _rollback_hourly_limit(database, s["id"], hour_key)

    # 持久化到学生工作区（与音乐生成一致；失败不阻断返回）
    ws_path = ""
    try:
        _ext = "ogg" if audio_format == "ogg_opus" else audio_format
        _fn = f"tts_{int(_time_module.time() * 1000)}.{_ext}"
        ws_path = await asyncio.to_thread(
            _save_to_student_workspace, s["id"], audio_bytes, "generated_audio", _fn)
    except Exception as _e:
        logger.warning("语音合成本地持久化失败: %s", _e)

    await _log_usage_and_conversation(
        database, s["id"], s.get("name", ""), s.get("class_id", 0),
        s.get("class_name", ""), vk["id"], client_ip, mid,
        [{"role": "user", "content": f"[语音合成] {text[:200]}"}],
        f"语音合成完成（{len(audio_bytes)} 字节）", max(len(text) // 4, 1), 0,
    )
    out_headers = {"X-Workspace-Path": ws_path} if ws_path else {}
    return Response(content=audio_bytes, media_type=mime, headers=out_headers)
