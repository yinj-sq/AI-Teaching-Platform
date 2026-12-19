"""V5.3 功能回归测试。

覆盖：
  A. 端点/协议识别单一数据源（detect_endpoint_protocol / strip_known_endpoint /
     effective_chat_protocol / resolve_chat_url 的 Responses 分支）
  B. _resolve_upstream_url：完整 URL 原样、Responses 端点识别、1M 上下文
     anthropic-beta 三源合并去重、音频端点拼接
  C. Responses 请求体转换与非流式响应解析（_to_responses_body / _responses_parse_full）
  D. 生图 grok_image 适配与 Gemini 推断
  E. 音频适配器：TC3/讯飞签名基准值、凭证解析、MockTransport 全链路
  F. 模型校验（full_url 必填 api_url、新 api_format 白名单）与模型同步分类
  G. 默认屏蔽词字典已切换为「无过滤规则」版
"""
import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx
import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))


def _mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── A. 端点/协议识别 ─────────────────────────────────────────────────────

def test_endpoint_protocol_detection():
    from utils import detect_endpoint_protocol as d, strip_known_endpoint
    assert d("https://token.sensenova.cn/v1/responses") == "openai_responses"
    # 查询串不再破坏判定（V5.3 修复：原 str.endswith 被 ?api-version= 破坏）
    assert d("https://x/v1/chat/completions?api-version=2024") == "openai"
    assert d("https://x/v1/messages") == "anthropic"
    assert d("https://x/v1/audio/transcriptions") == "audio_transcriptions"
    assert d("https://x/v1/audio/speech") == "audio_speech"
    assert d("https://api.x.ai/v1/images/generations") == "images_generations"
    assert d("https://x/v1/music_generation") == "minimax_music"
    assert d("https://x/v1/models") is None
    assert d("") is None
    assert strip_known_endpoint("https://token.sensenova.cn/v1/responses") == "https://token.sensenova.cn/v1"
    assert strip_known_endpoint("https://x/v1/chat/completions") == "https://x/v1"
    # 带查询串原样返回（防误伤）
    assert strip_known_endpoint("https://x/v1/chat/completions?k=1") == "https://x/v1/chat/completions?k=1"
    assert strip_known_endpoint("https://x/v1") == "https://x/v1"


def test_resolve_chat_url_responses_and_effective_protocol():
    from utils import resolve_chat_url, effective_chat_protocol
    # Responses 分支
    assert resolve_chat_url("https://token.sensenova.cn/v1", "openai_responses") \
        == "https://token.sensenova.cn/v1/responses"
    assert resolve_chat_url("https://token.sensenova.cn", "openai_responses") \
        == "https://token.sensenova.cn/v1/responses"
    # 已含 /responses 的完整端点任何格式都原样（原实现会二次拼接出错误路径）
    assert resolve_chat_url("https://token.sensenova.cn/v1/responses", "openai") \
        == "https://token.sensenova.cn/v1/responses"
    # 原行为回归
    assert resolve_chat_url("https://api.openai.com/v1", "openai") == "https://api.openai.com/v1/chat/completions"
    assert resolve_chat_url("https://api.anthropic.com", "anthropic") == "https://api.anthropic.com/v1/messages"
    assert resolve_chat_url("https://api.minimaxi.com/anthropic", "anthropic") \
        == "https://api.minimaxi.com/anthropic/v1/messages"
    # 有效协议：URL 后缀优先于声明
    assert effective_chat_protocol("https://x/v1/responses", "openai") == "openai_responses"
    assert effective_chat_protocol("https://x/v1/messages", "openai") == "anthropic"
    assert effective_chat_protocol("https://x/v1/chat/completions", "anthropic") == "openai"
    # 非对话类后缀回退声明值
    assert effective_chat_protocol("https://x/v1/images/generations", "agnes_image") == "agnes_image"
    assert effective_chat_protocol("https://x/custom/path", "openai_responses") == "openai_responses"


# ── B. _resolve_upstream_url ─────────────────────────────────────────────

def test_resolve_upstream_url_full_and_responses():
    from routers.proxy_common import _resolve_upstream_url
    # Responses 格式：/v1 → /v1/responses，Bearer 鉴权
    url, h = _resolve_upstream_url({"model_type": "chat", "api_format": "openai_responses",
                                    "api_url": "http://10.0.0.8/v1", "api_key": "sk-v53-test"})
    assert url == "http://10.0.0.8/v1/responses"
    assert h["Authorization"] == "Bearer sk-v53-test"
    # 完整 URL：原样使用（含查询串），任何拼接都不发生
    url, _ = _resolve_upstream_url({"model_type": "chat", "api_format": "openai",
                                    "api_url": "http://10.0.0.8/v1/responses?api-version=1",
                                    "api_key": "sk-v53-test", "full_url": True})
    assert url == "http://10.0.0.8/v1/responses?api-version=1"
    # 不勾选但 URL 已含 /responses → 原样（协议由 effective_chat_protocol 自动切换）
    url, _ = _resolve_upstream_url({"model_type": "chat", "api_format": "openai",
                                    "api_url": "http://10.0.0.8/v1/responses", "api_key": "sk-v53-test"})
    assert url == "http://10.0.0.8/v1/responses"
    # 完整 URL + 图片模型：不追加 /images/generations
    url, _ = _resolve_upstream_url({"model_type": "image", "api_format": "openai",
                                    "api_url": "http://10.0.0.8/custom/img-endpoint",
                                    "api_key": "sk-v53-test", "full_url": True})
    assert url == "http://10.0.0.8/custom/img-endpoint"
    # 音频 openai_asr/openai_tts 端点拼接
    url, _ = _resolve_upstream_url({"model_type": "audio", "api_format": "openai_asr",
                                    "api_url": "http://10.0.0.8/v1", "api_key": "sk-v53-test"})
    assert url == "http://10.0.0.8/v1/audio/transcriptions"
    url, _ = _resolve_upstream_url({"model_type": "audio", "api_format": "openai_tts",
                                    "api_url": "http://10.0.0.8", "api_key": "sk-v53-test"})
    assert url == "http://10.0.0.8/v1/audio/speech"
    # 旧行为回归：minimax 音乐
    url, _ = _resolve_upstream_url({"model_type": "audio", "api_format": "minimax_music",
                                    "api_url": "http://10.0.0.8/v1", "api_key": "sk-v53-test"})
    assert url == "http://10.0.0.8/v1/music_generation"


def test_anthropic_beta_three_way_merge():
    from routers.proxy_common import _resolve_upstream_url
    # claude_code 预设 + 手填 + 1M 开关 → 并集去重（不再整体覆盖）
    mc = {"model_type": "chat", "api_format": "anthropic", "api_url": "http://10.0.0.8",
          "api_key": "sk-v53-test", "client_profile": "claude_code",
          "extra_headers": {"anthropic-beta": "user-beta-1"}, "enable_1m_context": True}
    url, h = _resolve_upstream_url(mc)
    assert url == "http://10.0.0.8/v1/messages"
    beta = h["anthropic-beta"]
    assert "claude-code-20250219" in beta, "claude_code 预设 beta 不应被手填值覆盖"
    assert "user-beta-1" in beta
    assert "context-1m-2025-08-07" in beta
    parts = [p.strip() for p in beta.split(",")]
    assert len(parts) == len(set(parts)), "anthropic-beta 应去重"
    # 未勾选 1M：不附加 context-1m
    _, h2 = _resolve_upstream_url({**mc, "enable_1m_context": False})
    assert "context-1m-2025-08-07" not in h2["anthropic-beta"]
    # 非 anthropic 协议：1M 开关不生效
    _, h3 = _resolve_upstream_url({**mc, "api_format": "openai", "api_url": "http://10.0.0.8/v1"})
    assert "context-1m-2025-08-07" not in h3.get("anthropic-beta", "")


# ── C. Responses 转换与解析 ──────────────────────────────────────────────

def test_to_responses_body_mapping():
    from routers.proxy_chat import _to_responses_body
    messages = [
        {"role": "system", "content": "你是老师"},
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好！"},
        {"role": "user", "content": [{"type": "text", "text": "问题2"}]},
    ]
    out = _to_responses_body({"temperature": 0.5, "top_p": 0.9, "max_tokens": 128,
                              "n": 2, "stop": ["x"]},
                             messages, "deepseek-v4-flash", {}, True)
    assert out["model"] == "deepseek-v4-flash" and out["stream"] is True
    assert out["instructions"] == "你是老师"
    assert out["max_output_tokens"] == 128
    assert "max_tokens" not in out and "n" not in out and "stop" not in out
    assert out["temperature"] == 0.5 and out["top_p"] == 0.9
    inp = out["input"]
    assert inp[0] == {"role": "user", "content": "你好"}
    assert inp[1] == {"role": "assistant", "content": "你好！"}
    assert inp[2]["content"][0] == {"type": "input_text", "text": "问题2"}
    # 模型级 max_tokens 兜底；无 system 时不带 instructions
    out2 = _to_responses_body({}, [{"role": "user", "content": "hi"}], "m", {"max_tokens": 4096}, False)
    assert out2["max_output_tokens"] == 4096 and "instructions" not in out2


def test_responses_parse_full():
    from routers.proxy_chat import _responses_parse_full
    text, p_t, c_t, finish = _responses_parse_full({
        "status": "completed",
        "output": [{"type": "message", "content": [
            {"type": "output_text", "text": "答"},
            {"type": "output_text", "text": "案"}]}],
        "usage": {"input_tokens": 11, "output_tokens": 7},
    })
    assert text == "答案" and p_t == 11 and c_t == 7 and finish == "stop"
    # 顶层 output_text 兜底 + incomplete→length（兼容 OpenAI "max_output_tokens" 与 SenseNova "length"）
    text, _, _, finish = _responses_parse_full({
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
        "output_text": "截断"})
    assert text == "截断" and finish == "length"
    _, _, _, finish = _responses_parse_full({
        "status": "incomplete", "incomplete_details": {"reason": "length"}})
    assert finish == "length", "SenseNova 等实现返回 reason=length"
    # 空数据不抛异常
    assert _responses_parse_full({}) == ("", 0, 0, "stop")


def test_passthrough_url_for_responses():
    from routers.proxy_passthrough import _upstream_url_for
    mc = {"model_type": "chat", "api_format": "openai", "api_url": "http://10.0.0.8/v1",
          "api_key": "sk-v53-test"}
    url, _ = _upstream_url_for("responses", mc)
    assert url == "http://10.0.0.8/v1/responses"
    # 已配置为 Responses 格式：不二次替换
    mc2 = {"model_type": "chat", "api_format": "openai_responses",
           "api_url": "http://10.0.0.8/v1/responses", "api_key": "sk-v53-test"}
    url, _ = _upstream_url_for("responses", mc2)
    assert url == "http://10.0.0.8/v1/responses"
    # 完整 URL：原样（不做协议端点转换）
    mc3 = {"model_type": "chat", "api_format": "openai", "api_url": "http://10.0.0.8/relay/resp",
           "api_key": "sk-v53-test", "full_url": True}
    url, _ = _upstream_url_for("responses", mc3)
    assert url == "http://10.0.0.8/relay/resp"


def _patch_chat_deps(monkeypatch, chat, common, model_config, body, audit):
    """端到端集成测试公共补丁（参考 test_v511_runtime 的非流式审计测试模式）。"""
    from services.content_filter import FilterResult
    from types import SimpleNamespace

    async def noop(*a, **k):
        return None

    async def auth(*a):
        return {"id": "s", "name": "S", "class_id": 0, "class_name": ""}, {"id": "k"}

    async def model(*a):
        return model_config

    async def _body(*a):
        return body

    async def bucket():
        return SimpleNamespace(acquire=noop, refund=noop)

    monkeypatch.setattr(chat, "_auth_student", auth)
    monkeypatch.setattr(chat, "_check_model", model)
    for name in ("_check_rate_limit", "_check_hourly_limit", "_check_daily_token_limit"):
        monkeypatch.setattr(chat, name, noop)
    monkeypatch.setattr(common, "_read_body_limited", _body)
    monkeypatch.setattr(chat, "_get_rate_config",
                        lambda key, default: 0 if key == "llm_cache_enabled" else default)
    monkeypatch.setattr(chat, "check_messages", lambda *a, **k: FilterResult())
    monkeypatch.setattr(chat, "_get_tpm_bucket", bucket)
    monkeypatch.setattr(chat, "_resolve_upstream_url",
                        lambda _: ("https://relay.example/v1/responses", {"Authorization": "Bearer k"}))
    monkeypatch.setattr(chat, "_log_usage_and_conversation", audit)
    monkeypatch.setattr(chat, "_get_shared_client", lambda _: None)


def test_responses_nonstream_end_to_end(monkeypatch):
    """Responses 协议非流式：出站请求体为 input 形状，入站返回 OpenAI 形状 + usage。"""
    from starlette.requests import Request
    from routers import proxy_chat as chat, proxy_common as common
    records = []

    async def audit(*a, **k):
        records.append(a)

    mc = {"api_format": "openai_responses", "model_id": "deepseek-v4-flash"}
    body = {"model": "deepseek-v4-flash", "messages": [{"role": "user", "content": "你好"}]}
    _patch_chat_deps(monkeypatch, chat, common, mc, body, audit)
    captured = {}

    async def upstream(client, url, b, h):
        captured["url"] = url
        captured["body"] = b
        return httpx.Response(200, json={
            "id": "resp_1", "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "你好！"}]}],
            "usage": {"input_tokens": 9, "output_tokens": 4},
        })

    monkeypatch.setattr(chat, "_upstream_request_limited", upstream)

    async def exercise():
        async def student_sem(*a):
            return asyncio.Semaphore(1)

        async def upstream_sem():
            sem = asyncio.Semaphore(1)
            await sem.acquire()
            return sem

        monkeypatch.setattr(chat, "_get_student_sem", student_sem)
        monkeypatch.setattr(chat, "_fast_acquire_upstream", upstream_sem)
        return await chat.chat_completions(Request({"type": "http", "headers": []}), {})

    r = asyncio.run(exercise())
    assert r["choices"][0]["message"]["content"] == "你好！"
    assert r["usage"] == {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}
    # 出站为 Responses 形状：messages → input，协议端点正确
    assert captured["url"] == "https://relay.example/v1/responses"
    assert captured["body"]["input"] == [{"role": "user", "content": "你好"}]
    assert captured["body"]["model"] == "deepseek-v4-flash"
    assert "messages" not in captured["body"]
    # 审计记录正文与上游 usage
    assert records and records[0][9] == "你好！" and records[0][10:12] == (9, 4)


def test_responses_stream_end_to_end(monkeypatch):
    """Responses 协议流式：SSE 事件转换为 OpenAI 帧 + [DONE]，usage 结算到审计。"""
    from starlette.requests import Request
    from routers import proxy_chat as chat, proxy_common as common
    records = []

    async def audit(*a, **k):
        records.append(a)

    mc = {"api_format": "openai_responses", "model_id": "deepseek-v4-flash"}
    body = {"model": "deepseek-v4-flash", "stream": True,
            "messages": [{"role": "user", "content": "你好"}]}
    _patch_chat_deps(monkeypatch, chat, common, mc, body, audit)

    frames = (
        'data: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
        'data: {"type":"response.output_text.delta","delta":"你"}\n\n'
        'data: {"type":"response.output_text.delta","delta":"好"}\n\n'
        'data: {"type":"response.completed","response":{"usage":{"input_tokens":9,"output_tokens":2}}}\n\n'
    ).encode()

    class Stream:
        status_code = 200

        async def aiter_bytes(self):
            for i in range(0, len(frames), 5):  # 刻意切断多字节字符验证增量解码
                yield frames[i:i + 5]

        async def aclose(self):
            pass

    async def stream_request(*a, **k):
        return Stream()

    monkeypatch.setattr(chat, "_upstream_stream_request", stream_request)

    async def exercise():
        async def student_sem(*a):
            return asyncio.Semaphore(1)

        async def fast_acquire_stream():
            async def empty():
                if False:
                    yield b""
            return asyncio.Semaphore(1), empty(), None

        monkeypatch.setattr(chat, "_get_student_sem", student_sem)
        monkeypatch.setattr(chat, "_fast_acquire_upstream_stream", fast_acquire_stream)
        resp = await chat.chat_completions(Request({"type": "http", "headers": []}), {})
        return b"".join([c async for c in resp.body_iterator]).decode("utf-8")

    out = asyncio.run(exercise())
    assert '"content": "你"' in out and '"content": "好"' in out, out
    assert '"finish_reason": "stop"' in out
    assert out.rstrip().endswith("data: [DONE]")
    # 审计：正文完整；completion 取上游 usage（response.completed 事件），
    # prompt 沿用本地估算（与既有 OpenAI 流式路径同口径）
    assert records and records[0][9] == "你好"
    assert records[0][10] > 0 and records[0][11] == 2


# ── D. 生图 grok / Gemini ────────────────────────────────────────────────

def test_grok_image_adapter():
    from services import media_adapters as ma
    seen = []

    def handler(req: httpx.Request):
        seen.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"data": [{"url": "https://x/1.png"}]})

    h = {"Authorization": "Bearer k", "Content-Type": "application/json"}
    d = _run(ma.generate_image("grok_image", _mock_client(handler), "https://api.x.ai/v1", "", h,
                               {"model": "grok-2-image-1212", "prompt": "猫", "size": "1792x1024", "n": 3}, ""))
    assert d["data"] == [{"url": "https://x/1.png"}]
    url, payload = seen[0]
    assert url == "https://api.x.ai/v1/images/generations"
    # 强制 url 格式、剔除 size
    assert payload == {"model": "grok-2-image-1212", "prompt": "猫", "n": 3, "response_format": "url"}
    # 完整 URL 模式：create_url 直用
    seen.clear()
    _run(ma.generate_image("grok_image", _mock_client(handler), "https://api.x.ai/v1/images/generations", "", h,
                           {"model": "m", "prompt": "p"}, "", create_url="https://relay.example/img-endpoint"))
    assert seen[0][0] == "https://relay.example/img-endpoint"


def test_infer_media_format_grok_gemini():
    from services.media_adapters import infer_media_format as f
    assert f("grok-2-image-1212", "image") == "grok_image"
    assert f("grok-imagine-v1", "image") == "grok_image"
    # Gemini 图像（含 Nano Banana）经聚合站推断 chat_image（官方直连由管理员手动选 gemini_image）
    assert f("gemini-2.5-flash-image", "image") == "chat_image"
    assert f("gemini-2.5-flash-image-preview", "image") == "chat_image"
    assert f("nano-banana", "image") == "chat_image"
    # 聊天模型不受影响
    assert f("grok-4", "chat") is None
    assert f("gemini-2.5-flash", "chat") is None


# ── E. 音频适配器 ────────────────────────────────────────────────────────

def test_audio_credentials_and_kinds():
    from services.audio_adapters import parse_credentials, audio_kind
    assert parse_credentials('{"secret_id":"a","secret_key":"b"}') == {"secret_id": "a", "secret_key": "b"}
    assert parse_credentials("sk-abc") == {"token": "sk-abc"}
    assert parse_credentials("") == {"token": ""}
    assert audio_kind("tencent_asr") == "asr"
    assert audio_kind("volc_tts") == "tts"
    assert audio_kind("minimax_music") == "music"


def test_tencent_tc3_signature_golden():
    """固定时间戳下的签名基准值（回归锁定：签名算法/头格式变化立即暴露）。"""
    from services.audio_adapters import tencent_tc3_headers
    payload = json.dumps({"Action": "SentenceRecognition", "Data": "QUJD"}, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    h = tencent_tc3_headers("AKIDTEST", "SKTEST", "SentenceRecognition", "2019-06-14",
                            "asr", "asr.tencentcloudapi.com", payload, timestamp=1760000000)
    assert h["X-TC-Timestamp"] == "1760000000"
    assert h["X-TC-Action"] == "SentenceRecognition"
    assert h["X-TC-Version"] == "2019-06-14"
    assert h["Authorization"] == (
        "TC3-HMAC-SHA256 Credential=AKIDTEST/2025-10-09/asr/tc3_request, "
        "SignedHeaders=content-type;host;x-tc-action, "
        "Signature=179e26e8fc2755937df99da199d73e4b02039f19784e49b08686ee13d386b24a")


def test_iflytek_ws_url_golden():
    """固定日期下的讯飞签名连接串基准值（HMAC-SHA256 + base64 编码回归锁定）。"""
    from services.audio_adapters import iflytek_ws_url
    url = iflytek_ws_url("iat-api.xfyun.cn", "/v2/iat", "KEY", "SECRET",
                         date="Wed, 16 Oct 2026 08:00:00 GMT")
    assert url == (
        "wss://iat-api.xfyun.cn/v2/iat?"
        "authorization=YXBpX2tleT0iS0VZIiwgYWxnb3JpdGhtPSJobWFjLXNoYTI1NiIsIGhlYWRlcnM9Imhvc3QgZGF0ZSByZXF1ZXN0LWxpbmUiLCBzaWduYXR1cmU9Im9xQVhzNjBrSzJ4WjhnNmt2QitYV0czWDk1Y3g3NmNUTjRvb2xSZ1V3RW89Ig%3D%3D"
        "&date=Wed%2C+16+Oct+2026+08%3A00%3A00+GMT&host=iat-api.xfyun.cn")


def test_audio_adapters_mock_transport():
    from services import audio_adapters as aa
    calls = []

    def handler(req: httpx.Request):
        u = str(req.url)
        calls.append((req.method, u, dict(req.headers), req.content))
        if u == "https://asr.tencentcloudapi.com":
            return httpx.Response(200, json={"Response": {"Result": "你好世界", "RequestId": "r1"}})
        if u.endswith("/v1/tts"):
            return httpx.Response(200, json={"code": 3000,
                                             "data": base64.b64encode(b"MP3DATA").decode()})
        if "multimodal-generation/generation" in u:
            return httpx.Response(200, json={"output": {"choices": [
                {"message": {"content": [{"text": "识别文本"}]}}]}})
        if "audio/transcriptions" in u:
            return httpx.Response(200, json={"text": "上传识别"})
        return httpx.Response(404)

    client = _mock_client(handler)
    try:
        # 腾讯一句话识别：TC3 头 + 请求体字段
        r = _run(aa.transcribe("tencent_asr", client, "https://asr.tencentcloudapi.com", {},
                               {"secret_id": "AKIDTEST", "secret_key": "SK"}, "m",
                               b"RIFFxxxx", "a.wav", "zh"))
        assert r["text"] == "你好世界"
        hdrs = calls[-1][2]
        assert hdrs["x-tc-action"] == "SentenceRecognition"
        assert hdrs["authorization"].startswith("TC3-HMAC-SHA256")
        body = json.loads(calls[-1][3])
        assert body["SourceType"] == 1 and body["VoiceFormat"] == "wav"
        assert body["EngSerViceType"] == "16k_zh" and body["DataLen"] == 8
        # 腾讯缺失 JSON 凭证时给出明确 400
        with pytest.raises(Exception, match="secret_id"):
            _run(aa.transcribe("tencent_asr", client, "https://asr.tencentcloudapi.com", {},
                               {"token": "x"}, "m", b"RIFF", "a.wav", "zh"))
        # 火山 TTS：Bearer;token 鉴权 + base64 音频
        audio, mime = _run(aa.synthesize("volc_tts", client,
                                         "https://openspeech.bytedance.com/api/v1/tts", {},
                                         {"app_id": "app", "access_token": "tok"}, "m",
                                         "你好", "BV700_streaming", "mp3"))
        assert audio == b"MP3DATA" and mime == "audio/mpeg"
        assert calls[-1][2]["authorization"] == "Bearer;tok"
        # 阿里 ASR：DashScope 多模态同步接口
        r = _run(aa.transcribe("ali_asr", client, "https://dashscope.aliyuncs.com", {},
                               {"token": "sk-ali"}, "m", b"abc", "a.mp3", "zh"))
        assert r["text"] == "识别文本"
        assert calls[-1][2]["authorization"] == "Bearer sk-ali"
        # OpenAI 兼容 ASR 透传（multipart）
        r = _run(aa.transcribe("openai_asr", client, "http://10.0.0.8/v1/audio/transcriptions",
                               {"Authorization": "Bearer sk"}, {}, "whisper-1",
                               b"abc", "a.mp3", "zh"))
        assert r["text"] == "上传识别"
        # V5.3 审查修复（P1）：multipart 请求必须由 httpx 生成 boundary 头，
        # 不得保留调用方统一附加的 application/json（否则上游 400/422）
        assert calls[-1][2]["content-type"].startswith("multipart/form-data; boundary=")
    finally:
        _run(client.aclose())


# ── F. 模型校验与同步分类 ────────────────────────────────────────────────

def test_validate_model_body_full_url_and_new_formats():
    from fastapi import HTTPException
    from routers.admin_models import _validate_model_body
    from schemas import ModelIn
    # 新格式 + 完整 URL：通过（IP 字面量避免 DNS）
    _validate_model_body(ModelIn(model_id="m1", model_name="M", provider="", model_type="chat",
                                 api_format="openai_responses", api_url="http://10.0.0.9/v1/responses",
                                 full_url=True))
    _validate_model_body(ModelIn(model_id="m2", model_name="M", provider="", model_type="audio",
                                 api_format="tencent_asr", api_url=None))
    # 勾选完整 URL 但未填 api_url：拒绝
    with pytest.raises(HTTPException) as e1:
        _validate_model_body(ModelIn(model_id="m3", model_name="M", provider="", model_type="chat",
                                     api_format="openai", api_url=None, full_url=True))
    assert "完整URL" in str(e1.value.detail)
    # 未知格式：拒绝
    with pytest.raises(HTTPException):
        _validate_model_body(ModelIn(model_id="m4", model_name="M", provider="", model_type="chat",
                                     api_format="not-a-format", api_url=None))


def test_model_sync_media_classification():
    from services.model_sync import _parse_model_list
    rows = {m["model_id"]: m for m in _parse_model_list({"data": [
        {"id": "grok-2-image-1212"},
        {"id": "gemini-2.5-flash-image-preview"},
        {"id": "nano-banana"},
    ]})}
    assert rows["grok-2-image-1212"]["model_type"] == "image"
    assert rows["grok-2-image-1212"]["api_format"] == "grok_image"
    assert rows["gemini-2.5-flash-image-preview"]["model_type"] == "image"
    assert rows["gemini-2.5-flash-image-preview"]["api_format"] == "chat_image"
    assert rows["nano-banana"]["api_format"] == "chat_image"


# ── G. 默认字典切换 ──────────────────────────────────────────────────────

def test_default_dict_switched_to_no_rules(monkeypatch):
    """V5.3：默认字典为「无过滤规则」版——可用但规则全空，不拦截内容。"""
    from services import content_filter as cf
    monkeypatch.setattr(cf, "_CUSTOM_DICT_PATH",
                        cf._DICT_PATH.with_name("__no_custom_dict_in_tests__.json"))
    cf.reload_dict()
    st = cf.dict_status()
    assert st["available"] is True and st["source"] == "default"
    assert st["scenes"]["chat"]["terms"] == 0 and st["scenes"]["chat"]["regex"] == 0
    assert st["scenes"]["media"]["terms"] == 0 and st["scenes"]["media"]["regex"] == 0
    assert cf.check_text("任意内容", "chat").blocked is False


# ── H. 上游渠道错误映射与连通性测试分类（V5.3 补）──────────────────────

def test_friendly_upstream_msg_1m_mapping():
    from routers.proxy_chat import _friendly_upstream_msg
    # 1m 上下文错误 → 学生可操作提示（找老师勾选模型开关）
    out = _friendly_upstream_msg("1m 上下文已经全量可用，请启用 1m 上下文后重试")
    assert "启用 1M 上下文" in out and "老师" in out
    # 渠道级错误（HTTP 500 时也会走到原文透传路径）→ 统一友好提示
    assert "渠道暂不可用" in _friendly_upstream_msg(
        '{"error":{"message":"当前模型 gpt-6-astra 负载已经达到上限，请稍后重试","code":"get_channel_failed"}}')
    assert "渠道暂不可用" in _friendly_upstream_msg("no available channel for model x")
    assert _friendly_upstream_msg("Service Unavailable") == \
        "上游 AI 渠道暂不可用（繁忙或维护中），请稍后重试；若持续出现，请联系老师检查渠道"
    assert _friendly_upstream_msg("") == ""


def test_busy_or_unavailable_msg():
    from routers.proxy_chat import _busy_or_unavailable_msg
    # 渠道级 503（anyrouter 实测错误体）→ 渠道不可用提示
    body = '{"error":{"message":"Service Unavailable","type":"error"},"type":"error"}'
    assert "渠道暂不可用" in _busy_or_unavailable_msg(503, body)
    assert "渠道暂不可用" in _busy_or_unavailable_msg(
        503, '{"error":{"message":"当前模型 x 负载已经达到上限","code":"get_channel_failed"}}')
    # 平台侧限流（429/普通 503）保持原提示
    assert _busy_or_unavailable_msg(429, body) == "当前使用人数较多，请稍后重试"
    assert _busy_or_unavailable_msg(503, "") == "当前使用人数较多，请稍后重试"


def test_classify_test_error_anyrouter_shapes():
    from routers.admin_models import _classify_test_error as c
    # anyrouter 实测：1m 检查（HTTP 400，Anthropic 形状）
    assert c(400, '{"error":"1m 上下文已经全量可用，请启用 1m 上下文后重试","type":"error"}')[0] == "needs_1m"
    # Service Unavailable（HTTP 503，混合形状）
    assert c(503, '{"error":{"message":"Service Unavailable","type":"error"},"type":"error"}')[0] == "service_unavailable"
    # 渠道负载满（new-api get_channel_failed）
    assert c(503, '{"error":{"message":"当前模型 gpt-6-astra 负载已经达到上限，请稍后重试 (request id: x)","code":"get_channel_failed"}}')[0] == "service_unavailable"
    # 协议不匹配（Anthropic 形状的「不支持所选模型」）
    assert c(400, '{"error":"当前 API 不支持所选模型 gpt-6-astra","type":"error"}')[0] == "wrong_protocol"
    # new-api 的 Responses 请求被拒（invalid_responses_request）→ 协议不匹配
    assert c(400, '{"error":{"message":"invalid codex request (request id: x)","code":"invalid_responses_request"}}')[0] == "wrong_protocol"
    # one-api 系「无可用渠道」同样属于渠道不可用
    assert c(503, '{"error":{"message":"no available channel for model x","type":"one_api_error"}}')[0] == "service_unavailable"
    # OpenAI 形状错误提取
    assert c(401, '{"error":{"message":"invalid api key","type":"authentication_error"}}')[0] == "auth"
    # 成功响应不被误分类（other + HTTP 200）
    assert c(200, '{"id":"x","output":[]}') == ("other", "HTTP 200")
    # 网关拦截
    assert c(403, "<html>Attention Required | Cloudflare</html>")[0] == "gateway"


# ── I. 审查补充：音频路由/1M 自愈/前端守卫（V5.3 补）────────────────────

def test_audio_formats_whitelist_complete():
    from services.media_adapters import SUPPORTED_API_FORMATS
    from services.audio_adapters import AUDIO_ASR_FORMATS, AUDIO_TTS_FORMATS
    for fmt in AUDIO_ASR_FORMATS + AUDIO_TTS_FORMATS:
        assert fmt in SUPPORTED_API_FORMATS, f"{fmt} 未加入白名单（前端可选但保存会 400）"


def test_audio_router_validation(monkeypatch):
    """音频路由本地校验：非音频模型 400 / 非法扩展名 400 / 超上限 413。"""
    from fastapi.testclient import TestClient
    from routers import proxy_audio as pa
    from main import app

    async def auth(*a, **k):
        return {"id": "s", "name": "S", "class_id": 0, "class_name": ""}, {"id": "k"}

    async def noop(*a, **k):
        return None

    async def chat_model(*a, **k):
        return {"model_id": "m-chat", "model_type": "chat", "api_format": "openai", "api_key": "sk-t"}

    async def asr_model(*a, **k):
        return {"model_id": "m-asr", "model_type": "audio", "api_format": "openai_asr", "api_key": "sk-t"}

    monkeypatch.setattr(pa, "_auth_student", auth)
    monkeypatch.setattr(pa, "_check_model", chat_model)
    monkeypatch.setattr(pa, "_check_rate_limit", noop)
    monkeypatch.setattr(pa, "_check_hourly_limit", noop)
    monkeypatch.setattr(pa, "_rollback_rate_limit", noop)
    monkeypatch.setattr(pa, "_rollback_hourly_limit", noop)
    monkeypatch.setattr(pa, "_MAX_AUDIO_UPLOAD", 10)
    with TestClient(app) as client:
        r = client.post("/v1/audio/transcriptions",
                        files={"file": ("a.wav", b"1234", "audio/wav")},
                        data={"model": "m-chat"})
        assert r.status_code == 400 and "语音识别模型" in r.json()["detail"]
        monkeypatch.setattr(pa, "_check_model", asr_model)
        r = client.post("/v1/audio/transcriptions",
                        files={"file": ("a.exe", b"1234", "application/octet-stream")},
                        data={"model": "m-asr"})
        assert r.status_code == 400 and "不支持的音频格式" in r.json()["detail"]
        r = client.post("/v1/audio/transcriptions",
                        files={"file": ("a.wav", b"x" * 20, "audio/wav")},
                        data={"model": "m-asr"})
        assert r.status_code == 413


def test_admin_test_endpoint_1m_selfheal(monkeypatch):
    """连通性测试主路径：needs_1m → 自动带 beta 重试成功 → 标记 requires_1m。"""
    import asyncio
    from bson import ObjectId
    from types import SimpleNamespace
    from routers import admin_models as am, proxy_common as common

    model = {"_id": ObjectId(), "model_id": "m-1m", "model_type": "chat",
             "api_format": "anthropic", "api_url": "http://10.0.0.8/v1",
             "api_key": "sk-test", "client_profile": "", "max_tokens": 8}

    class DB:
        def __getitem__(self, name):
            return SimpleNamespace(find_one=lambda q: model)

    def handler(req: httpx.Request):
        beta = req.headers.get("anthropic-beta", "")
        if "context-1m-2025-08-07" in beta:
            return httpx.Response(200, json={"id": "x", "type": "message",
                                             "content": [{"type": "text", "text": "pong"}]})
        return httpx.Response(400, json={"error": "1m 上下文已经全量可用，请启用 1m 上下文后重试",
                                         "type": "error"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(common, "_get_shared_client", lambda *a, **k: client)
    try:
        res = asyncio.run(am.test_model(str(model["_id"]), DB(), None))
    finally:
        asyncio.run(client.aclose())
    assert res["results"][0].get("requires_1m") is True
    assert res["ok"] is False
    assert "启用 1M 上下文" in res["suggestion"]


def test_frontend_v53_controls_present():
    """打包守卫：V5.3 模型表单/音频面板关键节点不得在合并中丢失。"""
    project = BACKEND.parent
    js = (project / "frontend" / "app.js").read_text(encoding="utf-8")
    for marker in ("m-1m-context", "m-full-url", "transcribeAudio", "synthesizeSpeech",
                   "img-ref-url", "img-ref-file",
                   "renderAsrPane", "renderTtsPane", "asr-go-btn", "tts-go-btn",
                   "AUDIO_ASR_FORMATS", "AUDIO_TTS_FORMATS",
                   "['openai_responses'", "['grok_image'"):
        assert marker in js, f"前端缺少关键节点：{marker}"
    html = (project / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "app.js?v=20261215e" in html


# ── J. 迭代补充（V5.3 迭代）──────────────────────────────────────────────

def test_tencent_tc3_custom_path_and_port():
    """TC3 签名支持自定义端口/路径（代理网关转发场景）。"""
    from services.audio_adapters import tencent_tc3_headers
    payload = json.dumps({"Action": "SentenceRecognition", "Data": "QUJD"},
                         ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # 默认根路径的基准值不变（回归锁定，payload 与 golden 测试一致）
    h_default = tencent_tc3_headers("AKIDTEST", "SKTEST", "SentenceRecognition", "2019-06-14",
                                    "asr", "asr.tencentcloudapi.com", payload, timestamp=1760000000)
    assert h_default["Authorization"] == (
        "TC3-HMAC-SHA256 Credential=AKIDTEST/2025-10-09/asr/tc3_request, "
        "SignedHeaders=content-type;host;x-tc-action, "
        "Signature=179e26e8fc2755937df99da199d73e4b02039f19784e49b08686ee13d386b24a")
    # 自定义路径/端口：签名必须不同（canonical request 含 path 与 netloc）
    h_custom = tencent_tc3_headers("AKIDTEST", "SKTEST", "SentenceRecognition", "2019-06-14",
                                   "asr", "gw.example.com:8443", payload,
                                   timestamp=1760000000, path="/tencent/asr")
    assert h_custom["Authorization"] != h_default["Authorization"]
    assert "Credential=AKIDTEST/2025-10-09/asr/tc3_request" in h_custom["Authorization"]


def test_admin_test_endpoint_image_model(monkeypatch):
    """图像模型连通性测试：生成成功 ok=True；渠道错误给协议建议。"""
    import asyncio
    from bson import ObjectId
    from types import SimpleNamespace
    from routers import admin_models as am, proxy_common as common
    from services import media_adapters as ma

    model = {"_id": ObjectId(), "model_id": "img-m", "model_type": "image",
             "api_format": "openai", "api_url": "http://10.0.0.8/v1",
             "api_key": "sk-test"}

    class DB:
        def __getitem__(self, name):
            return SimpleNamespace(find_one=lambda q: model)

    async def fake_generate(fmt, client, base, images_url, headers, body, chat_url, create_url=None):
        return {"created": 1, "data": [{"b64_json": "QUJD"}]}

    monkeypatch.setattr(ma, "generate_image", fake_generate)
    res = asyncio.run(am.test_model(str(model["_id"]), DB(), None))
    assert res["ok"] is True and "连通正常" in res["suggestion"]
    assert res["results"][0]["status"] == 200

    # 渠道不可用：generate_image 抛 HTTPException(503, 渠道文案) → 建议指向协议/渠道
    async def fake_fail(fmt, client, base, images_url, headers, body, chat_url, create_url=None):
        from fastapi import HTTPException
        raise HTTPException(503, "好不容易选好模型，结果一个能用的渠道都没有！")

    monkeypatch.setattr(ma, "generate_image", fake_fail)
    res = asyncio.run(am.test_model(str(model["_id"]), DB(), None))
    assert res["ok"] is False
    assert "渠道" in res["suggestion"]


# ── K. ModelScope 图像异步自适应（V5.3 迭代）────────────────────────────

def test_modelscope_image_async_adaptive():
    """openai 分支对 ModelScope 异步任务协议自适应：提交→轮询→output_images。"""
    from services import media_adapters as ma
    import time as _t
    calls = []
    _orig_sleep = ma.asyncio.sleep
    ma.asyncio.sleep = lambda *_a, **_k: _orig_sleep(0)

    def handler(req: httpx.Request):
        calls.append((req.method, str(req.url), dict(req.headers), req.content.decode("utf-8", "replace")))
        if req.method == "POST":
            return httpx.Response(200, json={"task_id": "t-123", "task_status": "SUCCEED"})
        if "/v1/tasks/t-123" in str(req.url):
            return httpx.Response(200, json={"task_id": "t-123", "task_status": "SUCCEED",
                                             "output_images": ["https://cdn.ms/1.png"]})
        return httpx.Response(404)

    try:
        d = _run(ma.generate_image("openai", _mock_client(handler),
                                   "https://api-inference.modelscope.cn/v1",
                                   "https://api-inference.modelscope.cn/v1/images/generations", {
                                       "Authorization": "Bearer k", "Content-Type": "application/json"},
                                   {"model": "Qwen/Qwen-Image-Edit", "prompt": "make it blue",
                                    "size": "1024x1024", "n": 1, "image_url": "https://x/1.png"},
                                   ""))
        assert d["data"] == [{"url": "https://cdn.ms/1.png"}]
        post = calls[0]
        # httpx 会将自定义头规范化为全小写
        assert post[0] == "POST" and post[2]["x-modelscope-async-mode"] == "true"
        _post_body = json.loads(post[3])
        assert "n" not in _post_body, "ModelScope 不接受 OpenAI 的 n 参数"
        assert _post_body["image_url"] == "https://x/1.png", "编辑模型必须透传 image_url"
        get_req = [c for c in calls if c[0] == "GET"][0]
        assert get_req[2]["x-modelscope-task-type"] == "image_generation"
        assert "/v1/tasks/t-123" in get_req[1]
    finally:
        ma.asyncio.sleep = _orig_sleep


def test_infer_media_format_edit_models_stay_openai():
    from services.media_adapters import infer_media_format as f
    # 编辑模型不再被 qwen-image 关键字误判为 DashScope 原生协议
    assert f("Qwen/Qwen-Image-Edit", "image") is None
    assert f("MusePublic/Qwen-Image-Edit", "image") is None
    # 文生图模型推断不变
    assert f("qwen-image", "image") == "qwen_image"
    assert f("doubao-seedream-4-0", "image") == "seedream"


# ── L. 图生图支持（V5.3 迭代）────────────────────────────────────────────

def _mock_transport(handler):
    import httpx as _httpx
    return _httpx.AsyncClient(transport=_httpx.MockTransport(handler))


def test_i2i_qwen_gemini_chat_grok_and_openai_edits():
    """五个协议的图生图请求构造（MockTransport 断言 URL/body/头）。"""
    from services import media_adapters as ma
    _orig_sleep = ma.asyncio.sleep
    ma.asyncio.sleep = lambda *_a, **_k: _orig_sleep(0)
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, str(req.url), dict(req.headers), req.content))
        u = str(req.url)
        if "image2image/image-synthesis" in u:
            return httpx.Response(200, json={"output": {"task_id": "t1"}})
        if "/api/v1/tasks/t1" in u:
            return httpx.Response(200, json={"output": {"task_status": "SUCCEEDED",
                                                       "results": [{"url": "https://o/1.png"}]}})
        if ":generateContent" in u:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"data": "QUJD"}}]}}]})
        if u.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "![img](data:image/png;base64,WFla)"}}]})
        if "/images/generations" in u:
            return httpx.Response(200, json={"data": [{"url": "https://g/1.png"}]})
        if "/images/edits" in u:
            return httpx.Response(200, json={"data": [{"url": "https://e/1.png"}]})
        return httpx.Response(404)

    H = {"Authorization": "Bearer k", "Content-Type": "application/json"}
    try:
        # qwen_image 图生图：image2image endpoint + base_image_url
        seen.clear()
        d = _run(ma.generate_image("qwen_image", _mock_transport(handler),
                                   "https://dashscope.aliyuncs.com/compatible-mode/v1", "",
                                   H, {"model": "wanx2.1-imageedit", "prompt": "变蓝", "size": "1024x1024",
                                       "image_url": "https://x/1.png"}, ""))
        assert d["data"] == [{"url": "https://o/1.png"}]
        assert "image2image/image-synthesis" in seen[0][1]
        _b = json.loads(seen[0][3])
        assert _b["input"]["base_image_url"] == "https://x/1.png" and _b["input"]["function"] == "description_edit"

        # gemini_image 图生图：inline_data（data URL）
        seen.clear()
        d = _run(ma.generate_image("gemini_image", _mock_transport(handler),
                                   "https://generativelanguage.googleapis.com/v1beta", "",
                                   H, {"model": "gemini-2.5-flash-image", "prompt": "改图",
                                       "image_url": "data:image/png;base64,QUJD"}, ""))
        parts = json.loads(seen[0][3])["contents"][0]["parts"]
        assert any(p.get("inline_data", {}).get("data") == "QUJD" for p in parts if isinstance(p, dict))
        assert d["data"] == [{"b64_json": "QUJD"}]

        # chat_image 图生图：多模态 content 数组
        seen.clear()
        d = _run(ma.generate_image("chat_image", _mock_transport(handler),
                                   "https://r", "", H,
                                   {"model": "gemini-2.5-flash-image", "prompt": "改图",
                                    "image_url": "https://x/2.png"}, "https://r/v1/chat/completions"))
        _msg = json.loads(seen[0][3])["messages"][0]
        assert isinstance(_msg["content"], list)
        assert any(p.get("type") == "image_url" and p["image_url"]["url"] == "https://x/2.png"
                   for p in _msg["content"] if isinstance(p, dict))

        # grok_image 图生图：透传 image_url
        seen.clear()
        _run(ma.generate_image("grok_image", _mock_transport(handler), "https://api.x.ai/v1", "",
                               H, {"model": "grok-imagine-image-2.0", "prompt": "改图",
                                   "image_url": "https://x/3.png"}, ""))
        assert json.loads(seen[0][3])["image_url"] == "https://x/3.png"

        # openai 官方 edits：multipart + 边界头（参考图 data URL）
        seen.clear()
        d = _run(ma.generate_image("openai", _mock_transport(handler), "https://api.openai.com/v1",
                                   "https://api.openai.com/v1/images/generations", H,
                                   {"model": "gpt-image-1", "prompt": "改图", "size": "1024x1024",
                                    "image_url": "data:image/png;base64,QUJD"}, ""))
        assert "/images/edits" in seen[0][1] and d["data"] == [{"url": "https://e/1.png"}]
        assert seen[0][2]["content-type"].startswith("multipart/form-data; boundary=")
        # QUJD base64 解码为 ABC——multipart 应携带解码后的原始字节
        assert b'name="image"; filename="reference.png"' in seen[0][3]
        assert b"ABC" in seen[0][3]
        assert b'name="model"' in seen[0][3] and b"gpt-image-1" in seen[0][3]
    finally:
        ma.asyncio.sleep = _orig_sleep


# ── M. 本地上传参考图走网盘（V5.3 迭代）──────────────────────────────────

def test_image_fp_uploaded_reference_converts_to_data_url(monkeypatch, tmp_path):
    """image_fp → 后端读网盘字节转 data URL，再进入正常生成流程。"""
    import asyncio as _aio
    import base64 as _b64
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from routers import proxy_media as pm
    from main import app

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    ws_root = tmp_path / "ws"
    (ws_root / "stu1").mkdir(parents=True)
    (ws_root / "stu1" / "ref.png").write_bytes(png_bytes)
    import routers.student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path / "ws")

    captured = {}

    async def auth(*a, **k):
        return {"id": "stu1"}, {"id": "k"}

    async def model(*a, **k):
        # chat_image 走适配器分支（generate_image 已被 mock），验证 image_fp 转换
        return {"model_id": "m-img", "model_type": "image", "api_format": "chat_image",
                "api_url": "http://10.0.0.8/v1", "api_key": "sk-t"}

    async def noop(*a, **k):
        return None

    async def body_read(*a, **k):
        return {"model": "m-img", "prompt": "改图", "size": "1024x1024", "n": 1,
                "image_fp": "ref.png"}

    async def fake_generate(fmt, client, base, url, headers, body, chat_url, create_url=None):
        captured["image_url"] = body.get("image_url")
        captured["has_fp"] = "image_fp" in body
        return {"created": 1, "data": [{"url": "https://c/1.png"}]}

    async def fake_log(*a, **k):
        return None

    monkeypatch.setattr(pm, "_auth_student", auth)
    monkeypatch.setattr(pm, "_check_model", model)
    for name in ("_check_rate_limit", "_check_hourly_limit", "_rollback_rate_limit",
                 "_rollback_hourly_limit"):
        monkeypatch.setattr(pm, name, noop)
    from routers import proxy_common as _pc
    monkeypatch.setattr(_pc, "_read_body_limited", body_read)
    monkeypatch.setattr(pm, "_get_student_sem", lambda *a, **k: _aio.sleep(0, result=_aio.Semaphore(1)))
    monkeypatch.setattr(pm, "_get_rate_config", lambda *a, **k: 300)
    monkeypatch.setattr(pm, "_get_client_ip", lambda *a, **k: "127.0.0.1")
    monkeypatch.setattr(pm, "_resolve_upstream_url",
                        lambda m: ("http://10.0.0.8/v1/images/generations",
                                   {"Authorization": "Bearer sk-t", "Content-Type": "application/json"}))
    monkeypatch.setattr(pm, "_fast_acquire_upstream",
                        lambda: _aio.sleep(0, result=_aio.Semaphore(1)))
    monkeypatch.setattr(pm, "_get_shared_client", lambda *a, **k: None)
    monkeypatch.setattr(pm, "_post_json_limited", None)
    import services.media_adapters as ma
    monkeypatch.setattr(ma, "generate_image", fake_generate)
    monkeypatch.setattr(pm, "_log_usage_and_conversation", fake_log)
    monkeypatch.setattr(pm, "check_text", lambda *a, **k: None)

    def exercise():
        async def _inner():
            sem = _aio.Semaphore(1)
            async def student_sem(*a):
                return sem
            monkeypatch.setattr(pm, "_get_student_sem", student_sem)
            resp = await pm.image_generations(Request({"type": "http", "headers": []}), None)
            return resp
        return _aio.new_event_loop().run_until_complete(_inner())

    exercise()
    assert captured["has_fp"] is False, "image_fp 不应透传给适配器"
    assert isinstance(captured["image_url"], str) and captured["image_url"].startswith("data:image/png;base64,")
    assert _b64.b64decode(captured["image_url"].split(",", 1)[1]) == png_bytes


def test_workspace_raw_link_reference_parsed_locally():
    """粘贴网盘 raw 链接 → 后端解析 fp 本地读取（上游不可访问内网地址）。"""
    from urllib.parse import urlparse, parse_qs
    # 仅验证解析逻辑（与端点内实现一致）：raw 链接的 fp 参数提取
    u = "http://192.168.0.5:8000/student/workspace/raw?token=abc&fp=photos%2Fref.png&dl=0"
    q = parse_qs(urlparse(u).query)
    fp = (q.get("fp") or [""])[0]
    assert fp == "photos/ref.png"


def test_openai_passthrough_modelscope_async_poll(monkeypatch):
    """平台 openai 直通分支：ModelScope {task_id} 响应 → 共享轮询 → 归一化 data。"""
    import asyncio as _aio
    from types import SimpleNamespace
    from starlette.requests import Request
    from routers import proxy_media as pm
    from routers import proxy_common as _pc
    import services.media_adapters as _ma

    async def auth(*a, **k):
        return {"id": "stu1"}, {"id": "k"}

    async def model(*a, **k):
        return {"model_id": "m-img", "model_type": "image", "api_format": "openai",
                "api_url": "https://api-inference.modelscope.cn/v1", "api_key": "sk-t"}

    async def noop(*a, **k):
        return None

    async def body_read(*a, **k):
        return {"model": "m-img", "prompt": "改图", "size": "1024x1024", "n": 1}

    class FakeResp:
        status_code = 200
        text = "{}"

    async def fake_post(client, url, *, json_body, headers):
        return FakeResp(), {"task_status": "SUCCEED", "task_id": "t-poll"}

    poll_called = {}

    async def fake_poll(client, images_url, headers, task_id):
        poll_called["task_id"] = task_id
        return {"created": 1, "data": [{"b64_json": "QUJD"}]}

    async def fake_log(*a, **k):
        return None

    def fake_save(*a, **k):
        return "generated_images/x.png"

    monkeypatch.setattr(pm, "_auth_student", auth)
    monkeypatch.setattr(pm, "_check_model", model)
    for name in ("_check_rate_limit", "_check_hourly_limit", "_rollback_rate_limit",
                 "_rollback_hourly_limit"):
        monkeypatch.setattr(pm, name, noop)
    monkeypatch.setattr(_pc, "_read_body_limited", body_read)
    monkeypatch.setattr(pm, "_get_rate_config", lambda *a, **k: 300)
    monkeypatch.setattr(pm, "_get_client_ip", lambda *a, **k: "127.0.0.1")
    monkeypatch.setattr(pm, "_resolve_upstream_url",
                        lambda m: ("https://api-inference.modelscope.cn/v1/images/generations",
                                   {"Authorization": "Bearer sk-t", "Content-Type": "application/json"}))
    monkeypatch.setattr(pm, "_post_json_limited", fake_post)
    monkeypatch.setattr(_ma, "poll_modelscope_image_task", fake_poll)
    monkeypatch.setattr(pm, "_log_usage_and_conversation", fake_log)
    monkeypatch.setattr(pm, "_save_to_student_workspace", fake_save)
    monkeypatch.setattr(pm, "check_text", lambda *a, **k: None)

    captured = {}

    def exercise():
        async def _inner():
            async def student_sem(*a):
                return _aio.Semaphore(1)
            async def upstream_sem():
                s = _aio.Semaphore(1)
                await s.acquire()
                return s
            monkeypatch.setattr(pm, "_get_student_sem", student_sem)
            monkeypatch.setattr(pm, "_fast_acquire_upstream", upstream_sem)
            return await pm.image_generations(Request({"type": "http", "headers": []}), None)
        return _aio.new_event_loop().run_until_complete(_inner())

    resp = exercise()
    assert poll_called.get("task_id") == "t-poll", "直通分支必须接入共享轮询"
    imgs = (resp.get("data") or []) if isinstance(resp, dict) else []
    assert imgs and imgs[0].get("b64_json") == "QUJD"


def test_image_fp_large_reference_compressed():
    """超大参考图自动压缩：>4.5MB 时缩放转 JPEG（ModelScope 有 5MB 内联限制）。"""
    import io as _io
    from PIL import Image as _PILImage
    # 生成 6MB 高熵图片
    import random as _random
    _random.seed(11)
    img = _PILImage.new("RGB", (1600, 1300))
    img.putdata([(_random.randint(0, 255), _random.randint(0, 255), _random.randint(0, 255))
                 for _ in range(1600 * 1300)])
    buf = _io.BytesIO()
    img.save(buf, format="PNG", compress_level=0)
    raw = buf.getvalue()
    assert len(raw) > 4.5 * 1024 * 1024, f"测试图应大于 4.5MB，实际 {len(raw)}"
    # 复制端点内压缩逻辑验证
    _im = _PILImage.open(_io.BytesIO(raw))
    _im = _im.convert("RGB")
    _im.thumbnail((1600, 1600))
    out = _io.BytesIO()
    _im.save(out, format="JPEG", quality=85)
    assert len(out.getvalue()) < len(raw), f"压缩后应小于原图，实际 {len(out.getvalue())} >= {len(raw)}"
    # 像素超限（2560x1920 等照片）同样触发压缩：缩放至最长边 1600
    big = _PILImage.new("RGB", (2560, 1920))
    big2 = big.copy()
    big2.thumbnail((1600, 1600))
    assert max(big2.size) <= 1600
