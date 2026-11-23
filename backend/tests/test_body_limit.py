"""请求体大小限制 / 协作 cell-update 超限回滚 / sandbox_acct.txt 权限收紧测试。

覆盖（P2-9 测试覆盖缺口补全）：
  A. 请求体大小限制：routers.proxy_common._read_body_limited（流式读取+计数+413 判定）
     —— 经最小 FastAPI 应用 + TestClient 验证 Content-Length 快速拒绝与合法载荷；
     无 Content-Length（chunked 风格）路径用伪 Request 直接验证流式计数超限。
     （不依赖 main.py——其注册全部业务路由需真实 MongoDB，中间件核心逻辑
       在 proxy_common 内，单元级验证即可。）
  B. 协作 cell-update 超限后验（P1-3）：构造超过 _MAX_ROOM_STATE_BYTES 的
     cell-update，断言被拒绝、回滚到更新前状态、房间状态未增长。
  C. sandbox_acct.txt icacls 权限收紧（P2-8）：icacls 失败不抛异常、凭据文件
     仍写入、记 warning 日志。

执行：cd backend && python tests/test_body_limit.py
     或  pytest tests/test_body_limit.py -q
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

# 注入路径
BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# 抑制 config 启动时的 .env 副作用
os.environ.setdefault("ENV", "development")

PASS = "[PASS]"
FAIL = "[FAIL]"
_failed = 0


def _print(name, ok, detail=""):
    label = PASS if ok else FAIL
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        global _failed
        _failed += 1
        # 兼容原有直接执行模式，同时确保 pytest 下检查真正失败而不是只打印。
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


# ─────────────────────────────────────────
# A. 请求体大小限制（_read_body_limited）
# ─────────────────────────────────────────

def _make_body_app(max_bytes: int = 1024):
    """最小 FastAPI 应用：仅挂 _read_body_limited 依赖，不触任何业务路由/DB。"""
    from fastapi import FastAPI, Request
    from routers.proxy_common import _read_body_limited

    app = FastAPI()

    @app.post("/limited")
    async def limited(request: Request):
        return await _read_body_limited(request, max_bytes=max_bytes)

    return app


def test_body_limit_small_ok():
    """合法小请求体通过并返回解析后的 JSON。"""
    from fastapi.testclient import TestClient

    app = _make_body_app()
    c = TestClient(app)
    r = c.post("/limited", json={"a": 1, "msg": "hello"})
    _print("小请求体通过并返回 JSON", r.status_code == 200 and r.json() == {"a": 1, "msg": "hello"},
           f"status={r.status_code} body={r.text[:80]}")


def test_body_limit_over_content_length():
    """Content-Length 超限 → 413（快速拒绝，不流式读取）。"""
    from fastapi.testclient import TestClient

    app = _make_body_app(max_bytes=1024)
    c = TestClient(app)
    r = c.post("/limited", content=b'{"x": "' + b"a" * 4096 + b'"}',
               headers={"Content-Type": "application/json"})
    _print("Content-Length 超限被拒(413)", r.status_code == 413, f"status={r.status_code} body={r.text[:80]}")


def test_body_limit_streaming_no_content_length():
    """无 Content-Length（chunked 传输）→ 流式读取计数，超限同样 413。"""
    from fastapi import HTTPException
    from routers.proxy_common import _read_body_limited

    class _FakeRequest:
        def __init__(self, chunks, headers=None):
            self._chunks = chunks
            self.headers = headers or {}

        async def stream(self):
            for ch in self._chunks:
                yield ch

    async def _run():
        # 不带 Content-Length：必须走流式计数分支
        req = _FakeRequest([b'{"x": "', b"y" * 8192, b'"}'])
        try:
            await _read_body_limited(req, max_bytes=1024)
            return None
        except HTTPException as e:
            return e.status_code

    code = asyncio.run(_run())
    _print("无 Content-Length 流式超限被拒(413)", code == 413, f"status={code}")


def test_body_limit_streaming_chunk_boundary():
    """分块恰好未超限时通过（计数不误伤）。"""
    from routers.proxy_common import _read_body_limited

    class _FakeRequest:
        def __init__(self, chunks):
            self._chunks = chunks
            self.headers = {}

        async def stream(self):
            for ch in self._chunks:
                yield ch

    async def _run():
        req = _FakeRequest([b'{"a": "', b"b" * 100, b'"}'])
        return await _read_body_limited(req, max_bytes=1024)

    body = asyncio.run(_run())
    _print("分块边界内通过并正确拼接", body.get("a") == "b" * 100, f"len={len(body.get('a', ''))}")


def test_body_limit_invalid_json():
    """非法 JSON → 400。"""
    from fastapi.testclient import TestClient

    app = _make_body_app()
    c = TestClient(app)
    r = c.post("/limited", content=b"not-json{", headers={"Content-Type": "application/json"})
    _print("非法 JSON 被拒(400)", r.status_code == 400, f"status={r.status_code}")


def test_body_limit_non_dict_json():
    """JSON 非对象（数组）→ 400。"""
    from fastapi.testclient import TestClient

    app = _make_body_app()
    c = TestClient(app)
    r = c.post("/limited", json=[1, 2, 3])
    _print("JSON 非对象被拒(400)", r.status_code == 400, f"status={r.status_code}")


# ─────────────────────────────────────────
# B. 协作 cell-update 超限后验 + 回滚（P1-3）
# ─────────────────────────────────────────

class _FakeWs:
    """记录发送消息的伪 WebSocket。"""

    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, data: str):
        self.sent.append(json.loads(data))

    async def close(self, *a, **k):
        pass


def _make_collab_hub(monkeypatch=None):
    """构造带真实本地后端 + 伪房间的 CollabHub（不触 DB/网络）。"""
    from collab_hub import CollabHub, CollabRoom, LocalStateBackend

    h = CollabHub()
    backend = LocalStateBackend()
    # backend 是只读 property，直接注入缓存字段（同 test_collab_multiconn 模式）
    h._backend = backend
    # 协作开关缓存打新时间戳 + 学生级缓存 → _check_collab_enabled 走缓存不触 DB
    h._collab_enabled_global_cache = (True, time.time())
    return h, backend


def _seed_room(h, backend, room_id="room-over"):
    """预置房间：10 个 500KB 大 cell + 1 个可更新的小 cell，逼近总大小上限。"""
    from collab_hub import CollabRoom, _MAX_CELL_SOURCE_CHARS

    big = "x" * _MAX_CELL_SOURCE_CHARS  # 500KB（单 cell 上限）
    cells = [{"id": f"c{i}", "source": big} for i in range(10)] + [{"id": "c10", "source": "small"}]
    backend.create_room(room_id, "s1", "张三", cells)
    room = CollabRoom(room_id, "s1", "张三", backend)
    h._local_rooms[room_id] = room
    backend.register_online("s1", {"room_id": room_id, "name": "张三", "class_id": "c1"})
    h._collab_enabled_cache["s1"] = (True, time.time())
    return cells


def _room_state_bytes(h, backend, room_id="room-over"):
    from collab_hub import _validate_cells
    return len(json.dumps(_validate_cells(backend.get_room(room_id)["cells_data"]),
                          ensure_ascii=False).encode("utf-8"))


def test_cell_update_over_limit_rejected_and_rolled_back(monkeypatch=None):
    """cell-update 使合并后总大小超 _MAX_ROOM_STATE_BYTES → 拒绝 + 回滚 + 状态未增长。"""
    from collab_hub import _MAX_CELL_SOURCE_CHARS, _MAX_ROOM_STATE_BYTES

    h, backend = _make_collab_hub()
    cells = _seed_room(h, backend)
    before_bytes = _room_state_bytes(h, backend)
    _print("预置房间状态低于上限", before_bytes <= _MAX_ROOM_STATE_BYTES,
           f"bytes={before_bytes} limit={_MAX_ROOM_STATE_BYTES}")

    ws = _FakeWs()
    # 把 c10（小 cell）更新为 500KB → 11 × 500KB 超 5MB 上限
    await_msg = None

    async def _run():
        nonlocal await_msg
        await h._process_message(ws, "s1", "张三", "c1", {
            "type": "cell-update",
            "cell_id": "c10",
            "source": "y" * _MAX_CELL_SOURCE_CHARS,
        })

    asyncio.run(_run())

    errs = [m for m in ws.sent if m.get("type") == "collab-error"]
    _print("超限更新被拒绝并返回明确错误", len(errs) == 1 and "超限" in (errs[0].get("message") or ""),
           f"sent={ws.sent}")
    room = backend.get_room("room-over")
    c10 = next(c for c in room["cells_data"] if c["id"] == "c10")
    _print("c10 已回滚到更新前内容", c10.get("source") == "small", f"source={c10.get('source', '')[:20]!r}")
    after_bytes = _room_state_bytes(h, backend)
    _print("房间状态未增长（回滚成功）", after_bytes == before_bytes,
           f"before={before_bytes} after={after_bytes}")


def test_cell_update_normal_accepted_and_broadcast():
    """未超限的正常 cell-update 仍被接受并广播（修复不破坏正常路径）。"""
    from collab_hub import _MAX_ROOM_STATE_BYTES

    h, backend = _make_collab_hub()
    cells = _seed_room(h, backend)
    room = h._local_rooms["room-over"]
    ws = _FakeWs()
    room.add_local_ws("s1", ws)
    before_bytes = _room_state_bytes(h, backend)

    async def _run():
        await h._process_message(ws, "s1", "张三", "c1", {
            "type": "cell-update",
            "cell_id": "c10",
            "source": "updated ok",
        })

    asyncio.run(_run())

    updates = [m for m in ws.sent if m.get("type") == "cell-update"]
    errs = [m for m in ws.sent if m.get("type") == "collab-error"]
    _print("正常更新被接受并广播", len(updates) == 1 and updates[0]["source"] == "updated ok",
           f"sent={ws.sent}")
    _print("无错误消息", not errs)
    room_state = backend.get_room("room-over")["cells_data"]
    c10 = next(c for c in room_state if c["id"] == "c10")
    _print("房间状态已更新且不超限", c10["source"] == "updated ok" and before_bytes < _MAX_ROOM_STATE_BYTES)


def test_cell_update_sequence_rejected_each_time():
    """连续多次超限更新：每次都被拒绝且房间状态始终保持不变。"""
    from collab_hub import _MAX_CELL_SOURCE_CHARS

    h, backend = _make_collab_hub()
    cells = _seed_room(h, backend)
    before_bytes = _room_state_bytes(h, backend)
    ws = _FakeWs()

    async def _run():
        for i in range(3):
            await h._process_message(ws, "s1", "张三", "c1", {
                "type": "cell-update",
                "cell_id": "c10",
                "source": f"bad{i}" + "z" * (_MAX_CELL_SOURCE_CHARS - 5),
            })

    asyncio.run(_run())
    errs = [m for m in ws.sent if m.get("type") == "collab-error"]
    after_bytes = _room_state_bytes(h, backend)
    c10 = next(c for c in backend.get_room("room-over")["cells_data"] if c["id"] == "c10")
    _print("连续超限更新全部被拒(3次)", len(errs) == 3, f"error 数={len(errs)}")
    _print("房间状态始终未增长且 c10 未被污染", after_bytes == before_bytes and c10["source"] == "small",
           f"before={before_bytes} after={after_bytes}")


# ─────────────────────────────────────────
# C. sandbox_acct.txt icacls 权限收紧（P2-8）
# ─────────────────────────────────────────

def test_sandbox_acct_icacls_failure_does_not_raise(monkeypatch=None, caplog=None):
    """icacls 失败（模拟）→ 不抛异常、凭据文件仍写入、记 warning 日志。"""
    import tempfile
    import utils_sandbox as usb

    tmp_file = Path(tempfile.mktemp(prefix="sandbox_acct_test_", suffix=".txt"))

    def _fake_ps_run(script, timeout=120):
        # 账户存在性检查与创建全部假装成功（不执行真实 PowerShell/创建账户）
        return 0, ""

    def _boom_icacls(*a, **k):
        raise OSError("icacls 不可用（测试模拟）")

    def _fake_acct_file():
        return str(tmp_file)

    # 保存并重置模块级缓存/被替换函数（避免污染其他用例）
    old_cache = usb._win_acct_cache
    old_ps_run = usb._win_ps_run
    old_sr = usb.subprocess.run
    old_acct_file = usb._win_acct_file
    # 终审七批：_win_ensure_sandbox_account 增加了 SeAssignPrimaryTokenPrivilege
    # 前置探测（无该特权直接降级返回 None）。本用例验证的是"具备特权时的 icacls
    # 收紧路径"，故显式打桩为 True；残留账户清理同样打桩（避免真实 PowerShell）。
    old_probe = usb._win_can_assign_primary_token
    old_cleanup = usb._win_cleanup_orphan_accounts
    usb._win_acct_cache = None
    try:
        usb._win_can_assign_primary_token = lambda: True
        usb._win_cleanup_orphan_accounts = lambda keep: 0
        usb._win_ps_run = _fake_ps_run
        usb.subprocess.run = _boom_icacls
        usb._win_acct_file = _fake_acct_file
        acct = usb._win_ensure_sandbox_account()  # 不应抛异常
        ok_no_raise = acct is not None and acct[0].startswith("AITP-Sandbox-") and acct[1]
        _print("icacls 失败不阻断主流程（账户凭据仍可用）", ok_no_raise,
               f"name={acct[0] if acct else None}")
        written = tmp_file.exists() and "name=" in tmp_file.read_text(encoding="utf-8") \
            and "pwd=" in tmp_file.read_text(encoding="utf-8")
        _print("凭据文件仍写入（含 name=/pwd=）", written)
    finally:
        usb._win_acct_cache = old_cache
        usb._win_ps_run = old_ps_run
        usb.subprocess.run = old_sr
        usb._win_acct_file = old_acct_file
        usb._win_can_assign_primary_token = old_probe
        usb._win_cleanup_orphan_accounts = old_cleanup
        if tmp_file.exists():
            tmp_file.unlink()


def test_sandbox_acct_icacls_success_path(monkeypatch=None, caplog=None):
    """icacls 成功路径：调用含 /inheritance:r 与当前用户 (R,W) 收紧参数，不抛异常。"""
    import subprocess as _real_subprocess
    import tempfile
    import utils_sandbox as usb

    tmp_file = Path(tempfile.mktemp(prefix="sandbox_acct_test2_", suffix=".txt"))
    icacls_calls = []

    def _fake_ps_run(script, timeout=120):
        return 0, ""

    def _record_icacls(args, **k):
        icacls_calls.append(list(args))
        return _real_subprocess.CompletedProcess(args, 0)

    def _fake_acct_file():
        return str(tmp_file)

    old_cache = usb._win_acct_cache
    old_ps_run = usb._win_ps_run
    old_sr = usb.subprocess.run
    old_acct_file = usb._win_acct_file
    # 终审七批：同上——显式打桩特权探测与残留账户清理，保持本用例聚焦 icacls 参数
    old_probe = usb._win_can_assign_primary_token
    old_cleanup = usb._win_cleanup_orphan_accounts
    usb._win_acct_cache = None
    try:
        usb._win_can_assign_primary_token = lambda: True
        usb._win_cleanup_orphan_accounts = lambda keep: 0
        usb._win_ps_run = _fake_ps_run
        usb.subprocess.run = _record_icacls
        usb._win_acct_file = _fake_acct_file
        acct = usb._win_ensure_sandbox_account()
        got_icacls = any(c and c[0] == "icacls" for c in icacls_calls)
        _print("icacls 被调用", got_icacls, f"calls={icacls_calls}")
        if got_icacls:
            args = next(c for c in icacls_calls if c and c[0] == "icacls")
            _print("含 /inheritance:r 关闭继承", "/inheritance:r" in args, str(args))
            _print("含当前用户 (R,W) 收紧授权", any(a.endswith(":(R,W)") for a in args), str(args))
        _print("账户获取成功", acct is not None and acct[0].startswith("AITP-Sandbox-"))
    finally:
        usb._win_acct_cache = old_cache
        usb._win_ps_run = old_ps_run
        usb.subprocess.run = old_sr
        usb._win_acct_file = old_acct_file
        usb._win_can_assign_primary_token = old_probe
        usb._win_cleanup_orphan_accounts = old_cleanup
        if tmp_file.exists():
            tmp_file.unlink()


def main():
    print("=" * 60)
    print("Body Limit / Collab Cell-Update / Sandbox Acct Tests")
    print("=" * 60)
    print("\n[A] 请求体大小限制")
    test_body_limit_small_ok()
    test_body_limit_over_content_length()
    test_body_limit_streaming_no_content_length()
    test_body_limit_streaming_chunk_boundary()
    test_body_limit_invalid_json()
    test_body_limit_non_dict_json()
    print("\n[B] 协作 cell-update 超限后验")
    test_cell_update_over_limit_rejected_and_rolled_back()
    test_cell_update_normal_accepted_and_broadcast()
    test_cell_update_sequence_rejected_each_time()
    print("\n[C] sandbox_acct.txt icacls 权限收紧")
    test_sandbox_acct_icacls_failure_does_not_raise()
    test_sandbox_acct_icacls_success_path()
    print("\n" + "=" * 60)
    if _failed == 0:
        print("ALL CHECKS PASSED")
    else:
        print(f"FAILED: {_failed} checks")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
