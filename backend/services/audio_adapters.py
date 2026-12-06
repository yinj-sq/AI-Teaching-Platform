"""语音识别（ASR）/ 语音合成（TTS）协议适配（V5.3）。

平台对外统一 OpenAI 形状（见 routers/proxy_audio.py）：
  POST /v1/audio/transcriptions  multipart(file, model[, language]) → {"text": ...}
  POST /v1/audio/speech          JSON{model, input, voice?, response_format?} → 音频二进制

本模块按模型的 api_format 翻译到各厂商协议：
  openai_asr / openai_tts   OpenAI 兼容端点（Bearer 鉴权，通话由调用方解析 URL）
  minimax_asr               MiniMax 语音识别 /v1/speech_to_text（multipart，model=asr-1.0）
  minimax_tts               MiniMax 语音合成 /v1/t2a_v2（speech-2.8-hd 等，返回 hex 音频）
  deepseek_asr              DeepSeek 语音识别 /v1/tools/asr（multipart，WAV/Opus）
  deepseek_tts              DeepSeek 语音合成 /v1/tools/tts（整段返回 WAV/PCM）
  tencent_asr               腾讯云一句话识别 SentenceRecognition（TC3-HMAC-SHA256 签名）
  tencent_tts               腾讯云语音合成 TextToVoice（返回 base64 音频，长文本分段拼接）
  ali_asr                   阿里百炼 Qwen-ASR（DashScope multimodal 同步接口，base64 音频）
  ali_tts                   阿里百炼 CosyVoice（DashScope multimodal 同步接口，音频 URL 下载）
  volc_asr                  火山引擎大模型录音识别极速版（X-Api-* 头鉴权）
  volc_tts                  火山引擎语音合成 /api/v1/tts（Authorization: Bearer;{token}）
  iflytek_asr / iflytek_tts 讯飞 WebSocket（HMAC-SHA256 签名 URL；依赖 websockets 包）

凭证（model_configs.api_key）兼容两种形态：
  纯 token 字符串：openai_* / minimax_* / deepseek_* / ali_* / volc_*（{"token": ...}）
  JSON 字符串：腾讯 {"secret_id","secret_key"}；
              讯飞 {"app_id","api_key","api_secret"}；
              火山 {"app_id","access_token"}（可选 "cluster"）

边界：
- 各厂商字段级细节以官方文档为准（实现按 2026-10 文档编写；厂商接口调整时
  以报错文案与官方文档核对）。
- 讯飞一句话识别仅接受 16k 单声道 PCM（裸流或标准 WAV）；其他格式给出明确报错。
"""
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid

import httpx
from urllib.parse import urlencode, urlparse

import asyncio
from fastapi import HTTPException

logger = logging.getLogger("audio_adapters")

AUDIO_ASR_FORMATS = ("openai_asr", "minimax_asr", "deepseek_asr",
                     "tencent_asr", "ali_asr", "volc_asr", "iflytek_asr")
AUDIO_TTS_FORMATS = ("openai_tts", "minimax_tts", "deepseek_tts",
                     "tencent_tts", "ali_tts", "volc_tts", "iflytek_tts")
AUDIO_FORMATS = AUDIO_ASR_FORMATS + AUDIO_TTS_FORMATS

# 厂商格式的默认端点（api_url 留空时使用；openai_* 由调用方按系统 Base URL 解析）
DEFAULT_ENDPOINTS: dict[str, str] = {
    "minimax_asr": "https://api.minimax.cn/v1/speech_to_text",
    "minimax_tts": "https://api.minimax.cn/v1/t2a_v2",
    "deepseek_asr": "https://api.deepseek.com/v1/tools/asr",
    "deepseek_tts": "https://api.deepseek.com/v1/tools/tts",
    "tencent_asr": "https://asr.tencentcloudapi.com",
    "tencent_tts": "https://tts.tencentcloudapi.com",
    "volc_asr": "https://openspeech.bytedance.com/api/v3/auc/bigmodel/recognize/flash",
    "volc_tts": "https://openspeech.bytedance.com/api/v1/tts",
    "ali_asr": "https://dashscope.aliyuncs.com",
    "ali_tts": "https://dashscope.aliyuncs.com",
    "iflytek_asr": "wss://iat-api.xfyun.cn/v2/iat",
    "iflytek_tts": "wss://tts-api.xfyun.cn/v2/tts",
}

# DashScope 多模态同步接口（Qwen-ASR / CosyVoice HTTP）
_ALI_GEN_PATH = "/api/v1/services/aigc/multimodal-generation/generation"

_EXT_MIME = {
    "wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac",
    "flac": "audio/flac", "ogg": "audio/ogg", "opus": "audio/ogg", "pcm": "audio/pcm",
    "amr": "audio/amr", "webm": "audio/webm",
}
_TTS_MIME = {"mp3": "audio/mpeg", "wav": "audio/wav", "pcm": "audio/pcm",
             "ogg_opus": "audio/ogg", "opus": "audio/ogg"}

# 阿里 Qwen-ASR 支持的语言（未标注时不给 language 参数）
_ALI_LANG = {"zh": "zh", "en": "en", "yue": "yue", "ja": "ja", "ko": "ko"}

_TENCENT_ENGINE = {"zh": "16k_zh", "en": "16k_en", "yue": "16k_yue",
                   "ja": "16k_ja", "ko": "16k_ko"}

_MAX_AUDIO_BYTES = 25 * 1024 * 1024  # 与调用方上传上限一致


# ── 通用工具 ──────────────────────────────────────────────────────────────

def audio_kind(api_format: str) -> str:
    """音频模型能力：asr（识别）/ tts（合成）/ music（MiniMax 音乐，沿用旧流程）。"""
    if api_format in AUDIO_ASR_FORMATS:
        return "asr"
    if api_format in AUDIO_TTS_FORMATS:
        return "tts"
    return "music"


def parse_credentials(raw: str | None) -> dict:
    """解析模型 api_key：JSON 字符串（多字段凭证）或纯 token。"""
    s = (raw or "").strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items() if v is not None}
        except json.JSONDecodeError:
            pass
    return {"token": s}


def _audio_fmt_of(filename: str) -> str:
    name = (filename or "").lower().rsplit("?", 1)[0]
    return name.rsplit(".", 1)[-1] if "." in name else ""


def _mime_of(fmt: str) -> str:
    return _EXT_MIME.get(fmt, "application/octet-stream")


def _cred_required(creds: dict, fields: tuple[str, ...], vendor: str, example: str) -> None:
    missing = [f for f in fields if not creds.get(f)]
    if missing:
        raise HTTPException(400, f"{vendor}：请在模型「API Key」中以 JSON 填写凭证，例如 {example}")


async def _post_raw_json(client, url: str, headers: dict, payload_bytes: bytes):
    """发送精确字节的 POST（TC3 签名要求签名串与请求体字节一致）。

    返回 (status_code, data|None, text)。响应读取带 20MB 上限。
    """
    req = client.build_request("POST", url, content=payload_bytes, headers=headers)
    resp = await client.send(req, stream=True)
    try:
        chunks, total = [], 0
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > 20 * 1024 * 1024:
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


async def _send_limited(client, request, max_bytes: int):
    """发送请求并以字节上限流式读取响应（V5.3 审查修复 P2：防上游超大响应）。

    返回 (resp, raw_bytes)；响应头在 aclose 前读取完毕，调用方可继续使用。
    """
    from routers.proxy_common import _read_response_limited
    resp = await client.send(request, stream=True)
    try:
        raw = await _read_response_limited(resp, max_bytes)
    finally:
        await resp.aclose()
    return resp, raw


def _helpers():
    """延迟导入 media_adapters 的公共工具（避免模块级循环依赖）。"""
    from services.media_adapters import request_json, _err_text, _upstream_fail, _redact
    return request_json, _err_text, _upstream_fail, _redact


# ── 腾讯云（TC3-HMAC-SHA256，纯 hmac/hashlib，无 SDK）────────────────────

def tencent_tc3_headers(secret_id: str, secret_key: str, action: str, version: str,
                        service: str, host: str, payload_bytes: bytes,
                        timestamp: int | None = None, path: str = "/") -> dict:
    """构造腾讯云 TC3-HMAC-SHA256 签名头（签名串与 payload_bytes 严格对应）。

    V5.3 迭代：host 可含端口（netloc）、path 可非根——管理员经自定义端口/路径
    的代理网关转发腾讯云时，签名串与实际请求一致才能通过鉴权。
    """
    ts = int(timestamp if timestamp is not None else time.time())
    date = time.strftime("%Y-%m-%d", time.gmtime(ts))
    ct = "application/json; charset=utf-8"
    canonical_headers = f"content-type:{ct}\nhost:{host}\nx-tc-action:{action.lower()}\n"
    signed_headers = "content-type;host;x-tc-action"
    hashed_payload = hashlib.sha256(payload_bytes).hexdigest()
    canonical_request = (f"POST\n{path}\n\n{canonical_headers}\n{signed_headers}\n"
                         f"{hashed_payload}")
    credential_scope = f"{date}/{service}/tc3_request"
    string_to_sign = (f"TC3-HMAC-SHA256\n{ts}\n{credential_scope}\n"
                      + hashlib.sha256(canonical_request.encode("utf-8")).hexdigest())

    def _hmac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    secret_date = _hmac(("TC3" + secret_key).encode("utf-8"), date)
    secret_service = _hmac(secret_date, service)
    secret_signing = _hmac(secret_service, "tc3_request")
    signature = hmac.new(secret_signing, string_to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    authorization = (f"TC3-HMAC-SHA256 Credential={secret_id}/{credential_scope}, "
                     f"SignedHeaders={signed_headers}, Signature={signature}")
    return {
        "Authorization": authorization,
        "Content-Type": ct,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(ts),
        "X-TC-Version": version,
    }


async def _tencent_call(client, endpoint, creds, action, version, service, payload) -> dict:
    _, _err_text, _upstream_fail, _redact = _helpers()
    _cred_required(creds, ("secret_id", "secret_key"), "腾讯云语音",
                   '{"secret_id":"AKID...","secret_key":"..."}')
    _parsed = urlparse(endpoint)
    host = _parsed.netloc or _parsed.hostname or f"{service}.tencentcloudapi.com"
    path = (_parsed.path or "/")
    payload_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = tencent_tc3_headers(creds["secret_id"], creds["secret_key"],
                                  action, version, service, host, payload_bytes,
                                  path=path)
    st, data, text = await _post_raw_json(client, endpoint, headers, payload_bytes)
    resp_obj = (data or {}).get("Response") if isinstance(data, dict) else None
    if st >= 400 or not isinstance(resp_obj, dict):
        raise _upstream_fail(st if st >= 400 else 502, data, text)
    err = resp_obj.get("Error")
    if isinstance(err, dict):
        raise HTTPException(400, _redact(str(err.get("Message") or "腾讯云语音服务返回错误")))
    return resp_obj


async def _tencent_transcribe(client, endpoint, creds, audio_bytes, filename, language) -> dict:
    fmt = _audio_fmt_of(filename)
    if fmt not in ("wav", "pcm", "mp3", "m4a", "ogg", "speex", "amr", "silk"):
        raise HTTPException(400, f"腾讯云一句话识别不支持 {fmt or '未知'} 格式（支持 wav/mp3/m4a/pcm 等）")
    if len(audio_bytes) > 5 * 1024 * 1024:
        raise HTTPException(400, "腾讯云一句话识别音频超过 5MB 上限（约 60 秒以内）")
    payload = {
        "ProjectId": 0,
        "EngSerViceType": _TENCENT_ENGINE.get((language or "zh").lower(), "16k_zh"),
        "SourceType": 1,  # 音频数据内联
        "VoiceFormat": fmt,
        "Data": base64.b64encode(audio_bytes).decode("ascii"),
        "DataLen": len(audio_bytes),
    }
    resp_obj = await _tencent_call(client, endpoint, creds, "SentenceRecognition",
                                   "2019-06-14", "asr", payload)
    return {"text": str(resp_obj.get("Result") or "")}


async def _tencent_synthesize(client, endpoint, creds, text, voice, audio_format) -> tuple[bytes, str]:
    try:
        voice_type = int(str(voice).strip()) if voice else 101001
    except ValueError:
        raise HTTPException(400, "腾讯云语音合成音色（VoiceType）需为数字，如 101001")
    codec = (audio_format or "mp3").lower()
    if codec not in ("mp3", "wav", "pcm"):
        codec = "mp3"
    # TextToVoice 单次 ≤150 字（中文），按 140 字符分段顺序合成后拼接
    segments = [text[i:i + 140] for i in range(0, max(len(text), 1), 140)] or [text]
    if codec != "mp3" and len(segments) > 1:
        # V5.3 审查修复（P2）：多段 WAV 直接字节拼接会得到带多个 RIFF 头的损坏
        # 文件——长文本统一改用 MP3 拼接（前端当前也只对腾讯开放 MP3）
        codec = "mp3"
    parts: list[bytes] = []
    for seg in segments:
        payload = {
            "Text": seg,
            "SessionId": str(uuid.uuid4()),
            "VoiceType": voice_type,
            "Codec": codec,
            "SampleRate": 16000,
        }
        resp_obj = await _tencent_call(client, endpoint, creds, "TextToVoice",
                                       "2019-08-23", "tts", payload)
        audio_b64 = resp_obj.get("Audio")
        if not isinstance(audio_b64, str) or not audio_b64:
            raise HTTPException(502, "腾讯云语音合成未返回音频数据")
        parts.append(base64.b64decode(audio_b64))
    return b"".join(parts), _TTS_MIME.get(codec, "audio/mpeg")


# ── MiniMax 语音（OpenAI 形状 + Bearer 鉴权）────────────────────────────

async def _minimax_transcribe(client, endpoint, headers, audio_bytes, filename, language, model) -> dict:
    """MiniMax ASR：POST /v1/speech_to_text（multipart，model 默认 asr-1.0）。

    语言通过 language 请求头传入（BCP-47），留空则自动识别混合语言。
    响应 {"text": "...", "duration": ...}。
    """
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    fh = {k: v for k, v in (headers or {}).items() if k.lower() != "content-type"}
    if language:
        fh["language"] = str(language)
    req = client.build_request(
        "POST", endpoint, headers=fh,
        files={"file": (filename or "audio.wav", audio_bytes, "application/octet-stream")},
        data={"model": model or "asr-1.0"},
    )
    resp, raw = await _send_limited(client, req, 20 * 1024 * 1024)
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if raw else None
    except json.JSONDecodeError:
        data = None
    if resp.status_code >= 400 or not isinstance(data, dict):
        raise HTTPException(resp.status_code if resp.status_code >= 400 else 502,
                            _redact(_err_text(data, text[:300])))
    return {"text": str(data.get("text") or "")}


async def _minimax_synthesize(client, endpoint, headers, text, voice, audio_format, model) -> tuple[bytes, str]:
    """MiniMax TTS：POST /v1/t2a_v2，响应 data.audio 为 hex 编码音频。"""
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    codec = (audio_format or "mp3").lower()
    if codec not in ("mp3", "wav", "pcm", "flac"):
        codec = "mp3"
    payload = {
        "model": model or "speech-2.8-hd",
        "text": text,
        "stream": False,
        "voice_setting": {"voice_id": voice or "male-qn-qingse", "speed": 1, "vol": 1, "pitch": 0},
        "audio_setting": {"sample_rate": 32000, "format": codec, "channel": 1},
    }
    st, data, raw_text = await request_json(client, "POST", endpoint, headers, payload)
    if st >= 400 or not isinstance(data, dict):
        raise _upstream_fail(st if st >= 400 else 502, data, raw_text)
    br = data.get("base_resp") or {}
    if br.get("status_code", 0) != 0:
        raise HTTPException(400, _redact(str(br.get("status_msg") or "MiniMax 语音合成失败")))
    audio_hex = (data.get("data") or {}).get("audio") or ""
    if not isinstance(audio_hex, str) or not audio_hex:
        raise HTTPException(502, "MiniMax 语音合成未返回音频数据")
    try:
        audio = bytes.fromhex(audio_hex)
    except ValueError:
        raise HTTPException(502, "MiniMax 语音合成返回的音频编码异常")
    fmt = str(((data.get("extra_info") or {}).get("audio_format") or codec)).lower()
    return audio, _TTS_MIME.get(fmt, "audio/mpeg")


# ── DeepSeek 语音工具（/v1/tools/asr 与 /v1/tools/tts）────────────────────

async def _deepseek_transcribe(client, endpoint, headers, audio_bytes, filename, language) -> dict:
    """DeepSeek ASR：POST /v1/tools/asr（multipart）。

    仅支持 16 位 PCM WAV 或 Ogg Opus，单文件 ≤8MiB、时长 ≤120 秒。
    """
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    fmt = _audio_fmt_of(filename)
    if fmt not in ("wav", "ogg", "opus"):
        raise HTTPException(400, "DeepSeek 语音识别仅支持 16 位 PCM WAV 或 Ogg Opus 格式，请转换后再上传")
    if len(audio_bytes) > 8 * 1024 * 1024:
        raise HTTPException(400, "DeepSeek 语音识别单文件不能超过 8MB（约 120 秒以内）")
    fh = {k: v for k, v in (headers or {}).items() if k.lower() != "content-type"}
    req = client.build_request(
        "POST", endpoint, headers=fh,
        files={"file": (filename or "audio.wav", audio_bytes, "application/octet-stream")},
    )
    resp, raw = await _send_limited(client, req, 20 * 1024 * 1024)
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if raw else None
    except json.JSONDecodeError:
        data = None
    if resp.status_code >= 400 or not isinstance(data, dict):
        raise HTTPException(resp.status_code if resp.status_code >= 400 else 502,
                            _redact(_err_text(data, text[:300])))
    return {"text": str(data.get("text") or "")}


async def _deepseek_synthesize(client, endpoint, headers, text, voice, audio_format) -> tuple[bytes, str]:
    """DeepSeek TTS：POST /v1/tools/tts，整段返回 WAV（默认）或 24kHz PCM。"""
    codec = "pcm" if (audio_format or "").lower() == "pcm" else "wav"
    payload = {"text": text, "voice_id": voice or "stella", "format": codec}
    req = client.build_request("POST", endpoint, json=payload, headers=headers)
    resp, raw = await _send_limited(client, req, 30 * 1024 * 1024)
    if resp.status_code >= 400:
        _, _err_text, _upstream_fail, _redact = _helpers()
        raise HTTPException(resp.status_code, _redact(raw.decode("utf-8", "replace")[:300]) or "DeepSeek 语音合成失败")
    mime = "audio/pcm" if codec == "pcm" else "audio/wav"
    return raw, mime


# ── 阿里百炼 DashScope（Qwen-ASR / CosyVoice）────────────────────────────

async def _ali_post(client, endpoint, token, payload) -> dict:
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    if not token:
        raise HTTPException(400, "阿里百炼语音：请填写 DashScope API Key")
    base = endpoint.rstrip("/")
    # 允许 api_url 直接写完整端点；否则拼 DashScope 多模态同步接口路径
    url = base if base.endswith(_ALI_GEN_PATH) else f"{base}{_ALI_GEN_PATH}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    st, data, text = await request_json(client, "POST", url, headers, payload)
    if st >= 400 or not isinstance(data, dict):
        raise _upstream_fail(st if st >= 400 else 502, data, text)
    if data.get("code"):
        raise HTTPException(400, _redact(str(data.get("message") or data.get("code"))))
    return data


async def _ali_transcribe(client, endpoint, creds, audio_bytes, filename, language) -> dict:
    fmt = _audio_fmt_of(filename) or "wav"
    data_url = f"data:{_mime_of(fmt)};base64,{base64.b64encode(audio_bytes).decode('ascii')}"
    payload = {
        "model": "qwen3-asr-flash",
        "input": {"messages": [{"role": "user", "content": [{"audio": data_url}]}]},
    }
    data = await _ali_post(client, endpoint, creds.get("token", ""), payload)
    out = data.get("output") or {}
    text = ""
    try:
        contents = ((out.get("choices") or [{}])[0].get("message") or {}).get("content")
        if isinstance(contents, str):
            text = contents
        elif isinstance(contents, list):
            text = "".join(str(c.get("text", "")) for c in contents if isinstance(c, dict))
    except (IndexError, AttributeError, TypeError):
        text = ""
    if not text:
        text = str(out.get("text") or "")
    return {"text": text}


async def _ali_synthesize(client, endpoint, creds, text, voice, audio_format) -> tuple[bytes, str]:
    payload = {
        "model": "cosyvoice-v2",
        "input": {"text": text, "voice": voice or "longxiaochun_v2"},
    }
    data = await _ali_post(client, endpoint, creds.get("token", ""), payload)
    out = data.get("output") or {}
    audio_obj = out.get("audio") if isinstance(out.get("audio"), dict) else {}
    url = str(audio_obj.get("url") or "")
    if url:
        # V5.3 审查修复（P1）：上游返回的下载地址必须按公网地址逐跳校验并固定 IP
        # （防被控上游返回 http://127.0.0.1 / 169.254.169.254 造成 SSRF 读原语），
        # 且限制响应大小（25MB），与图片/视频代理下载同口径
        from routers.proxy_common import _validate_and_pin_public_http_url
        try:
            pinned_url, pinned_ip = _validate_and_pin_public_http_url(url)
        except HTTPException:
            raise HTTPException(502, "语音合成音频地址不可用")
        _u = httpx.URL(pinned_url)
        _req = client.build_request(
            "GET", str(_u.copy_with(host=pinned_ip)),
            headers={"Host": _u.host} if _u.host else None,
            extensions={"sni_hostname": _u.host} if _u.scheme == "https" else None,
        )
        _resp, _raw = await _send_limited(client, _req, 25 * 1024 * 1024)
        if _resp.status_code >= 400:
            raise HTTPException(502, "语音合成音频下载失败")
        return _raw, _TTS_MIME.get((audio_format or "mp3").lower(), "audio/mpeg")
    audio_b64 = str(audio_obj.get("data") or "")
    if audio_b64:
        return base64.b64decode(audio_b64), _TTS_MIME.get((audio_format or "mp3").lower(), "audio/mpeg")
    raise HTTPException(502, "阿里百炼语音合成未返回音频数据")


# ── 火山引擎 openspeech ───────────────────────────────────────────────────

async def _volc_transcribe(client, endpoint, creds, audio_bytes, filename, language) -> dict:
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    _cred_required(creds, ("app_id", "access_token"), "火山引擎语音",
                   '{"app_id":"...","access_token":"..."}')
    fmt = _audio_fmt_of(filename) or "wav"
    headers = {
        "X-Api-App-Key": creds["app_id"],
        "X-Api-Access-Key": creds["access_token"],
        "X-Api-Resource-Id": "volc.bigasr.auc_turbo",
        "X-Api-Request-Id": str(uuid.uuid4()),
        "X-Api-Sequence": "-1",
        "Content-Type": "application/json",
    }
    payload = {
        "user": {"uid": "aitp"},
        "audio": {"format": fmt, "data": base64.b64encode(audio_bytes).decode("ascii")},
        "request": {"model_name": "bigmodel"},
    }
    req = client.build_request("POST", endpoint, json=payload, headers=headers)
    # V5.3 审查修复（P2）：20MB 上限，防异常上游超大响应打爆内存
    resp, raw = await _send_limited(client, req, 20 * 1024 * 1024)
    _status = resp.headers.get("X-Api-Status-Code", "")
    _msg = resp.headers.get("X-Api-Message", "")
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text) if raw else None
    except json.JSONDecodeError:
        data = None
    if resp.status_code >= 400 or (_status and _status != "20000000"):
        raise HTTPException(400, _redact(str(_msg or _err_text(data, "火山引擎语音识别失败"))))
    result = (data or {}).get("result") if isinstance(data, dict) else None
    out = ""
    if isinstance(result, dict):
        out = str(result.get("text") or "")
        if not out and isinstance(result.get("utterances"), list):
            out = "".join(str(u.get("text", "")) for u in result["utterances"] if isinstance(u, dict))
    if not out and isinstance(data, dict):
        out = str(data.get("text") or "")
    return {"text": out}


async def _volc_synthesize(client, endpoint, creds, text, voice, audio_format) -> tuple[bytes, str]:
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    _cred_required(creds, ("app_id", "access_token"), "火山引擎语音",
                   '{"app_id":"...","access_token":"..."}')
    codec = (audio_format or "mp3").lower()
    if codec not in ("mp3", "wav", "ogg_opus", "pcm"):
        codec = "mp3"
    payload = {
        "app": {"appid": creds["app_id"], "token": creds["access_token"],
                "cluster": creds.get("cluster") or "volcano_tts"},
        "user": {"uid": "aitp"},
        "audio": {"voice_type": voice or "BV700_streaming", "encoding": codec},
        "request": {"reqid": str(uuid.uuid4()), "text": text, "operation": "query"},
    }
    headers = {"Authorization": f"Bearer;{creds['access_token']}",
               "Content-Type": "application/json"}
    st, data, raw_text = await request_json(client, "POST", endpoint, headers, payload)
    if st >= 400 or not isinstance(data, dict):
        raise _upstream_fail(st if st >= 400 else 502, data, raw_text)
    if data.get("code") not in (3000, None):
        raise HTTPException(400, _redact(str(data.get("message") or f"火山引擎语音合成失败（code={data.get('code')}）")))
    audio_b64 = data.get("data")
    if not isinstance(audio_b64, str) or not audio_b64:
        raise HTTPException(502, "火山引擎语音合成未返回音频数据")
    return base64.b64decode(audio_b64), _TTS_MIME.get(codec, "audio/mpeg")


# ── 讯飞 WebSocket（iat 听写 / tts 在线合成）─────────────────────────────

def iflytek_ws_url(host: str, path: str, api_key: str, api_secret: str,
                   date: str | None = None) -> str:
    """构造讯飞 WebSocket 签名连接串（HMAC-SHA256 + base64，date 可注入便于测试）。"""
    _date = date or time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
    signature_origin = f"host: {host}\ndate: {_date}\nGET {path} HTTP/1.1"
    signature = base64.b64encode(
        hmac.new(api_secret.encode("utf-8"), signature_origin.encode("utf-8"),
                 hashlib.sha256).digest()).decode("ascii")
    authorization_origin = (f'api_key="{api_key}", algorithm="hmac-sha256", '
                            f'headers="host date request-line", signature="{signature}"')
    authorization = base64.b64encode(authorization_origin.encode("utf-8")).decode("ascii")
    return f"wss://{host}{path}?" + urlencode(
        {"authorization": authorization, "date": _date, "host": host})


def _iflytek_ws_target(endpoint: str) -> tuple[str, str]:
    """(host[:port], path)——V5.3 审查修复：保留自定义端口（签名与连接均需一致）。"""
    p = urlparse(endpoint)
    host = p.hostname or "iat-api.xfyun.cn"
    if p.port:
        host = f"{host}:{p.port}"
    return host, p.path or "/v2/iat"


def _pcm16_from_audio(audio_bytes: bytes, fmt: str) -> bytes:
    """取 16k 单声道 PCM：裸 pcm 直接用；标准 WAV 校验头并剥 44 字节。"""
    if fmt == "pcm":
        return audio_bytes
    if fmt == "wav":
        if audio_bytes[:4] == b"RIFF" and len(audio_bytes) > 44:
            # 常规 PCM WAV：校验采样率/声道（若有 fmt 块）
            if audio_bytes[20:22] == b"\x01\x00":  # PCM 格式码
                channels = int.from_bytes(audio_bytes[22:24], "little")
                rate = int.from_bytes(audio_bytes[24:28], "little")
                if channels != 1 or rate != 16000:
                    raise HTTPException(400, "讯飞一句话识别需 16kHz 单声道音频，请转换后再上传")
                # 跳过 fmt/data 块之前的所有头（常规 44 字节；带扩展块时扫描 data）
                idx = audio_bytes.find(b"data", 12)
                return audio_bytes[idx + 8:] if idx != -1 else audio_bytes[44:]
            return audio_bytes[44:]
        return audio_bytes
    raise HTTPException(400, f"讯飞一句话识别仅支持 16kHz 单声道 WAV 或 PCM（当前 {fmt or '未知'}）")


async def _iflytek_transcribe(client, endpoint, creds, audio_bytes, filename, language) -> dict:
    try:
        import websockets
    except ImportError:  # pragma: no cover - 依赖缺失时明确报错
        raise HTTPException(500, "服务器缺少 websockets 依赖，无法使用讯飞语音")
    _cred_required(creds, ("app_id", "api_key", "api_secret"), "讯飞语音",
                   '{"app_id":"...","api_key":"...","api_secret":"..."}')
    pcm = _pcm16_from_audio(audio_bytes, _audio_fmt_of(filename))
    host, path = _iflytek_ws_target(endpoint)
    url = iflytek_ws_url(host, path, creds["api_key"], creds["api_secret"])
    common = {"app_id": creds["app_id"]}
    business = {"language": "zh_cn" if (language or "zh").startswith("zh") else "en_us",
                "domain": "iat", "accent": "mandarin", "vad_eos": 10000}
    frame_size = 1280 * 2  # 40ms 16bit 16k

    async def _run():
        texts: list[str] = []
        async with websockets.connect(url, close_timeout=5, open_timeout=15) as ws:
            chunks = [pcm[i:i + frame_size] for i in range(0, max(len(pcm), 1), frame_size)] or [b""]
            for i, chunk in enumerate(chunks):
                # V5.3 审查修复（P2）：单帧音频原实现永远不发结束帧（status=2），
                # 服务端要等 VAD 超时——首帧即末帧时直接以 status=2 收尾
                if len(chunks) == 1:
                    status = 2
                else:
                    status = 0 if i == 0 else (2 if i == len(chunks) - 1 else 1)
                body = {
                    "data": {"status": status,
                             "format": "audio/L16;rate=16000",
                             "encoding": "raw",
                             "audio": base64.b64encode(chunk).decode("ascii")},
                }
                if i == 0:
                    body["common"] = common
                    body["business"] = business
                await ws.send(json.dumps(body))
            while True:
                raw = await ws.recv()
                obj = json.loads(raw)
                if obj.get("code"):
                    raise HTTPException(400, str(obj.get("message") or f"讯飞识别失败（code={obj.get('code')}）"))
                data = obj.get("data") or {}
                result = data.get("result") or {}
                ws_items = result.get("ws") or []
                for it in ws_items:
                    for cw in (it.get("cw") or []):
                        w = cw.get("w")
                        if isinstance(w, str):
                            texts.append(w)
                if data.get("status") == 2:
                    break
        return "".join(texts)

    try:
        text = await asyncio.wait_for(_run(), 120)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("讯飞识别异常: %s", e)
        raise HTTPException(502, f"讯飞语音服务连接失败：{type(e).__name__}")
    return {"text": text}


async def _iflytek_synthesize(client, endpoint, creds, text, voice, audio_format) -> tuple[bytes, str]:
    try:
        import websockets
    except ImportError:  # pragma: no cover
        raise HTTPException(500, "服务器缺少 websockets 依赖，无法使用讯飞语音")
    _cred_required(creds, ("app_id", "api_key", "api_secret"), "讯飞语音",
                   '{"app_id":"...","api_key":"...","api_secret":"..."}')
    host, path = _iflytek_ws_target(endpoint)
    url = iflytek_ws_url(host, path, creds["api_key"], creds["api_secret"])
    business = {"aue": "lame", "sfl": 1, "auf": "audio/L16;rate=16000",
                "vcn": voice or "xiaoyan", "tte": "UTF8"}
    payload = {
        "common": {"app_id": creds["app_id"]},
        "business": business,
        "data": {"status": 2, "text": base64.b64encode(text.encode("utf-8")).decode("ascii")},
    }

    async def _run():
        parts: list[bytes] = []
        async with websockets.connect(url, close_timeout=5, open_timeout=15) as ws:
            await ws.send(json.dumps(payload))
            while True:
                raw = await ws.recv()
                obj = json.loads(raw)
                if obj.get("code"):
                    raise HTTPException(400, str(obj.get("message") or f"讯飞合成失败（code={obj.get('code')}）"))
                data = obj.get("data") or {}
                audio_b64 = data.get("audio")
                if isinstance(audio_b64, str) and audio_b64:
                    parts.append(base64.b64decode(audio_b64))
                if data.get("status") == 2:
                    break
        return b"".join(parts)

    try:
        audio = await asyncio.wait_for(_run(), 120)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("讯飞合成异常: %s", e)
        raise HTTPException(502, f"讯飞语音服务连接失败：{type(e).__name__}")
    if not audio:
        raise HTTPException(502, "讯飞语音合成未返回音频数据")
    return audio, _TTS_MIME.get((audio_format or "mp3").lower(), "audio/mpeg")


# ── 统一入口 ──────────────────────────────────────────────────────────────

async def transcribe(fmt: str, client, endpoint: str, headers: dict, creds: dict,
                     model: str, audio_bytes: bytes, filename: str = "",
                     language: str = "zh") -> dict:
    """语音识别统一入口：返回 {"text": str}。"""
    request_json, _err_text, _upstream_fail, _redact = _helpers()
    if not audio_bytes:
        raise HTTPException(400, "音频内容为空")
    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise HTTPException(413, "音频文件超过 25MB 上限")
    if fmt == "openai_asr":
        data = {"model": model}
        if language:
            data["language"] = language
        # V5.3 审查修复（P1）：multipart 上传必须移除统一附加的 application/json——
        # httpx 不覆盖显式 Content-Type，否则上游收到 JSON 头 + multipart 体，
        # 返回 400/422（该路径此前实际不可用）；改为由 httpx 生成 boundary 头
        fh = {k: v for k, v in (headers or {}).items() if k.lower() != "content-type"}
        req = client.build_request(
            "POST", endpoint, headers=fh,
            files={"file": (filename or "audio.wav", audio_bytes, "application/octet-stream")},
            data=data,
        )
        resp, raw = await _send_limited(client, req, 20 * 1024 * 1024)
        if resp.status_code >= 400:
            raise HTTPException(resp.status_code,
                                _redact(raw.decode("utf-8", "replace")[:300]) or "上游语音识别失败")
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            obj = None
        if not isinstance(obj, dict):
            raise HTTPException(502, "上游返回的数据格式异常")
        return {"text": str(obj.get("text") or "")}
    if fmt == "minimax_asr":
        return await _minimax_transcribe(client, endpoint, headers, audio_bytes, filename, language, model)
    if fmt == "deepseek_asr":
        return await _deepseek_transcribe(client, endpoint, headers, audio_bytes, filename, language)
    if fmt == "tencent_asr":
        return await _tencent_transcribe(client, endpoint, creds, audio_bytes, filename, language)
    if fmt == "ali_asr":
        return await _ali_transcribe(client, endpoint, creds, audio_bytes, filename, language)
    if fmt == "volc_asr":
        return await _volc_transcribe(client, endpoint, creds, audio_bytes, filename, language)
    if fmt == "iflytek_asr":
        return await _iflytek_transcribe(client, endpoint, creds, audio_bytes, filename, language)
    raise HTTPException(400, f"不支持的语音识别格式：{fmt}")


async def synthesize(fmt: str, client, endpoint: str, headers: dict, creds: dict,
                     model: str, text: str, voice: str = "",
                     audio_format: str = "mp3") -> tuple[bytes, str]:
    """语音合成统一入口：返回 (音频字节, MIME)。"""
    if not (text or "").strip():
        raise HTTPException(400, "合成文本不能为空")
    if len(text) > 5000:
        raise HTTPException(400, "合成文本过长（≤5000 字符），请分段合成")
    if fmt == "openai_tts":
        payload = {"model": model, "input": text, "voice": voice or "alloy",
                   "response_format": (audio_format or "mp3").lower()}
        req = client.build_request("POST", endpoint, json=payload, headers=headers)
        # V5.3 审查修复（P2）：30MB 上限（合成音频可能较大）
        resp, raw = await _send_limited(client, req, 30 * 1024 * 1024)
        if resp.status_code >= 400:
            _, _err_text, _upstream_fail, _redact = _helpers()
            raise HTTPException(resp.status_code,
                                _redact(raw.decode("utf-8", "replace")[:300]) or "上游语音合成失败")
        mime = (resp.headers.get("content-type") or "audio/mpeg").split(";")[0]
        return raw, mime
    if fmt == "minimax_tts":
        return await _minimax_synthesize(client, endpoint, headers, text, voice, audio_format, model)
    if fmt == "deepseek_tts":
        return await _deepseek_synthesize(client, endpoint, headers, text, voice, audio_format)
    if fmt == "tencent_tts":
        return await _tencent_synthesize(client, endpoint, creds, text, voice, audio_format)
    if fmt == "ali_tts":
        return await _ali_synthesize(client, endpoint, creds, text, voice, audio_format)
    if fmt == "volc_tts":
        return await _volc_synthesize(client, endpoint, creds, text, voice, audio_format)
    if fmt == "iflytek_tts":
        return await _iflytek_synthesize(client, endpoint, creds, text, voice, audio_format)
    raise HTTPException(400, f"不支持的语音合成格式：{fmt}")
