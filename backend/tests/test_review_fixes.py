"""全面审查修复项回归测试（沙箱 frontend 拦截 / 清理排除作业目录 / usage 缓存）。"""
import os
import sys
import time
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from utils_sandbox import run_code_sandbox


# ── S1：沙箱 deny frontend / /proc ───────────────────────────────────────

def test_sandbox_blocks_frontend_write():
    """沙箱代码不得写入 frontend 目录（静态资源被篡改 = 全平台投毒）。"""
    proj = BACKEND.parent
    code = f"open(r'{proj}/frontend/evil_review.js', 'w').write('x')"
    r = run_code_sandbox(code, timeout=10)
    err = (r.get("stderr") or "") + (r.get("stdout") or "")
    assert r.get("returncode") != 0 or "PermissionError" in err or "沙箱" in err
    assert not (proj / "frontend" / "evil_review.js").exists()


def test_sandbox_blocks_proc_read():
    """沙箱代码不得读取 /proc（容器环境变量/内核信息泄露面）。"""
    code = "open('/proc/1/environ').read()"
    r = run_code_sandbox(code, timeout=10)
    err = (r.get("stderr") or "") + (r.get("stdout") or "")
    assert r.get("returncode") != 0 or "PermissionError" in err or "沙箱" in err


def test_sandbox_blocks_winapi_createprocess():
    """C 层 _winapi.CreateProcess 绕过补丁（Windows 命令执行路径）。"""
    code = "import _winapi; _winapi.CreateProcess('cmd.exe', '', None, None, 0, 0, None, None, {})"
    r = run_code_sandbox(code, timeout=10)
    err = (r.get("stderr") or "") + (r.get("stdout") or "")
    assert r.get("returncode") != 0 or "PermissionError" in err or "沙箱" in err


def test_sandbox_blocks_socket_getaddrinfo():
    """C 层 _socket.getaddrinfo 补丁（DNS 隧道外传路径）。"""
    code = "import _socket; _socket.getaddrinfo('evil.example.com', 80)"
    r = run_code_sandbox(code, timeout=10)
    err = (r.get("stderr") or "") + (r.get("stdout") or "")
    assert r.get("returncode") != 0 or "PermissionError" in err or "沙箱" in err


def test_sandbox_normal_code_still_runs():
    """正常代码不受影响。"""
    r = run_code_sandbox("print(6 * 7)", timeout=10)
    assert "42" in (r.get("stdout") or "")


# ── M4：网盘清理排除"作业"目录 ─────────────────────────────────────────

def test_cleanup_skips_homework_dir(monkeypatch, tmp_path):
    from routers import admin_workspace as aw

    # 构造目录：学生目录下有 作业/（保留）与 其他/（清理）
    student_dir = tmp_path / "stu1"
    hw = student_dir / "作业" / "131_abc"
    hw.mkdir(parents=True)
    other = student_dir / "其他"
    other.mkdir(parents=True)
    old = time.time() - 31 * 86400  # 31 天前
    hw_file = hw / "answer.py"
    other_file = other / "note.txt"
    hw_file.write_text("x = 1")
    other_file.write_text("y")
    os.utime(hw_file, (old, old))
    os.utime(other_file, (old, old))

    monkeypatch.setattr(aw, "BASE", tmp_path)

    class FakeSettings:
        def get(self, key, default=None):
            return 30

    class FakeDb:
        def __getitem__(self, name):
            if name == aw.SETTINGS_COLL:
                return type("C", (), {
                    "find_one_and_update": lambda *a, **k: FakeSettings(),
                })()
            raise KeyError(name)

    result = aw._run_cleanup(FakeDb(), dry_run=False)

    assert hw_file.exists()      # 作业目录文件保留
    assert not other_file.exists()  # 其他目录老文件被清理
    assert result["files_count"] == 1


# ── usage/overview 60s 缓存 ──────────────────────────────────────────────

def test_validate_upstream_url_blocks_loopback_and_metadata():
    """S1：上游 URL 校验拒绝回环/链路本地/云元数据；放行内网私有 IP 与公网。"""
    from routers.proxy_common import _validate_upstream_url

    for bad in (
        "http://127.0.0.1:8000",
        "http://localhost/v1",
        "http://localhost.localdomain/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/v1",
    ):
        try:
            _validate_upstream_url(bad)
            assert False, f"应拒绝: {bad}"
        except Exception as e:
            assert getattr(e, "status_code", None) == 400, f"{bad} -> {e}"

    # 内网私有 IP 放行（学校内网聚合平台合法部署）
    for good in (
        "http://10.0.0.5:8080",
        "http://192.168.1.100/v1",
        "http://172.16.0.10:9000",
    ):
        _validate_upstream_url(good)  # 不抛异常即通过


def test_validate_upstream_url_blocks_private_dns_resolution(monkeypatch):
    """S1：主机名 DNS 解析到回环地址时拒绝。"""
    from routers import proxy_common

    def fake_getaddrinfo(host, port, type=None):
        return [(2, 1, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(proxy_common.socket, "getaddrinfo", fake_getaddrinfo)
    try:
        proxy_common._validate_upstream_url("http://evil.example.com")
        assert False, "应拒绝解析到回环的主机名"
    except Exception as e:
        assert getattr(e, "status_code", None) == 400


def test_task_cancelled_not_overwritten(monkeypatch):
    """S3：任务取消后 _runner 不得把状态覆盖回 done。"""
    import time as _t
    import tasks

    class FakeTaskCollection:
        def __init__(self):
            self.docs = []

        def find_one(self, q, projection=None):
            for d in self.docs:
                if d["_id"] == q.get("_id"):
                    return dict(d)
            return None

        def update_one(self, q, upd):
            for d in self.docs:
                if d["_id"] == q.get("_id"):
                    d.update(upd.get("$set", {}))
                    break

        def insert_one(self, doc):
            self.docs.append(dict(doc))

    class FakeTaskDb:
        def __getitem__(self, name):
            if name != tasks._TASK_COLLECTION:
                raise KeyError(name)
            return FakeTaskCollection()

    coll = FakeTaskCollection()
    monkeypatch.setattr(tasks, "_db", lambda: type("DB", (), {"__getitem__": lambda s, n: coll})())
    # 模拟任务函数执行完毕后才发现已被取消：提交一个先置 cancelled 再返回的任务
    def fn(tid):
        coll.update_one({"_id": tid}, {"$set": {"status": "cancelled"}})
        return {"x": 1}

    tid = tasks.submit_task(fn)
    _t.sleep(1.0)  # 等待线程池执行完成
    doc = coll.find_one({"_id": tid})
    assert doc is not None
    assert doc.get("status") == "cancelled", f"状态被 _runner 覆盖: {doc.get('status')}"


def test_excel_safe_cell_value_tab_cr():
    """建议7：\\t / \\r 前缀同样加 ' 防公式注入。"""
    from services.excel_handler import _safe_cell_value

    assert _safe_cell_value("\t=CMD|calc") == "'\t=CMD|calc"
    assert _safe_cell_value("\r=HYPERLINK(\"http://evil\")") == "'\r=HYPERLINK(\"http://evil\")"
    assert _safe_cell_value("正常文本") == "正常文本"
    assert _safe_cell_value(123) == 123


def test_is_platform_proxy_url():
    """遗留4：/v1/ 子串误判修复——外链含 /v1/ 也应改写，平台代理路径跳过。"""
    from routers.proxy_common import _is_platform_proxy_url, _rewrite_external_urls

    # 平台自身代理/raw 链接 → 跳过改写
    assert _is_platform_proxy_url("https://host.example.com/v1/download?url=xxx")
    assert _is_platform_proxy_url("https://host.example.com/student/workspace/raw?path=x")
    # 外链即使含 /v1/ 也要改写
    assert not _is_platform_proxy_url("https://cdn.example.com/v1/media.mp4")
    assert not _is_platform_proxy_url("https://api.example.com/v1/files/123")

    obj = {"url": "https://cdn.example.com/v1/media.mp4",
           "skip": "http://host/student/workspace/raw?path=x"}
    _rewrite_external_urls(obj)
    assert obj["url"].startswith("/v1/download?url=")  # 外链被改写
    assert obj["skip"].startswith("http://host/student/workspace/raw")  # 平台链接保留


def test_sandbox_rate_mongodb_counter():
    """遗留8b：沙箱限流 MongoDB 原子计数跨 worker 精确（上限 3）。"""
    from utils_sandbox import check_sandbox_rate

    class FakeRateCollection:
        def __init__(self):
            self.docs = {}

        def _key(self, q):
            # 忽略 minute_key（测试跨分钟边界稳定），按学生聚合
            return q.get("student_id")

        def find_one_and_update(self, q, upd, upsert=False, return_document=None):
            key = self._key(q)
            doc = self.docs.get(key, {"count": 0})
            doc["count"] = doc.get("count", 0) + upd.get("$inc", {}).get("count", 0)
            self.docs[key] = doc
            return doc

        def update_one(self, q, upd):
            key = self._key(q)
            doc = self.docs.get(key, {"count": 0})
            doc["count"] = doc.get("count", 0) + upd.get("$inc", {}).get("count", 0)
            self.docs[key] = doc

    class FakeDb:
        def __init__(self):
            self._rate = FakeRateCollection()  # 单例缓存（否则计数丢失）

        def __getitem__(self, name):
            if name == "rate_limits":
                return self._rate
            raise KeyError(name)

    db = FakeDb()
    import utils_sandbox
    import database as _database
    import unittest.mock as mock
    with mock.patch.object(_database, "get_db", lambda: db):
        for i in range(3):
            check_sandbox_rate("stu1", max_per_minute=3)  # 前 3 次放行
        try:
            check_sandbox_rate("stu1", max_per_minute=3)
            assert False, "第 4 次应超限"
        except PermissionError:
            pass  # 超限 ✓


def test_sandbox_rate_rollback_after_limit(monkeypatch):
    """遗留8b：超限时占位回滚（计数不漂移）。"""
    from utils_sandbox import check_sandbox_rate
    import database as _database
    import unittest.mock as mock

    state = {"count": 0}

    class FakeRateCollection:
        def find_one_and_update(self, q, upd, upsert=False, return_document=None):
            state["count"] += 1
            return {"count": state["count"]}

        def update_one(self, q, upd):
            state["count"] += upd.get("$inc", {}).get("count", 0)

    class FakeDb:
        def __init__(self):
            self._rate = FakeRateCollection()

        def __getitem__(self, name):
            if name == "rate_limits":
                return self._rate
            raise KeyError(name)

    _fake_db = FakeDb()  # 单例：lambda 每次调用不得新建（否则计数丢失）
    with mock.patch.object(_database, "get_db", lambda: _fake_db):
        for i in range(20):
            check_sandbox_rate("stu1", max_per_minute=20)
        try:
            check_sandbox_rate("stu1", max_per_minute=20)
            assert False, "第 21 次应超限"
        except PermissionError:
            pass
        # 超限后回滚：最终计数 = 20（预占 21 后回滚 1）
        assert state["count"] == 20, f"计数漂移: {state['count']}"


def test_usage_overview_cached(monkeypatch):
    from routers import admin_usage

    calls = {"n": 0}

    class FakeCollection:
        def count_documents(self, *a, **k):
            calls["n"] += 1
            return 10

        def aggregate(self, pipeline, **k):
            calls["n"] += 1
            # overview 的聚合均以 $group 结尾 → 返回空迭代（0 结果路径）
            return iter([])

    class FakeDb:
        def __getitem__(self, name):
            if name in ("classes", "students", "usage_logs"):
                return FakeCollection()
            raise KeyError(name)

    # 每次调用直接走缓存层（函数内 TTLCache 为模块级，先清空）
    admin_usage._overview_cache.invalidate("overview")
    db = FakeDb()
    r1 = admin_usage.overview(database=db, _={})
    first_count = calls["n"]
    assert r1["total_classes"] == 10

    r2 = admin_usage.overview(database=db, _={})
    assert calls["n"] == first_count  # 第二次命中缓存，无新 DB 调用
    assert r2["total_tokens"] == 0
