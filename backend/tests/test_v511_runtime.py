"""V5.1.1 运行行为回归：使用临时文件与受控上游，不触碰生产数据或付费 API。"""
import asyncio
import io
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, UploadFile
from starlette.requests import Request


def test_model_enabled_state_roundtrip():
    from routers.admin_models import _to_out
    assert _to_out({"is_active": True})["is_active"] is True
    assert _to_out({"is_active": False})["is_active"] is False


@pytest.mark.parametrize("fail", [False, True])
def test_audit_write_runs_off_event_loop(fail):
    from routers.proxy_common import _log_usage_and_conversation
    main_thread = threading.get_ident()
    calls = []
    class Collection:
        def insert_one(self, document):
            calls.append((threading.get_ident(), document))
            if fail:
                raise RuntimeError("模拟数据库故障")
    db = {"usage_logs": Collection(), "conversation_logs": Collection()}
    asyncio.run(_log_usage_and_conversation(db, "s", "学生", "c", "班", "k", "127.0.0.1",
                                           "model", [{"role": "user", "content": "问"}], "答", 2, 3))
    assert len(calls) == 2
    assert all(tid != main_thread for tid, _ in calls)
    assert calls[1][1]["response_content"] == "答"


@pytest.mark.parametrize("old_size,new_size,ok", [(0, 800000, True), (800000, 900000, True), (0, 1100000, False)])
def test_upload_counts_staging_only_once(monkeypatch, tmp_path, old_size, new_size, ok):
    from routers import student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path)
    monkeypatch.setattr(sw, "_get_workspace_enabled", lambda _: True)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda _: True)
    monkeypatch.setattr(sw, "_get_quota_mb", lambda _: 1)
    root = tmp_path / "test-student"
    root.mkdir()
    if old_size:
        (root / "file.txt").write_bytes(b"a" * old_size)
    upload = UploadFile(filename="file.txt", file=io.BytesIO(b"b" * new_size))
    async def exercise():
        try:
            if ok:
                result = await sw.upload_file(upload, s={"id": "test-student"})
                assert result["ok"]
            else:
                with pytest.raises(HTTPException, match="空间不足"):
                    await sw.upload_file(upload, s={"id": "test-student"})
        finally:
            await upload.close()
    asyncio.run(exercise())
    assert not list(root.glob("*.part"))
    if ok:
        assert (root / "file.txt").stat().st_size == new_size
    else:
        assert not (root / "file.txt").exists()


def test_filter_cache_cannot_bypass_unavailable_dictionary(monkeypatch):
    from services import content_filter as cf
    monkeypatch.setattr(cf, "_check_dict_version", lambda: None)
    monkeypatch.setattr(cf, "_load_dict", lambda: None)
    monkeypatch.setattr(cf, "_compiled", {"chat": {}})
    monkeypatch.setattr(cf, "_dict_available", True)
    monkeypatch.setattr(cf, "check_text", lambda *a: cf.FilterResult())
    monkeypatch.setattr(cf, "_clean_cache", {})
    assert cf.check_texts_cached(["test cached"]) is None
    monkeypatch.setattr(cf, "_dict_available", False)
    assert cf.check_texts_cached(["test cached"]).blocked
    assert cf.check_texts_cached([]).blocked


@pytest.mark.parametrize("initial,redirect,expect_key", [
    ("https://relay.example/file", "https://cdn.example/file", [True, False]),
    ("https://attacker.example/file", None, [False]),
    ("http://relay.example/file", None, [False]),
])
def test_video_download_pins_dns_and_limits_key_scope(monkeypatch, initial, redirect, expect_key):
    from routers import proxy_media as pm
    seen, pins = [], []
    rec = {"content_uri": initial, "model_id": "video", "format": "openai_video"}
    async def auth(*a): return {"id": "s"}, {"id": "k"}
    async def model(*a): return {}
    async def rate(*a, **kw): assert kw["kind"] == "download"
    def pin(url):
        pins.append(url)
        return url, "93.184.216.34"
    monkeypatch.setattr(pm, "_auth_student", auth)
    monkeypatch.setattr(pm, "_check_model", model)
    monkeypatch.setattr(pm, "_check_rate_limit", rate)
    monkeypatch.setattr(pm, "_get_rate_config", lambda *a: 30)
    monkeypatch.setattr(pm, "_validate_and_pin_public_http_url", pin)
    monkeypatch.setattr(pm, "_resolve_upstream_url", lambda _: (
        "https://relay.example/v1/videos", {"Authorization": "Bearer PRIVATE", "x-api-key": "PRIVATE"}))
    def handler(req):
        seen.append(req)
        if redirect and len(seen) == 1:
            return httpx.Response(302, headers={"Location": redirect})
        return httpx.Response(200, content=b"video")
    async def exercise():
        sem = asyncio.Semaphore(1)
        async def get_sem(): return sem
        monkeypatch.setattr(pm, "_get_upstream_sem", get_sem)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(pm, "_get_shared_client", lambda *a: client)
            r = await pm.video_content(Request({"type": "http", "headers": []}), "task", "video",
                                       {"video_tasks": SimpleNamespace(find_one=lambda _: rec)})
            chunks = [chunk async for chunk in r.body_iterator]
            assert b"".join(chunks) == b"video"
            assert sem._value == 1
    asyncio.run(exercise())
    assert len(pins) == len(expect_key)
    for req, expected in zip(seen, expect_key):
        assert req.url.host == "93.184.216.34"
        assert ("authorization" in req.headers) is expected
        assert ("x-api-key" in req.headers) is expected


def test_video_download_rejects_loopback_before_connect(monkeypatch):
    from routers import proxy_media as pm
    async def auth(*a): return {"id": "s"}, {}
    async def model(*a): return {}
    async def rate(*a, **kw): return None
    monkeypatch.setattr(pm, "_auth_student", auth)
    monkeypatch.setattr(pm, "_check_model", model)
    monkeypatch.setattr(pm, "_check_rate_limit", rate)
    monkeypatch.setattr(pm, "_get_rate_config", lambda *a: 30)
    monkeypatch.setattr(pm, "_resolve_upstream_url", lambda _: ("https://relay.example/v1/videos", {}))
    async def exercise():
        sem = asyncio.Semaphore(1)
        async def get_sem(): return sem
        monkeypatch.setattr(pm, "_get_upstream_sem", get_sem)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail("不得建连"))) as client:
            monkeypatch.setattr(pm, "_get_shared_client", lambda *a: client)
            with pytest.raises(HTTPException) as e:
                await pm.video_content(Request({"type": "http", "headers": []}), "t", "v",
                    {"video_tasks": SimpleNamespace(find_one=lambda _: {"content_uri": "http://127.0.0.1/private"})})
            assert e.value.status_code == 400
            assert sem._value == 1
    asyncio.run(exercise())


def test_nonstream_chat_audits_real_response_with_usage(monkeypatch):
    from routers import proxy_chat as chat, proxy_common as common
    from services.content_filter import FilterResult
    records = []
    async def noop(*a, **k): return None
    async def auth(*a): return {"id": "s"}, {"id": "k"}
    async def model(*a): return {"api_format": "openai"}
    async def body(*a): return {"model": "m", "messages": [{"role": "user", "content": "hello"}]}
    async def response(*a):
        return httpx.Response(200, json={"choices": [{"message": {"content": "实际回复"}}],
                                        "usage": {"prompt_tokens": 10, "completion_tokens": 3}})
    async def audit(*a, **k): records.append(a)
    async def bucket(): return SimpleNamespace(acquire=noop, refund=noop)
    monkeypatch.setattr(chat, "_auth_student", auth)
    monkeypatch.setattr(chat, "_check_model", model)
    for name in ("_check_rate_limit", "_check_hourly_limit", "_check_daily_token_limit"):
        monkeypatch.setattr(chat, name, noop)
    monkeypatch.setattr(common, "_read_body_limited", body)
    monkeypatch.setattr(chat, "_get_rate_config", lambda key, default: 0 if key == "llm_cache_enabled" else default)
    monkeypatch.setattr(chat, "check_messages", lambda *a, **k: FilterResult())
    monkeypatch.setattr(chat, "_get_tpm_bucket", bucket)
    monkeypatch.setattr(chat, "_resolve_upstream_url", lambda _: ("https://relay.example/v1/chat/completions", {}))
    monkeypatch.setattr(chat, "_get_shared_client", lambda _: None)
    monkeypatch.setattr(chat, "_upstream_request_limited", response)
    monkeypatch.setattr(chat, "_log_usage_and_conversation", audit)
    async def exercise():
        async def student_sem(*a): return asyncio.Semaphore(1)
        async def upstream_sem():
            sem = asyncio.Semaphore(1)
            await sem.acquire()
            return sem
        monkeypatch.setattr(chat, "_get_student_sem", student_sem)
        monkeypatch.setattr(chat, "_fast_acquire_upstream", upstream_sem)
        r = await chat.chat_completions(Request({"type": "http", "headers": []}), {})
        assert r["choices"][0]["message"]["content"] == "实际回复"
    asyncio.run(exercise())
    assert records[0][9] == "实际回复"
    assert records[0][10:12] == (10, 3)


@pytest.mark.parametrize("kind,event", [("messages", "error"), ("responses", "response.failed")])
def test_passthrough_sse_error_cannot_leak_credentials(kind, event):
    import json
    from routers.proxy_passthrough import _UsageTracker, _safe_sse_chunks
    payload = json.dumps({"type": event, "error": {"message": "unknown-key-format-SECRET"},
                          "debug": {"Authorization": "Bearer SECRET"}}).encode()
    frame = b"event: error\r\ndata: " + payload + b"\r\n\r\n"
    class Stream:
        async def aiter_bytes(self):
            for i in range(0, len(frame), 3):
                yield frame[i:i + 3]
    async def exercise():
        tracker = _UsageTracker(kind)
        data = b"".join([x async for x in _safe_sse_chunks(Stream(), tracker, kind)])
        assert b"SECRET" not in data and b"debug" not in data
        assert b"data:" in data and tracker.failed
    asyncio.run(exercise())


def test_passthrough_preserves_success_sse_and_usage():
    from routers.proxy_passthrough import _UsageTracker, _safe_sse_chunks
    frame = (b'data: {"type":"message_start","message":{"usage":{"input_tokens":7}}}\n\n'
             b'data: {"type":"content_block_delta","delta":{"text":"ok"}}\n\n'
             b'data: {"type":"message_delta","usage":{"output_tokens":2}}\n\n'
             b'data: {"type":"message_stop"}\n\n')
    class Stream:
        async def aiter_bytes(self):
            for i in range(0, len(frame), 7):
                yield frame[i:i + 7]
    async def exercise():
        tracker = _UsageTracker("messages")
        data = b"".join([x async for x in _safe_sse_chunks(Stream(), tracker, "messages")])
        assert data == frame
        assert (tracker.input_tokens, tracker.output_tokens, tracker.text) == (7, 2, "ok")
        assert tracker.completed and not tracker.failed
    asyncio.run(exercise())


def test_passthrough_nonstream_error_drops_arbitrary_fields():
    from routers.proxy_passthrough import _redact_upstream_error_body
    import json
    raw = json.dumps({"message": "SECRET", "headers": {"key": "SECRET"}}).encode()
    safe = _redact_upstream_error_body(raw, "messages", 401)
    assert b"SECRET" not in safe and b"headers" not in safe
    assert json.loads(safe)["error"]["type"] == "authentication_error"


# ── 邀请码长度与登录校验一致性（V5.1.1 真机验收发现）────────────────────

@pytest.mark.parametrize("class_name", [
    "计科2101", "高一(3)班", "2026级计算机科学与技术专业1班",
    "Computer Science 2026 Class 1",          # 英文长名：修复前 36 字符
    "V511VERIFY-1759112345",                  # 字母+长数字：修复前 31 字符
    "信息技术应用与人工智能实验班2026",
    "A" * 100,                                 # 极端长名
    "实验班", "", "1",
])
def test_invite_code_always_accepted_by_login(class_name):
    """生成的邀请码必须能通过登录端点的长度校验。

    修复前：班级名含较多英文/数字时缩写段可达 25+ 字符，邀请码超过 30，
    学生输入完全正确的邀请码却被 400「学号或邀请码长度超出限制」拒绝——
    教师端无任何提示，错误信息还指向学生输入，实际无法排查。
    """
    from utils import gen_invite_code, INVITE_CODE_MAX_LEN
    code = gen_invite_code(class_name)
    assert len(code) <= INVITE_CODE_MAX_LEN, f"{class_name!r} -> {code!r} ({len(code)} 字符)"
    assert code.startswith("INV-") and code.count("-") >= 2


def test_invite_code_limit_matches_login_validator():
    """utils 的上限常量必须与 student_auth.login 的实际校验值一致（防两处分叉）。"""
    import re
    from utils import INVITE_CODE_MAX_LEN
    import pathlib as _pl
    _backend = _pl.Path(__file__).resolve().parent.parent
    src = (_backend / "routers" / "student_auth.py").read_text(encoding="utf-8")
    m = re.search(r"len\(\s*(?:body\.)?invite_code\s*\)\s*>\s*(\d+)", src)
    assert m, "未能在 student_auth.py 中定位邀请码长度校验"
    assert int(m.group(1)) == INVITE_CODE_MAX_LEN, (
        f"登录校验上限 {m.group(1)} 与 utils.INVITE_CODE_MAX_LEN "
        f"{INVITE_CODE_MAX_LEN} 不一致")


def test_invite_code_stays_unique_after_truncation():
    """缩写段截断不得损害唯一性（随机段 6 位仍提供足够空间）。"""
    from utils import gen_invite_code
    codes = {gen_invite_code("Computer Science 2026 Class 1") for _ in range(500)}
    assert len(codes) == 500


def test_sandbox_powershell_service_handles_and_redaction(monkeypatch):
    from types import SimpleNamespace
    import utils_sandbox as sb
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=1, stderr='', stdout='failed secret-password')
    monkeypatch.setattr(sb.subprocess, 'run', run)
    rc, detail = sb._win_ps_run('ConvertTo-SecureString "secret-password" -AsPlainText -Force')
    assert rc == 1 and 'exit=1' in detail
    assert 'secret-password' not in detail
    assert calls[0][1]['stdin'] == sb.subprocess.DEVNULL
    assert "ErrorActionPreference='Stop'" in calls[0][0][-1]


def test_sandbox_grants_base_python_runtime(monkeypatch, tmp_path):
    import utils_sandbox as sb
    runtime = tmp_path / 'base-python'
    runtime.mkdir()
    project = tmp_path / 'app'
    (project / 'backend').mkdir(parents=True)
    (project / 'venv' / 'Scripts').mkdir(parents=True)
    calls = []
    monkeypatch.setattr(sb, '_project_root', lambda: str(project))
    monkeypatch.setattr(sb.sys, 'executable', str(project / 'venv' / 'Scripts' / 'python.exe'))
    monkeypatch.setattr(sb.sys, 'base_prefix', str(runtime))
    monkeypatch.setattr(sb, '_win_acls_ready', False)
    monkeypatch.setattr(sb, '_win_acls_failed', False)
    monkeypatch.setattr(sb, '_win_ps_acl', lambda *args: calls.append(args) or True)
    assert sb._win_ensure_platform_acls('test-account')
    assert (str(runtime), 'test-account', 'ReadAndExecute', 'Allow') in calls
    assert (str(project / 'backend'), 'test-account', 'Read', 'Deny') in calls


def test_installer_provisions_sandbox_before_service():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    nsi = (root / 'pack' / 'setup.nsi').read_text(encoding='utf-8-sig')
    assert nsi.index('provision_windows_sandbox.py') < nsi.index('install AI-Teaching-Backend')
    assert 'SetErrorLevel 3' in nsi
    bat = (root / 'pack' / 'install-service.bat').read_text(encoding='ascii')
    assert bat.index('provision_windows_sandbox.py') < bat.index('install AI-Teaching-Backend')
