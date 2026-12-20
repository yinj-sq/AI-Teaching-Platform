# -*- coding: utf-8 -*-
"""V6.3 专家评审修复回归测试。

覆盖：沙箱轨迹文件抗篡改/防泄漏、SSRF CGNAT 封禁、请求体中间件按路径限流、
安全响应头、单学生沙箱并发上限、容器 worker 鉴权/排队/轨迹透传、NSSM 在线
日志轮转、填空题批改容错对齐、以及前端流程图/提交/Notebook 修复的静态守卫。
"""
import asyncio
import importlib
import json
import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))


# ── 沙箱轨迹安全加固 ─────────────────────────────────────────────────────

def test_trace_file_tamper_is_bounded_and_globals_hidden():
    from utils_sandbox import run_code_isolated
    code = (
        "import os, __main__\n"
        "print('LEFT', [k for k in dir(__main__) if k.startswith('_sft_')])\n"
        "p = os.path.join(os.path.dirname(__file__), '_flow_trace.jsonl')\n"
        "open(p, 'w', encoding='utf-8').write('x' * 3000000)\n"
        "print('DONE')\n"
    )
    r = run_code_isolated(code, timeout=20, trace=True)
    assert r["returncode"] == 0, r.get("stderr")
    assert "LEFT []" in r["stdout"]
    assert "DONE" in r["stdout"]
    assert r["trace_truncated"] is True
    assert len(r["trace"]) <= 2000


def test_trace_snapshot_truncates_long_key_and_value():
    from utils_sandbox import run_code_isolated
    code = (
        "k" * 80 + " = 1\n"
        "big = 'a' * 5000\n"
        "items = list(range(5000))\n"
        "print(big[:1], len(items))\n"
    )
    r = run_code_isolated(code, timeout=20, trace=True)
    assert r["returncode"] == 0, r.get("stderr")
    snapshots = [st.get("v", {}) for st in r["trace"] if st.get("v")]
    assert snapshots
    for snap in snapshots:
        for k, v in snap.items():
            assert len(k) <= 30
            assert len(str(v)) <= 81


def test_per_student_sandbox_slots():
    from utils_sandbox import try_enter_sandbox, leave_sandbox
    uid = "slot-review-student"
    assert try_enter_sandbox(uid, limit=2) is True
    assert try_enter_sandbox(uid, limit=2) is True
    assert try_enter_sandbox(uid, limit=2) is False
    leave_sandbox(uid)
    leave_sandbox(uid)
    leave_sandbox(uid)  # 幂等，不应变负数
    assert try_enter_sandbox(uid, limit=2) is True
    leave_sandbox(uid)


def test_container_mode_trace_passthrough(monkeypatch):
    import httpx
    from config import settings
    from utils_sandbox import run_code_isolated

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {
                "stdout": "1\n", "stderr": "", "returncode": 0, "timed_out": False,
                "trace": [{"e": "line", "l": 1, "f": "<module>", "d": 0}],
                "trace_truncated": False,
            }

    captured = {}

    def fake_post(url, **kwargs):
        captured["json"] = kwargs.get("json", {})
        return _Resp()

    monkeypatch.setattr(settings, "SANDBOX_URL", "http://sandbox.invalid")
    monkeypatch.setattr(httpx, "post", fake_post)
    r = run_code_isolated("print(1)", trace=True)
    assert captured["json"].get("trace") is True
    assert r["trace"] and r["trace"][0]["l"] == 1
    assert r["trace_truncated"] is False


# ── SSRF 校验 ────────────────────────────────────────────────────────────

def test_ssrf_blocks_cgnat_and_non_global():
    from routers.proxy_common import _is_forbidden_ip, _validate_and_pin_public_http_url, _validate_upstream_url
    for ip in ("100.100.100.200", "100.64.0.1", "169.254.169.254", "127.0.0.1", "192.0.2.1", "::1"):
        assert _is_forbidden_ip(ip) is True, ip
    assert _is_forbidden_ip("8.8.8.8") is False
    for url in ("http://100.100.100.200/latest/meta-data/", "http://100.64.0.1/v1"):
        with pytest.raises(Exception) as ei:
            _validate_and_pin_public_http_url(url)
        assert getattr(ei.value, "status_code", None) == 400
        with pytest.raises(Exception) as ei2:
            _validate_upstream_url(url)
        assert getattr(ei2.value, "status_code", None) == 400
    # 学校内网聚合平台（私有地址）仍允许作为管理员配置的上游
    _validate_upstream_url("http://10.0.0.5:8080/v1")


# ── 请求体限制中间件 + 安全响应头 ─────────────────────────────────────────

def _call_asgi(app, path, method="POST", headers=None, body=b"", chunks=None):
    headers = headers or []
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": raw_headers, "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8000),
    }
    parts = chunks if chunks is not None else [body]
    received = []

    async def receive():
        if parts:
            chunk = parts.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(parts)}
        return {"type": "http.disconnect"}

    async def send(msg):
        received.append(msg)

    asyncio.run(app(scope, receive, send))
    status = next((m["status"] for m in received if m["type"] == "http.response.start"), None)
    resp_headers = {}
    for m in received:
        if m["type"] == "http.response.start":
            resp_headers = {k.decode().lower(): v.decode() for k, v in m.get("headers") or []}
    resp_body = b"".join(m.get("body", b"") for m in received if m["type"] == "http.response.body")
    return status, resp_headers, resp_body


def test_body_limit_blocks_text_plain_login_and_oversize():
    from main import _JsonBodyLimitMiddleware
    seen = []

    async def inner(scope, receive, send):
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        seen.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    mw = _JsonBodyLimitMiddleware(inner)
    # text/plain 向登录端点发 70KB：此前绕过中间件，现应 413
    st, _, _ = _call_asgi(
        mw, "/student/login", headers=[("content-type", "text/plain")], body=b"x" * (70 * 1024)
    )
    assert st == 413 and not seen
    st, _, _ = _call_asgi(
        mw, "/admin/login", headers=[("content-type", "text/plain")], body=b"x" * (70 * 1024)
    )
    assert st == 413 and not seen
    # 小 text/plain 正常透传（由下游 JSON 解析拒绝）
    st, _, _ = _call_asgi(
        mw, "/student/login", headers=[("content-type", "text/plain")], body=b'{"a":1}'
    )
    assert st == 200 and seen and seen[-1] == b'{"a":1}'
    # 大上传 Content-Length 快速拒绝（不预读）
    st, _, _ = _call_asgi(
        mw, "/admin/assignments/import",
        headers=[("content-type", "multipart/form-data"), ("content-length", str(400 * 1024 * 1024))],
        chunks=[],
    )
    assert st == 413


def test_security_headers_middleware():
    from main import _FrameProtectMiddleware

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/html; charset=utf-8")]})
        await send({"type": "http.response.body", "body": b"<html></html>"})

    mw = _FrameProtectMiddleware(inner)
    st, headers, _ = _call_asgi(mw, "/", method="GET")
    assert st == 200
    assert headers.get("x-frame-options") == "SAMEORIGIN"
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") == "strict-origin-when-cross-origin"

    async def inner_json(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})

    st, headers, _ = _call_asgi(_FrameProtectMiddleware(inner_json), "/api/health", method="GET")
    assert st == 200 and headers.get("x-content-type-options") == "nosniff"
    assert "x-frame-options" not in headers


# ── 容器 worker ──────────────────────────────────────────────────────────

def test_sandbox_worker_auth_body_limit_trace_and_queue(monkeypatch):
    os.environ.setdefault("SANDBOX_AUTH", "review-sandbox-secret")
    worker = importlib.import_module("sandbox_worker")
    from fastapi.testclient import TestClient
    client = TestClient(worker.app)
    h_ok = {"X-Sandbox-Auth": "review-sandbox-secret"}
    h_bad = {"X-Sandbox-Auth": "wrong"}

    r = client.post("/run", headers=h_bad, json={"code": "print(1)"})
    assert r.status_code == 403
    # 超 2MB 请求体 → 413
    big = b'{"code": "' + b"a" * (2 * 1024 * 1024 + 100) + b'"}'
    r = client.post("/run", headers={**h_ok, "Content-Type": "application/json"}, content=big)
    assert r.status_code == 413

    calls = []

    def fake_run(code, stdin_text="", timeout=10, prefix="sandbox_", trace=False):
        calls.append({"code": code, "trace": trace})
        return {
            "stdout": "ok", "stderr": "", "returncode": 0, "timed_out": False,
            "trace": [{"e": "line", "l": 1, "f": "<module>", "d": 0}],
            "trace_truncated": False,
        }

    monkeypatch.setattr(worker, "run_code_sandbox", fake_run)
    r = client.post("/run", headers=h_ok, json={"code": "print(1)", "trace": True})
    assert r.status_code == 200
    assert calls and calls[-1]["trace"] is True
    assert r.json()["trace"][0]["l"] == 1

    # 排队上限：达到 _MAX_INFLIGHT 后快速 429，而不是无界堆积
    monkeypatch.setattr(worker, "_MAX_INFLIGHT", 0)
    r = client.post("/run", headers=h_ok, json={"code": "print(1)"})
    assert r.status_code == 429


# ── 运维/文档/前端静态守卫 ────────────────────────────────────────────────

def test_nssm_online_log_rotation_and_stamps():
    for rel in ("pack/install-service.bat", "pack/setup.nsi"):
        raw = (PROJECT / rel).read_bytes()
        text = raw.decode("utf-8", "ignore") if rel.endswith(".nsi") else raw.decode("gbk", "ignore")
        assert "AppRotateOnline 1" in text, rel
    assert (PROJECT / "pack/setup.nsi").read_bytes()[:3] == b"\xef\xbb\xbf"
    doc = (PROJECT / "docs/WINDOWS_DEPLOY.md").read_text(encoding="utf-8")
    assert "20261220a" in doc and "20261017" not in doc
    appjs = (PROJECT / "frontend/app.js").read_text(encoding="utf-8")
    loader = (PROJECT / "frontend/lib/loader.js").read_text(encoding="utf-8")
    assert "20261017" not in appjs and "20261017" not in loader


def test_fill_blank_alignment_tolerates_edits():
    from services.fill_blank_grading import grade_fill_blank_assignment
    tpl = (
        "def gcd(m,n):\n"
        "    r = ①   #计算余数\n"
        "    while ② :   #余数不为0重复\n"
        "        m=n\n"
        "        n=r\n"
        "        r=m%n\n"
        "    return n\n"
        "print(③(12,8))\n"
    )
    assign = {
        "template_files": [{"name": "answer.py", "content": tpl}],
        "fill_blank_items": [
            {"answer": "m%n", "score": 3},
            {"answer": "r!=0", "score": 3},
            {"answer": "gcd", "score": 4},
        ],
    }
    base = (
        "def gcd(m,n):\n"
        "    r = m%n   #计算余数\n"
        "    while r!=0 :   #余数不为0重复\n"
        "        m=n\n"
        "        n=r\n"
        "        r=m%n\n"
        "    return n\n"
        "print(gcd(12,8))\n"
    )

    def score(content):
        return grade_fill_blank_assignment(assign, {"files": [{"name": "answer.py", "content": content}]})["score"]

    assert score(base) == 10.0
    assert score(base.replace("def gcd(m,n):\n", "def gcd(m,n):\n\n")) == 10.0
    assert score(base.replace("def gcd(m,n):\n", "def gcd(m,n):\n# my note\n")) == 10.0
    assert score(base.replace("def gcd(m,n):\n", "def gcd(m,n):\n    x = 0\n")) == 10.0
    assert score(base.replace("   #计算余数", "").replace("   #余数不为0重复", "")) == 10.0
    assert score(base.replace("    r = m%n   #计算余数\n", "")) == 7.0


def test_frontend_review_fixes_static():
    modal = (PROJECT / "frontend/lib/flowchart-modal.js").read_text(encoding="utf-8")
    app = (PROJECT / "frontend/app.js").read_text(encoding="utf-8")
    assert "变量（该行执行前快照）" in modal
    assert "edgeEls.forEach(ed =>" in modal
    assert "fc-zoom-in" in modal and "fc-zoom-fit" in modal
    assert ".fc-shape{stroke-width:2;stroke-linejoin:round;}" in modal
    assert "_activeOverlayClose" in modal
    assert "return false; // 提交失败保留弹窗与已选文件" in app
    assert "cell._running" in app
    assert "_nbAllRunning" in app
    assert "timeoutMs: 36000" in app
    assert "代码不能为空', 'warn'" in app
    qbank = json.loads((BACKEND / "assets/python_bank/questions.json").read_text(encoding="utf-8"))
    q135 = next(q for q in qbank["questions"] if q["id"] == "q135")
    assert q135["description"] == "辗转相除法求最大公约数。"


def test_ui_probes_have_test_db_guard():
    for rel in ("backend/tests/ui_probe.py", "backend/tests/ui_workspace_files_probe.py"):
        s = (PROJECT / rel).read_text(encoding="utf-8")
        assert "127.0.0.1:8010" in s and "aitp_test_" in s and "只能在隔离测试库运行" in s
