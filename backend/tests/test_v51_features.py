"""V5.1 功能批回归测试。

覆盖：
  A. start.bat：密钥预检在 venv 创建之后（直接运行报「系统找不到指定的路径」修复）
  B. 第三方中转站兼容：客户端标识头 / 附加头校验 / Anthropic 双鉴权 / 403 网关诊断
  C. /v1/messages、/v1/responses 透传：usage 解析、Claude Code system 注入
  D. 媒体适配器：各生图/视频协议的请求翻译与结果归一化（MockTransport 模拟上游）
  E. 集成（需 MongoDB）：单机登录冲突 409 → 老师重置登录 → 旧令牌失效；心跳；
     重置 AI 次数；考勤单日/导出/清除；透传端点协议不匹配提示

执行：cd backend && python -m pytest tests/test_v51_features.py -q
"""
import asyncio
import json
import pathlib
import sys
import time

import httpx
import pytest

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))


# ── A. start.bat ─────────────────────────────────────────────────────────

def test_start_bat_order_and_ascii():
    raw = (PROJECT / "start.bat").read_bytes()
    assert all(b < 128 for b in raw), "start.bat 必须为纯 ASCII（GBK/UTF-8 代码页一致解析）"
    txt = raw.decode("ascii")
    i_venv = txt.index('python -m venv "%~dp0venv"')
    i_env = txt.index('copy /y "%~dp0backend\\.env.example" "%~dp0deploy\\.env"')
    i_secret = txt.index("ensure_env_secrets.py")
    assert i_venv < i_env < i_secret, "密钥预检必须在 venv 创建与 .env 生成之后"
    # 旧版断行注释（缺 REM 被当命令执行）不得残留
    for line in txt.splitlines():
        s = line.strip()
        assert not s.startswith("PIP_INDEX_URL "), f"疑似未加 REM 的注释行：{s}"


# ── B. 中转站兼容 ───────────────────────────────────────────────────────

def test_parse_extra_headers():
    from utils import parse_extra_headers
    assert parse_extra_headers('{"User-Agent": "x", "X-A": 1}') == {"User-Agent": "x", "X-A": "1"}
    assert parse_extra_headers(None) == {}
    for bad in ('{"Host": "a"}', '[1]', '{"bad name": "1"}', '{"X": "a\\nb"}', "not json"):
        with pytest.raises(ValueError):
            parse_extra_headers(bad)


def test_resolve_headers_profiles_and_dual_auth():
    import time as _time
    from routers import proxy_common as pc
    # V5.3 迭代：预填前保存原缓存并在 finally 恢复——原实现不清理，
    # 后续用例会命中伪造 DNS 缓存
    _dns_backup = dict(pc._UPSTREAM_DNS_CACHE)
    try:
        _do_resolve_headers_profiles_and_dual_auth()
    finally:
        pc._UPSTREAM_DNS_CACHE.clear()
        pc._UPSTREAM_DNS_CACHE.update(_dns_backup)


def _do_resolve_headers_profiles_and_dual_auth():
    import time as _time
    from routers import proxy_common as pc
    # 预填 DNS 缓存，避免单测做真实解析（境外域名在本机可能超时/不可达）
    for host, ip in (("api.justwoker.icu", "1.2.3.4"), ("api.anthropic.com", "104.18.7.50"),
                     ("relay.example.com", "93.184.216.34")):
        pc._UPSTREAM_DNS_CACHE[host] = (_time.monotonic(), [ip])
    from routers.proxy_common import _resolve_upstream_url
    url, h = _resolve_upstream_url({"model_type": "chat", "api_format": "anthropic",
                                    "api_url": "https://api.justwoker.icu/", "api_key": "sk-test",
                                    "client_profile": "claude_code", "model_id": "claude-opus-4-8"})
    assert url == "https://api.justwoker.icu/v1/messages"
    assert h["x-api-key"] == "sk-test" and h["Authorization"] == "Bearer sk-test", "非官方域名须双发鉴权头"
    assert h["User-Agent"].startswith("claude-cli/") and h["x-app"] == "cli"
    url, h = _resolve_upstream_url({"model_type": "chat", "api_format": "anthropic",
                                    "api_url": "https://api.anthropic.com", "api_key": "sk-test"})
    assert "Authorization" not in h, "官方域名只发 x-api-key"
    url, h = _resolve_upstream_url({"model_type": "chat", "api_format": "openai",
                                    "api_url": "https://relay.example.com/v1", "api_key": "k",
                                    "client_profile": "codex", "extra_headers": {"X-Test": "1"}})
    assert url.endswith("/v1/chat/completions") and h["originator"] == "codex_cli_rs" and h["X-Test"] == "1"


def test_forbidden_hint_detects_gateway():
    from routers.proxy_chat import _forbidden_hint
    msg = _forbidden_hint("<!DOCTYPE html><title>Attention Required! | Cloudflare</title>", "openai")
    assert "Anthropic" in msg and "连通性测试" in msg
    assert _forbidden_hint('{"error":{"message":"no perm"}}', "openai") == "上游 API 权限不足，请联系老师检查配置"


def test_model_body_validation():
    from fastapi import HTTPException
    from routers.admin_models import _validate_model_body
    from schemas import ModelIn
    ok = ModelIn(model_id=" m1 ", model_name="m", provider="p", model_type="video", api_format="kling",
                 client_profile="Codex", extra_headers='{"X-A":"1"}')
    _validate_model_body(ok)
    assert ok.client_profile == "codex" and ok.extra_headers == {"X-A": "1"} and ok.model_id == "m1"
    for kw in ({"api_format": "nope"}, {"client_profile": "evil"}, {"extra_headers": '{"Host":"x"}'}):
        b = ModelIn(**{"model_id": "m", "model_name": "m", "provider": "p", "model_type": "chat", **kw})
        with pytest.raises(HTTPException):
            _validate_model_body(b)


# ── C. 透传 ─────────────────────────────────────────────────────────────

def test_usage_tracker_anthropic_and_responses():
    from routers.proxy_passthrough import _UsageTracker
    t = _UsageTracker("messages")
    sse = (b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":161,"output_tokens":1}}}\n\n'
           b'data: {"type":"content_block_delta","delta":{"text":"o"}}\n\ndata: {"type":"content_block_delta","delta":{"text":"k"}}\n\n'
           b'data: {"type":"message_delta","usage":{"input_tokens":6639,"output_tokens":2}}\n\n')
    for i in range(0, len(sse), 7):  # 任意切块（跨 chunk 行拼接）
        t.feed(sse[i:i + 7])
    assert (t.input_tokens, t.output_tokens, t.text) == (6639, 2, "ok")
    r = _UsageTracker("responses")
    r.feed(b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
           b'data: {"type":"response.completed","response":{"usage":{"input_tokens":5,"output_tokens":3}}}\n\n')
    assert (r.input_tokens, r.output_tokens, r.text) == (5, 3, "hi")


def test_inject_claude_code_system():
    from routers.proxy_passthrough import _inject_claude_code_system, _prepare_messages_body
    from utils import CLAUDE_CODE_SYSTEM_PREFIX
    b = {"system": "be nice"}
    _inject_claude_code_system(b)
    assert b["system"][0]["text"] == CLAUDE_CODE_SYSTEM_PREFIX and b["system"][1]["text"] == "be nice"
    _inject_claude_code_system(b)
    assert len(b["system"]) == 2, "幂等：已含声明时不重复注入"
    b2 = {}
    _inject_claude_code_system(b2)
    assert b2["system"] == [{"type": "text", "text": CLAUDE_CODE_SYSTEM_PREFIX}]
    # Anthropic max_tokens 必填：缺失时补模型配置值 / 8192 兜底
    assert _prepare_messages_body({}, {"max_tokens": 4096}, "")["max_tokens"] == 4096
    assert _prepare_messages_body({}, {"max_tokens": None}, "")["max_tokens"] == 8192
    assert _prepare_messages_body({"max_tokens": 10}, {"max_tokens": 4096}, "")["max_tokens"] == 10


def test_passthrough_routes_registered():
    from main import app
    src = (BACKEND / "routers" / "proxy.py").read_text(encoding="utf-8")
    assert "_passthrough_router" in src
    from routers import proxy_passthrough as pp
    rp = {r.path for r in pp.router.routes}
    assert {"/messages", "/messages/count_tokens", "/responses"} <= rp
    # FastAPI 0.139 起 include_router 惰性展开，openapi paths 才是稳定视图
    endpoints = list(app.openapi().get("paths", {}).keys())
    assert "/admin/attendance/sessions" in endpoints
    assert "/admin/attendance/sessions/export" in endpoints
    assert "/v1/messages" in endpoints and "/v1/responses" in endpoints
    assert "/v1/videos/content" in endpoints
    assert "/admin/students/reset-quota" in endpoints and "/admin/students/reset-login" in endpoints
    assert "/admin/content-filter" in endpoints and "/admin/content-filter/upload" in endpoints


# ── D. 媒体适配器 ───────────────────────────────────────────────────────

def _mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_image_adapters():
    from services import media_adapters as ma
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, str(req.url), dict(req.headers), req.content))
        u = str(req.url)
        if "image-synthesis" in u:
            return httpx.Response(200, json={"output": {"task_id": "t1"}})
        if "/api/v1/tasks/t1" in u:
            return httpx.Response(200, json={"output": {"task_status": "SUCCEEDED", "results": [{"url": "https://o/1.png"}]}})
        if ":generateContent" in u:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"inlineData": {"data": "QUJD"}}]}}]})
        if "/api/v3/images/generations" in u:
            return httpx.Response(200, json={"data": [{"url": "https://s/1.png"}]})
        if u.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "![img](data:image/png;base64,WFla)"}}]})
        return httpx.Response(404)

    H = {"Authorization": "Bearer k", "Content-Type": "application/json"}
    orig_sleep = ma.asyncio.sleep
    ma.asyncio.sleep = lambda *_a, **_k: orig_sleep(0)
    try:
        c = _mock_client(handler)
        d = _run(ma.generate_image("qwen_image", c, "https://dashscope.aliyuncs.com/compatible-mode/v1", "", H,
                                   {"model": "qwen-image", "prompt": "猫", "size": "1792x1024"}, ""))
        assert d["data"] == [{"url": "https://o/1.png"}]
        body = json.loads(seen[0][3])
        assert seen[0][1].startswith("https://dashscope.aliyuncs.com/api/v1/services/aigc/text2image")
        assert body["parameters"]["size"] == "1664*928" and seen[0][2]["x-dashscope-async"] == "enable"

        seen.clear()
        d = _run(ma.generate_image("gemini_image", _mock_client(handler), "https://generativelanguage.googleapis.com/v1beta",
                                   "", H, {"model": "gemini-2.5-flash-image", "prompt": "cat"}, ""))
        assert d["data"] == [{"b64_json": "QUJD"}]
        assert "authorization" not in seen[0][2] and seen[0][2]["x-goog-api-key"] == "k", "Google 官方只发 x-goog-api-key"

        seen.clear()
        d = _run(ma.generate_image("seedream", _mock_client(handler), "https://ark.cn-beijing.volces.com/api/v3", "", H,
                                   {"model": "doubao-seedream-4-0", "prompt": "cat", "size": "1024x768"}, ""))
        assert d["data"] == [{"url": "https://s/1.png"}]
        sb = json.loads(seen[0][3])
        assert sb["watermark"] is False and sb["size"] == "1K", "Seedream 按最大边归档（1024 → 1K）"
        d = _run(ma.generate_image("seedream", _mock_client(handler), "https://ark.cn-beijing.volces.com/api/v3", "", H,
                                   {"model": "doubao-seedream-4-0", "prompt": "cat", "size": "1920x1080"}, ""))
        sb = json.loads(seen[-1][3])
        assert sb["size"] == "2K" and sb["watermark"] is False

        d = _run(ma.generate_image("chat_image", _mock_client(handler), "https://r", "", H,
                                   {"model": "gemini-2.5-flash-image-preview", "prompt": "cat"}, "https://r/v1/chat/completions"))
        assert d["data"] == [{"b64_json": "WFla"}]
    finally:
        ma.asyncio.sleep = orig_sleep
    assert ma._gpt_image_size("1792x1024") == "1536x1024"
    assert ma.infer_media_format("doubao-seedance-1-0-pro", "video") == "seedance"
    assert ma.infer_media_format("kling-v2-1", "video") == "kling"
    assert ma.infer_media_format("sora-2", "video") == "openai_video"


def test_video_adapters():
    from services import media_adapters as ma
    calls = []

    def handler(req: httpx.Request):
        u = str(req.url)
        calls.append((req.method, u, req.content))
        if u.endswith("/v1/videos") and req.method == "POST":
            return httpx.Response(200, json={"id": "video_1", "status": "queued"})
        if u.endswith("/v1/videos/video_1"):
            return httpx.Response(200, json={"id": "video_1", "status": "completed", "progress": 100})
        if "/v1/videos/text2video" in u and req.method == "POST":
            return httpx.Response(200, json={"data": {"task_id": "k1"}})
        if u.endswith("/v1/videos/text2video/k1"):
            return httpx.Response(200, json={"data": {"task_status": "succeed", "task_result": {"videos": [{"url": "https://k/v.mp4"}]}}})
        if u.endswith("/api/v3/contents/generations/tasks") and req.method == "POST":
            return httpx.Response(200, json={"id": "cgt-1"})
        if u.endswith("/api/v3/contents/generations/tasks/cgt-1"):
            return httpx.Response(200, json={"status": "failed", "error": {"message": "审核不通过"}})
        if "video-synthesis" in u:
            return httpx.Response(200, json={"output": {"task_id": "w1"}})
        if u.endswith("/api/v1/tasks/w1"):
            return httpx.Response(200, json={"output": {"task_status": "RUNNING"}})
        if u.endswith("/v1/video_generation"):
            return httpx.Response(200, json={"task_id": "m1", "base_resp": {"status_code": 0}})
        if "query/video_generation" in u:
            return httpx.Response(200, json={"status": "Success", "file_id": "f1"})
        if "files/retrieve" in u:
            return httpx.Response(200, json={"file": {"download_url": "https://m/v.mp4"}})
        if ":predictLongRunning" in u:
            return httpx.Response(200, json={"name": "models/veo-3/operations/op1"})
        if "operations/op1" in u:
            return httpx.Response(200, json={"done": True, "response": {"generateVideoResponse": {
                "generatedSamples": [{"video": {"uri": "https://g/files/x:download"}}]}}})
        return httpx.Response(404, json={"error": {"message": "nf"}})

    H = {"Authorization": "Bearer k"}
    body = {"model": "m", "prompt": "cat", "aspect_ratio": "16:9", "duration": 8, "resolution": "720p"}

    r = _run(ma.create_video("openai_video", _mock_client(handler), "https://api.openai.com/v1", H, body))
    assert r["task_id"] == "video_1"
    assert json.loads(calls[-1][2])["seconds"] == "8"
    p = _run(ma.poll_video("openai_video", _mock_client(handler), "https://api.openai.com/v1", H, "video_1", "sora-2"))
    assert p["status"] == "completed" and p["content_uri"].endswith("/v1/videos/video_1/content")

    r = _run(ma.create_video("kling", _mock_client(handler), "https://api.klingai.com", H, body))
    assert r["task_id"] == "t2v:k1"
    p = _run(ma.poll_video("kling", _mock_client(handler), "https://api.klingai.com", H, r["task_id"], "kling"))
    assert p["status"] == "completed" and p["video_url"] == "https://k/v.mp4"

    r = _run(ma.create_video("seedance", _mock_client(handler), "https://ark.cn-beijing.volces.com/api/v3", H, body))
    assert "--ratio 16:9" in json.loads(calls[-1][2])["content"][0]["text"]
    p = _run(ma.poll_video("seedance", _mock_client(handler), "https://ark.cn-beijing.volces.com/api/v3", H, r["task_id"], "s"))
    assert p["status"] == "failed" and "审核" in p["error"]

    r = _run(ma.create_video("wan_video", _mock_client(handler), "https://dashscope.aliyuncs.com", H, body))
    p = _run(ma.poll_video("wan_video", _mock_client(handler), "https://dashscope.aliyuncs.com", H, r["task_id"], "wan"))
    assert p["status"] == "processing"

    r = _run(ma.create_video("minimax_video", _mock_client(handler), "https://api.minimaxi.com/v1", H, body))
    p = _run(ma.poll_video("minimax_video", _mock_client(handler), "https://api.minimaxi.com/v1", H, r["task_id"], "h"))
    assert p["video_url"] == "https://m/v.mp4"

    r = _run(ma.create_video("veo", _mock_client(handler), "https://generativelanguage.googleapis.com", H, body))
    assert r["task_id"].startswith("b64_") and "/" not in r["task_id"], "含斜杠的操作名须编码为 URL 安全 task_id"
    assert ma.decode_task(r["task_id"]) == "models/veo-3/operations/op1"
    p = _run(ma.poll_video("veo", _mock_client(handler), "https://generativelanguage.googleapis.com", H, r["task_id"], "veo"))
    assert p["status"] == "completed" and p["content_uri"].startswith("https://g/files/")


# ── D2. 沙箱前置代码清理段健壮性（V5.1 修复回归）────────────────────────

def test_sandbox_preamble_purge_is_fault_tolerant():
    """matplotlib 未安装时，原 `del _mpl, _plt, ...` 抛 NameError 使清理段中断，
    学生代码在此前即崩溃（stdout 为空 + 晦涩 traceback）——「代码运行」整体失效。
    修复为 globals().pop(name, None) 逐名安全删除：缺失名称静默跳过。"""
    src = (BACKEND / "utils_sandbox.py").read_text(encoding="utf-8")
    assert "_sandbox_purge_names" in src and "globals().pop(_n, None)" in src
    assert '"del _mpl, _plt' not in src, "不得残留无条件 del（缺 matplotlib 即 NameError）"
    # 功能回归：正常执行可用（本机 matplotlib 装/未装均可，验证清理段不炸）
    from utils_sandbox import run_code_isolated
    r = run_code_isolated("print('purge-ok-51')", timeout=20)
    assert "purge-ok-51" in r["stdout"], r["stderr"][:300]
    assert r["returncode"] == 0
    # 清理语义不降级：防护名称（如 _sandbox_import）仍不可经 __main__ 取回
    r2 = run_code_isolated(
        "import __main__ as m\n"
        "print('LEAK' if any(hasattr(m, n) for n in ('_sandbox_import','_sandbox_open','_SANDBOX_DENY')) else 'CLEAN')",
        timeout=20)
    assert "CLEAN" in r2["stdout"], r2["stdout"][:300] + r2["stderr"][:300]


# ── E. 集成（需 MongoDB）───────────────────────────────────────────────

def _mongodb_available() -> bool:
    try:
        from database import get_client
        get_client().admin.command("ping")
        return True
    except Exception:
        return False


def test_session_attendance_quota_flow():
    if not _mongodb_available():
        pytest.skip("MongoDB 不可用")
    from fastapi.testclient import TestClient
    from bson import ObjectId
    from auth import hash_password
    from main import app
    from database import get_db
    db = get_db()
    ts = int(time.time())
    username, password = f"v51_adm_{ts}", "v51-pass-1234567"
    db["admins"].insert_one({"username": username, "password_hash": hash_password(password), "token_version": 0})
    cid = None
    try:
        with TestClient(app) as c:
            H = {"Authorization": "Bearer " + c.post("/admin/login", json={"username": username, "password": password}).json()["token"]}
            cid = c.post("/admin/classes", json={"class_name": f"V51测试班{ts}"}, headers=H).json()["id"]
            codes = c.post("/admin/students/generate-codes", json={"class_id": cid, "student_count": 2}, headers=H).json()["codes"]
            stus = list(db["students"].find({"class_id": ObjectId(cid)}))
            db["students"].update_many({"class_id": ObjectId(cid)}, {"$unset": {"is_placeholder": ""}})
            s0 = next(s for s in stus if s["invite_code"] == codes[0])

            login = lambda dev: c.post("/student/login", json={"student_id": s0["student_id"], "invite_code": codes[0], "device_id": dev})
            r1 = login("device-AAAA1111")
            assert r1.status_code == 200, r1.text
            tok1 = r1.json()["token"]
            assert c.post("/student/heartbeat", headers={"Authorization": f"Bearer {tok1}"}).status_code == 200
            r2 = login("device-BBBB2222")
            assert r2.status_code == 409 and "其他机器" in r2.json()["detail"], "另一台机器登录须被拒绝并提示"
            assert login("device-AAAA1111").status_code == 200, "同一台机器可重复登录"

            lst = c.get(f"/admin/students?class_id={cid}", headers=H).json()["items"]
            me = next(x for x in lst if x["id"] == str(s0["_id"]))
            assert me["online"] is True and me["login_ip"]

            assert c.post("/admin/students/reset-login", json={"student_ids": [str(s0["_id"])]}, headers=H).json()["reset"] == 1
            assert c.get("/student/profile", headers={"Authorization": f"Bearer {tok1}"}).status_code == 401, "重置后旧令牌失效"
            r3 = login("device-BBBB2222")
            assert r3.status_code == 200, "重置登录后可换机登录"
            tok3 = r3.json()["token"]
            assert c.post("/student/logout", headers={"Authorization": f"Bearer {tok3}"}).status_code == 200
            assert db["students"].find_one({"_id": s0["_id"]}).get("session") is None, "退出释放会话"

            # 重置 AI 次数
            hk = time.strftime("%Y%m%d%H")
            db["rate_limits"].insert_one({"student_id": str(s0["_id"]), "hour_key": hk, "kind": "proxy", "hourly_count": 99})
            db["rate_limits"].insert_one({"student_id": str(s0["_id"]), "minute_key": "x", "kind": "sandbox", "count": 3})
            r = c.post("/admin/students/reset-quota", json={"class_id": cid}, headers=H).json()
            assert r["reset"] >= 1 and r["students"] == 2
            assert db["rate_limits"].count_documents({"student_id": str(s0["_id"]), "kind": "proxy"}) == 0
            assert db["rate_limits"].count_documents({"student_id": str(s0["_id"]), "kind": "sandbox"}) == 1, "沙箱计数不受影响"
            db["rate_limits"].delete_many({"student_id": str(s0["_id"])})

            # 只有显式开启的轮次才统计考勤。
            sid = c.post('/admin/attendance/sessions', headers=H,
                         json={'class_id': cid, 'duration_minutes': 5}).json()['session']['id']
            assert login('device-BBBB2222').status_code == 200
            c.post(f'/admin/attendance/sessions/{sid}/end', headers=H)
            day = c.get(f'/admin/attendance/sessions/{sid}', headers=H).json()
            assert day['summary'] == {'total': 2, 'present': 1, 'absent': 1, 'pending': 0}
            x = c.get(f'/admin/attendance/sessions/export?session_id={sid}', headers=H)
            assert x.status_code == 200 and x.content[:2] == b'PK'
            from openpyxl import load_workbook
            import io
            ws = load_workbook(io.BytesIO(x.content))['考勤明细']
            assert ws.max_row == 3
            assert ws.cell(1, 14).value == '机器名'
            logs = c.get(f"/admin/attendance/logins?class_id={cid}", headers=H).json()
            assert logs["total"] >= 3
            assert c.post("/admin/attendance/clear", json={}, headers=H).status_code == 400, "无条件清除须显式 all=true"
            assert c.post("/admin/attendance/clear", json={"class_id": cid}, headers=H).json()["deleted_sessions"] == 1
    finally:
        db["admins"].delete_many({"username": username})
        if cid:
            oid = ObjectId(cid)
            sids = [s["_id"] for s in db["students"].find({"class_id": oid})]
            db["students"].delete_many({"class_id": oid})
            db["virtual_keys"].delete_many({"student_id": {"$in": sids}})
            db["login_records"].delete_many({"class_id": oid})
            db["attendance_records"].delete_many({"class_id": oid})
            db["attendance_sessions"].delete_many({"class_id": oid})
            db["classes"].delete_one({"_id": oid})


def test_attendance_export_row_guard(monkeypatch):
    """导出行数保护：全校 × 长区间超限时 400 提示缩小范围（防百万行 OOM）。"""
    if not _mongodb_available():
        pytest.skip("MongoDB 不可用")
    from fastapi.testclient import TestClient
    from bson import ObjectId
    from auth import hash_password
    from main import app
    from database import get_db
    from routers import admin_attendance as aa
    db = get_db()
    ts = int(time.time())
    username, password = f"v51g_adm_{ts}", "v51g-pass-1234567"
    db["admins"].insert_one({"username": username, "password_hash": hash_password(password), "token_version": 0})
    cid = db["classes"].insert_one({"class_name": f"V51行数班{ts}", "is_active": True}).inserted_id
    db["students"].insert_one({"class_id": cid, "student_id": f"v51g{ts}", "name": "g",
                               "invite_code": f"INV-V51G-{ts}", "is_active": True})
    monkeypatch.setattr(aa, "_MAX_EXPORT_ROWS", 0)  # 使守护在任意规模即触发
    try:
        with TestClient(app) as c:
            H = {"Authorization": "Bearer " + c.post(
                "/admin/login", json={"username": username, "password": password}).json()["token"]}
            sid = c.post('/admin/attendance/sessions', headers=H,
                         json={'class_id': str(cid), 'duration_minutes': 5}).json()['session']['id']
            r = c.get(f"/admin/attendance/sessions/export?session_id={sid}", headers=H)
            assert r.status_code == 400 and "导出规模过大" in r.json()["detail"]
            r = c.get(f"/admin/attendance/sessions/export?class_id={cid}&start=2026-01-01&end=2026-06-01", headers=H)
            assert r.status_code == 400 and "93" in r.json()["detail"], "区间上限校验"
    finally:
        db["admins"].delete_many({"username": username})
        db["students"].delete_many({"class_id": cid})
        db["login_records"].delete_many({"class_id": cid})
        db["attendance_records"].delete_many({"class_id": cid})
        db["attendance_sessions"].delete_many({"class_id": cid})
        db["classes"].delete_one({"_id": cid})


def test_passthrough_format_mismatch():
    if not _mongodb_available():
        pytest.skip("MongoDB 不可用")
    from fastapi.testclient import TestClient
    from bson import ObjectId
    from main import app
    from database import get_db
    from cache import model_cache
    db = get_db()
    ts = int(time.time())
    cls = db["classes"].insert_one({"class_name": f"V51透传班{ts}", "is_active": True}).inserted_id
    sid = db["students"].insert_one({"class_id": cls, "student_id": f"v51pt{ts}", "name": "t",
                                     "invite_code": f"INV-V51PT-{ts}", "is_active": True}).inserted_id
    key = f"sk-ant-v51test{ts}"
    db["virtual_keys"].insert_one({"student_id": sid, "api_key": key, "is_active": True, "kind": "default"})
    mid = f"v51-openai-model-{ts}"
    db["model_configs"].insert_one({"model_id": mid, "model_name": mid, "model_type": "chat",
                                    "api_format": "openai", "is_active": True})
    model_cache.invalidate()
    try:
        with TestClient(app) as c:
            r = c.post("/v1/messages", headers={"x-api-key": key},
                       json={"model": mid, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 400 and r.json()["type"] == "error" and "Anthropic" in r.json()["error"]["message"]
            r = c.post("/v1/messages/count_tokens", headers={"x-api-key": key},
                       json={"model": mid, "messages": [{"role": "user", "content": "hello world"}]})
            assert r.status_code == 200 and r.json()["input_tokens"] > 0
            r = c.post("/v1/messages", headers={"x-api-key": "sk-ant-wrong"}, json={"model": mid})
            assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"
    finally:
        db["model_configs"].delete_one({"model_id": mid})
        db["virtual_keys"].delete_one({"api_key": key})
        db["students"].delete_one({"_id": sid})
        db["classes"].delete_one({"_id": cls})
        db["rate_limits"].delete_many({"student_id": str(sid)})
        db["conversation_logs"].delete_many({"student_id": str(sid)})
        model_cache.invalidate()
