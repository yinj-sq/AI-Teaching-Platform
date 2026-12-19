# -*- coding: utf-8 -*-
"""V6.3 Gemini 支持校对回归测试（接口路径、模型同步、图像与视频适配）。"""
import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))


def _run(coro):
    return asyncio.run(coro)


def _mock_client(handler):
    transport = httpx.MockTransport(handler)
    return httpx.AsyncClient(transport=transport)


def test_resolve_gemini_chat_urls():
    from utils import resolve_chat_url, VERSION_PREFIXES
    assert "/v1beta/openai" in VERSION_PREFIXES
    base = "https://generativelanguage.googleapis.com"
    assert resolve_chat_url(base + "/v1beta/openai", "openai") == \
        base + "/v1beta/openai/chat/completions"
    assert resolve_chat_url(base + "/v1beta/openai/", "openai") == \
        base + "/v1beta/openai/chat/completions"
    assert resolve_chat_url(base + "/v1beta", "openai") == \
        base + "/v1beta/openai/chat/completions"
    assert resolve_chat_url(base, "openai") == \
        base + "/v1beta/openai/chat/completions"
    # 完整端点原样返回
    full = base + "/v1beta/openai/chat/completions"
    assert resolve_chat_url(full, "openai") == full


def test_resolve_upstream_headers_for_gemini_openai_compat():
    from routers.proxy_common import _resolve_upstream_url
    cfg = {
        "model_id": "gemini-3.5-flash", "model_type": "chat", "api_format": "openai",
        "api_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key": "AIza-test-key",
    }
    url, headers = _resolve_upstream_url(cfg)
    assert url == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert headers.get("Authorization") == "Bearer AIza-test-key"
    assert "x-api-key" not in headers and "anthropic-version" not in headers


def test_model_sync_gemini_openai_and_native_formats():
    from services import model_sync as ms
    assert ms._models_urls("https://generativelanguage.googleapis.com/v1beta/openai") == [
        "https://generativelanguage.googleapis.com/v1beta/openai/models"
    ]
    assert ms._models_urls("https://generativelanguage.googleapis.com/v1beta") == [
        "https://generativelanguage.googleapis.com/v1beta/openai/models",
        "https://generativelanguage.googleapis.com/v1beta/models",
    ]
    # OpenAI 兼容列表（官方 Google 地址）
    data = {"data": [
        {"id": "models/gemini-3.5-flash", "display_name": "Gemini 3.5 Flash"},
        {"id": "gemini-3.1-flash-image"},
    ]}
    rows = ms._parse_model_list(data, base_url="https://generativelanguage.googleapis.com/v1beta/openai")
    by_id = {r["model_id"]: r for r in rows}
    assert "gemini-3.5-flash" in by_id and "models/gemini-3.5-flash" not in by_id
    assert by_id["gemini-3.5-flash"]["provider"] == "Google"
    assert by_id["gemini-3.5-flash"]["model_name"] == "Gemini 3.5 Flash"
    assert by_id["gemini-3.5-flash"]["api_format"] == "openai"
    assert by_id["gemini-3.1-flash-image"]["model_type"] == "image"
    assert by_id["gemini-3.1-flash-image"]["api_format"] == "gemini_image"
    # 第三方聚合器保持 chat_image 推断
    rows2 = ms._parse_model_list({"data": [{"id": "gemini-3.1-flash-image"}]},
                                 base_url="https://relay.example.com/v1")
    assert rows2[0]["api_format"] == "chat_image"
    # Gemini 原生 ListModels 格式
    native = {"models": [
        {"name": "models/gemini-3.1-pro-preview", "displayName": "Gemini 3.1 Pro"},
        {"name": "models/gemini-3.1-flash-image", "displayName": "Nano Banana 2"},
        {"name": "models/veo-3.1-generate-preview", "displayName": "Veo 3.1"},
    ]}
    rows3 = ms._parse_model_list(native, base_url="https://generativelanguage.googleapis.com/v1beta")
    m3 = {r["model_id"]: r for r in rows3}
    assert m3["gemini-3.1-pro-preview"]["model_type"] == "chat"
    assert m3["gemini-3.1-pro-preview"]["model_name"] == "Gemini 3.1 Pro"
    assert m3["gemini-3.1-flash-image"]["model_type"] == "image"
    assert m3["gemini-3.1-flash-image"]["api_format"] == "gemini_image"
    assert m3["veo-3.1-generate-preview"]["model_type"] == "video"
    assert m3["veo-3.1-generate-preview"]["api_format"] == "veo"


def test_gemini_image_size_mapping():
    from services.media_adapters import _gemini_image_size as gs
    assert gs("gemini-3.1-flash-image", "512x512") == "512"
    assert gs("gemini-3.1-flash-image", "1024x1024") == "1K"
    assert gs("gemini-3.1-flash-image", "1920x1080") == "2K"
    assert gs("gemini-3.1-flash-image", "4096x4096") == "4K"
    assert gs("gemini-3-pro-image", "512x512") == "1K"
    assert gs("gemini-2.5-flash-image", "1920x1080") is None


def test_gemini_image_payload_and_remote_reference(monkeypatch):
    from services import media_adapters as ma
    seen = []

    def handler(req: httpx.Request):
        seen.append((str(req.url), dict(req.headers), req.content))
        u = str(req.url)
        if "/ref.png" in u:
            return httpx.Response(200, content=b"PNGDATA", headers={"content-type": "image/png"})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"inlineData": {"data": "QUJD"}}]}}]})

    H = {"Authorization": "Bearer k", "Content-Type": "application/json"}
    # Gemini 3 图像：附带 imageSize
    d = _run(ma.generate_image(
        "gemini_image", _mock_client(handler),
        "https://generativelanguage.googleapis.com/v1beta", "", H,
        {"model": "gemini-3.1-flash-image", "prompt": "cat", "size": "1920x1080"}, ""))
    assert d["data"] == [{"b64_json": "QUJD"}]
    url, headers, raw = seen[-1]
    assert url.endswith("/v1beta/models/gemini-3.1-flash-image:generateContent")
    assert "x-goog-api-key" in headers and "authorization" not in {k.lower() for k in headers}
    cfg = json.loads(raw)["generationConfig"]
    assert cfg["imageConfig"]["aspectRatio"] == "16:9"
    assert cfg["imageConfig"]["imageSize"] == "2K"

    # 旧版 2.5 图像：不传 imageSize（兼容旧模型）
    _run(ma.generate_image(
        "gemini_image", _mock_client(handler),
        "https://generativelanguage.googleapis.com/v1beta", "", H,
        {"model": "gemini-2.5-flash-image", "prompt": "cat", "size": "1920x1080"}, ""))
    cfg2 = json.loads(seen[-1][2])["generationConfig"]
    assert "imageSize" not in cfg2["imageConfig"]

    # 公网参考图：安全下载后以 inline_data 传输
    monkeypatch.setattr("routers.proxy_common._validate_and_pin_public_http_url",
                        lambda u: (u, "93.184.216.34"))
    _run(ma.generate_image(
        "gemini_image", _mock_client(handler),
        "https://generativelanguage.googleapis.com/v1beta", "", H,
        {"model": "gemini-3.1-flash-image", "prompt": "edit", "size": "1024x1024",
         "image_url": "https://img.example.com/ref.png"}, ""))
    parts = json.loads(seen[-1][2])["contents"][0]["parts"]
    inline = next(p["inline_data"] for p in parts if isinstance(p, dict) and "inline_data" in p)
    assert inline["mime_type"] == "image/png"
    assert base64.b64decode(inline["data"]) == b"PNGDATA"


def test_veo_request_parameters():
    from services import media_adapters as ma
    seen = []

    def handler(req: httpx.Request):
        seen.append((str(req.url), dict(req.headers), req.content))
        return httpx.Response(200, json={"name": "models/veo-3.1/operations/op1"})

    H = {"Authorization": "Bearer k"}
    body = {"model": "veo-3.1-generate-preview", "prompt": "cat",
            "aspect_ratio": "9:16", "duration": 5, "resolution": "1080p",
            "negative_prompt": "blur", "image": "data:image/png;base64,QUJD"}
    r = _run(ma.create_video("veo", _mock_client(handler),
                             "https://generativelanguage.googleapis.com", H, body))
    assert r["task_id"]
    url, headers, raw = seen[-1]
    assert url.endswith("/v1beta/models/veo-3.1-generate-preview:predictLongRunning")
    assert "x-goog-api-key" in headers and "authorization" not in {k.lower() for k in headers}
    payload = json.loads(raw)
    inst = payload["instances"][0]
    assert inst["prompt"] == "cat"
    assert inst["image"] == {"bytesBase64Encoded": "QUJD", "mimeType": "image/png"}
    params = payload["parameters"]
    assert params["aspectRatio"] == "9:16"
    assert params["resolution"] == "1080p"
    assert params["durationSeconds"] == 8, "1080p 必须 8 秒"
    assert params["generateAudio"] is True
    assert params["negativePrompt"] == "blur"

    # 720p + 6 秒
    body2 = {"model": "veo-2.0-generate-001", "prompt": "cat",
             "aspect_ratio": "16:9", "duration": 6, "resolution": "720p"}
    _run(ma.create_video("veo", _mock_client(handler),
                         "https://generativelanguage.googleapis.com", H, body2))
    p2 = json.loads(seen[-1][2])["parameters"]
    assert p2["aspectRatio"] == "16:9" and p2["resolution"] == "720p"
    assert p2["durationSeconds"] == 6 and "generateAudio" not in p2


def test_gemini_ui_and_docs_updated():
    project = BACKEND.parent
    appjs = (project / "frontend/app.js").read_text(encoding="utf-8")
    assert "generativelanguage.googleapis.com/v1beta/openai" in appjs
    assert "gemini-3.5-flash" in appjs and "Nano Banana 2" in appjs
    assert "veo: [4, 6, 8]" in appjs
    assert "gemini-3.5-flash" in (project / "README.md").read_text(encoding="utf-8")
    doc = (project / "docs/WINDOWS_DEPLOY.md").read_text(encoding="utf-8")
    assert "generativelanguage.googleapis.com/v1beta/openai" in doc
    assert "gemini-3.1-flash-image" in doc and "veo-3.1-generate-preview" in doc
