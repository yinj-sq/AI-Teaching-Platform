"""终审（V4.4.8 补充轮）修复项回归测试。

覆盖：
  P0-1 账户沙箱环境块白名单（CreateProcessAsUserW lpEnvironment 泄露密钥修复）
  P1-1 Redis 在线注册 room_id=None → DataError 修复（None 清洗为空串）
  P1-2 hourly 超限 429 时 minute 预占回滚（限流预占泄漏修复）
  P1-4 学生登录账号级全局退避（分布式 IP 池爆破减速）
  P1-5 请求体限流中间件纯 ASGI 化（不依赖 Starlette 私有属性）
  P1-6 student_keys 并发 upsert DuplicateKeyError 不 500
  P1-7 单评入口向 _ai_do_grade 传 submit_count 快照（重交竞态）
  P1-8 AI/规则批改不覆盖有效人工批改（双评对称，overwrite 可覆盖）
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# 抑制 config 启动时的 .env 副作用
os.environ.setdefault("ENV", "development")


# ── P0-1：账户沙箱环境块白名单 ──────────────────────────────────────────

def test_p0_sandbox_env_block_sanitized():
    """P0-1：账户路径环境块为白名单——不含真实密钥、密钥键显式清空、双 NUL 结尾。"""
    from utils_sandbox import _build_safe_env, _build_win32_env_block
    # V5.3 迭代：保存原值并在 finally 还原——原实现 finally 里 pop，
    # 运行环境预先存在同名变量（如真实 MASTER_API_KEY）时会被永久移除
    _prev_master = os.environ.get("MASTER_API_KEY")
    _prev_secret = os.environ.get("SECRET_KEY")
    os.environ["MASTER_API_KEY"] = "sk-super-secret-abc123"
    os.environ["SECRET_KEY"] = "super-secret-key-xyz789"
    try:
        block = _build_win32_env_block(_build_safe_env("C:\\tmp\\sandbox"))
        # Win32 环境块约定：键值对 NUL 分隔 + 块尾双 NUL
        assert block.endswith(b"\0\0")
        assert not block.endswith(b"\0\0\0")  # 不多不少
        # 真实密钥值绝不进入子进程环境
        assert b"sk-super-secret-abc123" not in block
        assert b"super-secret-key-xyz789" not in block
        # 密钥键以空值显式覆盖（防继承链残留）
        assert b"MASTER_API_KEY=" in block
        assert b"SECRET_KEY=" in block
        # 隔离目录生效
        assert b"TMPDIR=C:\\tmp\\sandbox" in block
    finally:
        if _prev_master is None:
            os.environ.pop("MASTER_API_KEY", None)
        else:
            os.environ["MASTER_API_KEY"] = _prev_master
        if _prev_secret is None:
            os.environ.pop("SECRET_KEY", None)
        else:
            os.environ["SECRET_KEY"] = _prev_secret


# ── P1-1：Redis 在线注册 None 清洗 ───────────────────────────────────────

def test_p1_redis_register_online_none_sanitized():
    """P1-1：room_id=None 时清洗为空串，hset 不抛 DataError（Redis 协作模式注册即断修复）。"""
    from collab_hub import RedisStateBackend
    backend = RedisStateBackend()
    calls = []

    class FakeClient:
        def hset(self, key, mapping):
            calls.append((key, dict(mapping)))

        def expire(self, key, ttl):
            pass

    backend._redis = FakeClient()
    # 首次注册（room_id=None）与心跳重建路径（room_id=None）均模拟
    backend.register_online("stu1", {"name": "小明", "class_id": "c1", "room_id": None,
                                     "last_heartbeat": time.time()})
    backend.register_online("stu1", {"name": "小红", "room_id": None})
    assert len(calls) == 2
    for _, mapping in calls:
        assert "room_id" in mapping
        assert mapping["room_id"] == ""
        # 不允许任何 None 值（redis-py 对 None 抛 DataError）
        for v in mapping.values():
            assert v is not None


# ── P1-2：hourly 超限时 minute 预占回滚 ─────────────────────────────────

def test_p1_2_hourly_429_rolls_back_minute(monkeypatch):
    """P1-2：hourly 已满触发 429 时 minute 预占回滚（原残留每分钟 +1 灌满分钟桶）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import database as _database
    from routers import proxy_chat

    # 预置 hourly 已满：61 > 默认 max_student_hourly=60
    state = {"minute_count": 0, "hourly_count": 61}

    class FakeRate:
        def find_one_and_update(self, q, upd, upsert=False, return_document=None):
            inc = upd.get("$inc", {})
            if "count" in inc:
                state["minute_count"] += inc["count"]
                return {"count": state["minute_count"]}
            if "hourly_count" in inc:
                state["hourly_count"] += inc["hourly_count"]
                return {"hourly_count": state["hourly_count"]}
            return {}

        def update_one(self, q, upd):
            inc = upd.get("$inc", {})
            if "count" in inc:
                state["minute_count"] += inc["count"]
            if "hourly_count" in inc:
                state["hourly_count"] += inc["hourly_count"]

    class FakeConfig:
        def find_one(self, q):
            return None  # 未配置 → 限流用默认值（max_student_hourly=60）

    class FakeDb:
        _rate = FakeRate()

        def __getitem__(self, name):
            if name == "rate_limits":
                return self._rate
            if name == "system_config":
                return FakeConfig()
            raise KeyError(name)

    _fake_db = FakeDb()
    app = FastAPI()
    app.post("/v1/chat/completions")(proxy_chat.chat_completions)
    app.dependency_overrides[_database.get_db] = lambda: _fake_db

    async def fake_auth(req, db):
        return ({"id": "stu1"}, {})

    monkeypatch.setattr(proxy_chat, "_auth_student", fake_auth)

    client = TestClient(app)
    resp = client.post("/v1/chat/completions", json={"model": "m", "messages": []})
    assert resp.status_code == 429, f"hourly 已满应 429，实际 {resp.status_code}: {resp.text}"
    # minute 预占 1 次后必须回滚到 0（修复前残留为 1）
    assert state["minute_count"] == 0, f"minute 预占未回滚: {state['minute_count']}"


# ── P1-4：学生登录账号级全局退避 ────────────────────────────────────────

def test_p1_4_login_global_backoff(monkeypatch):
    """P1-4：全局失败≥5 次退避 2^档 秒（上限 8s）；低失败不退避。

    终审十二批：退避实现从同步 time.sleep 改为 async 协程 + asyncio.sleep
    （挂 async dependency 在事件循环上等待，不占 anyio 线程池），测试同步
    更新为 asyncio.run 驱动并桩 asyncio.sleep。
    """
    from routers import student_auth
    sleeps = []
    monkeypatch.setattr(asyncio, "sleep", lambda s: sleeps.append(s))

    class FakeColl:
        def __init__(self, failures):
            self.failures = failures

        def find_one(self, q):
            return {"failures": self.failures}

    class FakeDb:
        def __init__(self, failures):
            self._coll = FakeColl(failures)

        def __getitem__(self, name):
            if name == "login_lockouts":
                return self._coll
            raise KeyError(name)

    asyncio.run(student_auth._backoff_student_login(FakeDb(0), "stu1"))
    assert sleeps == [], "未达阈值不应退避"
    asyncio.run(student_auth._backoff_student_login(FakeDb(5), "stu1"))
    assert sleeps == [2], f"5 次失败应退避 2s，实际 {sleeps}"
    asyncio.run(student_auth._backoff_student_login(FakeDb(30), "stu1"))
    assert sleeps == [2, 8], f"30 次失败应封顶 8s，实际 {sleeps}"
    # DB 故障降级：不抛异常（to_thread 包同步 find_one，None 报错被捕获）
    asyncio.run(student_auth._backoff_student_login(None, "stu1"))  # type: ignore


def test_p1_4_global_count_cleared_on_success(monkeypatch):
    """P1-4：登录成功后清除账号级全局计数（与双键锁定同路径）。"""
    from routers import student_auth
    deleted = []

    class FakeColl:
        def delete_many(self, q):
            deleted.append(q.get("username"))

    class FakeDb:
        def __getitem__(self, name):
            if name == "login_lockouts":
                return FakeColl()
            raise KeyError(name)

    student_auth._clear_student_lockout(FakeDb(), "stu1", "1.2.3.4")
    assert "student_global:stu1" in deleted


# ── P1-5：请求体限流中间件（纯 ASGI）────────────────────────────────────

def test_p1_5_asgi_middleware_normal_and_413():
    """P1-5：正常 JSON 请求 body 完整交付下游；超限直接 413 且不触达下游。"""
    from main import _JsonBodyLimitMiddleware

    received = {}

    async def downstream(scope, receive, send):
        chunks = []
        while True:
            msg = await receive()
            if msg["type"] == "http.request":
                chunks.append(msg.get("body") or b"")
                if not msg.get("more_body", False):
                    break
            else:
                break
        received["body"] = b"".join(chunks)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = _JsonBodyLimitMiddleware(downstream)

    async def run(scope_body):
        sent_status = []

        async def send(msg):
            if msg["type"] == "http.response.start":
                sent_status.append(msg["status"])

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/student/login",
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(scope_body)).encode()),
            ],
        }

        async def receive():
            return {"type": "http.request", "body": scope_body, "more_body": False}

        await mw(scope, receive, send)
        return sent_status

    # 正常请求：body 完整交付
    body = json.dumps({"student_id": "s1", "invite_code": "abcdef"}).encode()
    asyncio.run(run(body))
    assert received.get("body") == body, "下游应收到完整 body"

    # 超限：413，且下游未收到任何 body
    received.clear()
    big = b"x" * (5 * 1024 * 1024 + 1)
    status = asyncio.run(run(big))
    assert status == [413], f"应返回 413，实际 {status}"
    assert "body" not in received, "超限时下游不应被调用"

    # 分块到达（more_body=True）同样完整交付
    received.clear()
    asyncio.run(_run_chunked(received))
    assert received.get("body") == b"chunk1chunk2"

    # 非 admin/student 前缀：不拦截（直接透传）
    received.clear()
    asyncio.run(_run_pass_through(received))
    assert received.get("body") == b"plain"


async def _noop_send(msg):
    pass


async def _run_chunked(received):
    from main import _JsonBodyLimitMiddleware

    async def downstream(scope, receive, send):
        chunks = []
        while True:
            msg = await receive()
            if msg["type"] == "http.request":
                chunks.append(msg.get("body") or b"")
                if not msg.get("more_body", False):
                    break
            else:
                break
        received["body"] = b"".join(chunks)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = _JsonBodyLimitMiddleware(downstream)
    scope = {"type": "http", "method": "POST", "path": "/student/login",
             "headers": [(b"content-type", b"application/json")]}
    msgs = iter([(b"chunk1", True), (b"chunk2", False)])

    async def receive():
        try:
            body, more = next(msgs)
            return {"type": "http.request", "body": body, "more_body": more}
        except StopIteration:
            return {"type": "http.request", "body": b"", "more_body": False}

    await mw(scope, receive, _noop_send)


async def _run_pass_through(received):
    from main import _JsonBodyLimitMiddleware

    async def downstream(scope, receive, send):
        await receive()
        received["body"] = b"plain"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = _JsonBodyLimitMiddleware(downstream)
    scope = {"type": "http", "method": "POST", "path": "/other/path",
             "headers": [(b"content-type", b"text/plain")]}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await mw(scope, receive, _noop_send)


# ── P1-6：student_keys 并发 upsert 不 500 ───────────────────────────────

def test_p1_6_keys_concurrent_upsert():
    """P1-6：list_keys 懒创建遇 DuplicateKeyError 不抛 500（并发首请求路径）。"""
    from routers import student_keys
    from pymongo.errors import DuplicateKeyError

    calls = {"update": 0, "find": 0}

    class FakeCursor:
        def __init__(self, items):
            self.items = items

        def sort(self, *a, **k):
            return self

        def __iter__(self):
            return iter(self.items)

    class FakeKeys:
        def count_documents(self, q):
            return 0

        def update_one(self, q, upd, upsert=False):
            calls["update"] += 1
            if calls["update"] == 1:
                raise DuplicateKeyError("E11000 duplicate key error")

        def find(self, q):
            calls["find"] += 1
            return FakeCursor([])

    class FakeDb:
        def __getitem__(self, name):
            if name == "virtual_keys":
                return FakeKeys()
            raise KeyError(name)

    keys = student_keys.list_keys(FakeDb(), {"id": "507f1f77bcf86cd799439011"})
    assert keys == []
    assert calls["update"] >= 1


# ── P1-7：单评入口传 submit_count 快照 ──────────────────────────────────

def test_p1_7_single_grade_passes_submit_count(monkeypatch):
    """P1-7：单评入口向 _ai_do_grade 传评分开始时的 submit_count（重交竞态修复）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import database as _database
    from auth import get_current_admin
    from routers import admin_assignments_grading as g

    captured = {}

    class FakeSubs:
        def find_one(self, q):
            return {"_id": q.get("_id"), "assignment_id": "a" * 24,
                    "submit_count": 2, "student_id": "stu1"}

    class FakeAssigns:
        def find_one(self, q):
            return {"_id": q.get("_id"), "assignment_type": "code"}

    class FakeDb:
        def __getitem__(self, name):
            if name == "submissions":
                return FakeSubs()
            if name == "assignments":
                return FakeAssigns()
            raise KeyError(name)

    def fake_ai_do_grade(*args, **kwargs):
        captured["kwargs"] = kwargs
        return {"ok": True, "score": 80, "comment": "好",
                "ai_suggestions": [], "ai_rubric": {}}

    monkeypatch.setattr(g, "_ai_do_grade", fake_ai_do_grade)

    app = FastAPI()
    app.post("/admin/assignments/{aid}/ai-grade/{sub_id}")(g.ai_grade_submission)
    app.dependency_overrides[_database.get_db] = lambda: FakeDb()
    app.dependency_overrides[get_current_admin] = lambda: {"id": "admin1"}

    client = TestClient(app)
    resp = client.post(f"/admin/assignments/{'a' * 24}/ai-grade/{'b' * 24}", json={})
    assert resp.status_code == 200, resp.text
    assert captured["kwargs"].get("expected_submit_count") == 2, \
        f"单评应传 submit_count 快照，实际 {captured['kwargs']}"


# ── P1-8：AI/规则批改不覆盖有效人工批改 ─────────────────────────────────

def test_p1_8_rule_grade_keeps_human_score(monkeypatch):
    """P1-8：规则批改默认只写 ai_* 字段；overwrite_human=True 时覆盖人工成绩。"""
    from routers import admin_assignments_grading as g

    def fake_rule(assignment, sub):
        return {"ok": True, "score": 88, "comment": "规则批改", "ai_comment": "规则批改",
                "ai_rubric": {}, "ai_suggestions": []}

    monkeypatch.setattr(g, "grade_fill_blank_assignment", fake_rule)

    writes = []

    class FakeGradings:
        def find_one(self, q):
            return {"graded_by": "admin", "superseded": None}  # 有效人工批改

        def update_one(self, q, upd, upsert=False):
            writes.append(upd)

    class FakeSubs:
        def find_one(self, q):
            return {"submit_count": 1}

        def update_one(self, q, upd):
            pass

    class FakeDb:
        def __getitem__(self, name):
            if name == "gradings":
                return FakeGradings()
            if name == "submissions":
                return FakeSubs()
            raise KeyError(name)

    sub = {"_id": "507f1f77bcf86cd799439011", "student_id": "stu1"}
    assignment = {"assignment_type": "fill_blank", "_id": "507f1f77bcf86cd799439022",
                  "max_score": 100, "excellent_threshold": 80,
                  "excellent_threshold_mode": "percent"}

    # 默认：不覆盖人工成绩，仅写 ai_* 字段
    r = g._grade_fill_blank_to_db(sub, assignment, FakeDb(), expected_submit_count=1)
    assert r.get("ok")
    set_op = writes[0]["$set"]
    assert "score" not in set_op, "不应覆盖人工 score"
    assert "graded_by" not in set_op, "不应覆盖人工 graded_by"
    assert set_op["ai_score"] == 88, "ai_* 字段应照常写入"

    # overwrite=True：允许覆盖（批量勾选"覆盖人工批改"语义）
    writes.clear()
    g._grade_fill_blank_to_db(sub, assignment, FakeDb(), expected_submit_count=1,
                              overwrite_human=True)
    set_op = writes[0]["$set"]
    assert set_op["score"] == 88
    assert set_op["graded_by"] == "auto"


def test_p1_8_ai_grade_keeps_human_score(monkeypatch):
    """P1-8：AI 批改（_ai_do_grade 主流程）存在有效人工批改时仅更新 ai_* 字段。"""
    from routers import admin_assignments_grading as g

    writes = []

    class FakeGradings:
        def find_one(self, q):
            return {"graded_by": "admin", "superseded": None}

        def update_one(self, q, upd, upsert=False):
            writes.append(upd)

    class FakeSubs:
        def find_one(self, q):
            return {"submit_count": 1}

        def update_one(self, q, upd):
            pass

    class FakeModels:
        def find_one(self, q):
            return {"model_id": "test-model", "is_active": True,
                    "model_type": "chat", "api_format": "openai"}

    class FakeStudents:
        def find_one(self, q):
            return {"_id": q.get("_id"), "name": "小明"}

    class FakeDb:
        def __getitem__(self, name):
            if name == "gradings":
                return FakeGradings()
            if name == "submissions":
                return FakeSubs()
            if name == "model_configs":
                return FakeModels()
            if name == "students":
                return FakeStudents()
            raise KeyError(name)

    sub = {"_id": "507f1f77bcf86cd799439011", "student_id": "507f1f77bcf86cd799439033",
           "files": [{"name": "main.py", "content": "print('hi')"}], "submit_count": 1}
    assignment = {"_id": "507f1f77bcf86cd799439022", "assignment_type": "code",
                  "max_score": 100, "excellent_threshold": 80,
                  "excellent_threshold_mode": "percent", "description": "test"}

    # OpenAI 兼容格式：choices[0].message.content 内嵌评分 JSON
    _inner = json.dumps({"score": 90, "comment": "AI 评语", "suggestions": [],
                         "correctness": {"score": 36, "comment": "ok"}}, ensure_ascii=False)

    class FakeResponse:
        status_code = 200
        _content = b""

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": _inner}}],
                    "created": 1700000000, "usage": {"total_tokens": 120}}

    monkeypatch.setattr(g, "_post_ai_limited", lambda *a, **k: (FakeResponse(), _inner))

    r = g._ai_do_grade(sub, assignment, FakeDb(), model_id=None)
    assert r.get("ok"), r
    set_op = writes[0]["$set"]
    assert "score" not in set_op, "存在有效人工批改时不应覆盖 score"
    assert "graded_by" not in set_op
    assert set_op["ai_score"] == 90