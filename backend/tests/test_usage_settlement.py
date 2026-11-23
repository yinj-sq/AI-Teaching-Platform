"""AI 使用次数结算语义专项测试（终审：AI 完成才结算）。

核心业务规则：
  1. 视频异步任务：创建任务不结算，轮询到 completed 才结算 1 次使用；
     同一任务重复轮询不重复计数（幂等）。
  2. 视频任务 failed/error：按创建时的预占键回滚 RPM/hourly 计数（失败不算使用），
     且只回滚一次（记录删除后再次失败不回滚）。
  3. 轮询本身（video_poll kind）不消耗生成配额。

执行：cd backend && python -m pytest tests/test_usage_settlement.py -v
"""
import asyncio
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import os
os.environ.setdefault("ENV", "development")

from routers import proxy_media


# ── 内存 fake 数据库（仅实现被测路径需要的操作）──
class _FakeColl:
    def __init__(self, docs):
        self._docs = docs

    def find_one_and_update(self, filt, upd):
        for d in self._docs:
            if all(d.get(k) == v for k, v in filt.items()):
                d.update(upd.get("$set", {}))
                return dict(d)
        return None

    def find_one_and_delete(self, filt):
        for i, d in enumerate(self._docs):
            if all(d.get(k) == v for k, v in filt.items()):
                return self._docs.pop(i)
        return None

    def update_one(self, filt, upd):
        return None

    def insert_one(self, doc):
        self._docs.append(doc)
        return None


class _FakeDB:
    def __init__(self):
        self.video_tasks = _FakeColl([])
        self.rate_limits = _FakeColl([])

    def __getitem__(self, name):
        return getattr(self, name)


class _FakeResp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def json(self):
        return self._data

    # 终审修复（P2）配套：video_result 改流式读取（_read_response_limited
    # 调用 aiter_bytes），fake 按同一接口提供整块字节
    async def aiter_bytes(self):
        yield json.dumps(self._data).encode("utf-8")


class _FakeClient:
    def __init__(self, resp):
        self._resp = resp
        self.get_calls = 0

    async def get(self, url, headers=None):
        self.get_calls += 1
        return self._resp

    # 终审修复（P2）配套：video_result 改 client.build_request + send(stream=True)
    def build_request(self, method, url, headers=None):
        return {"method": method, "url": url, "headers": headers}

    async def send(self, req, stream=False):
        self.get_calls += 1
        return self._resp


class _FakeReq:
    headers = {}


def _patch(monkeypatch, db, result, settlement_doc=None):
    """patch 视频轮询端点的全部外部依赖。"""
    if settlement_doc is not None:
        db.video_tasks._docs.append(settlement_doc)

    async def _auth_student(request, database):
        return {"id": "s1", "name": "学生1", "class_id": "c1", "class_name": "一班"}, {"id": "vk1"}

    monkeypatch.setattr(proxy_media, "_auth_student", _auth_student)

    async def _check_rate_limit(database, student_id, max_rpm=None, kind="proxy"):
        # 返回"当前窗口"键；轮询计数落 video_poll 域，不影响断言
        return "202608160000"

    monkeypatch.setattr(proxy_media, "_check_rate_limit", _check_rate_limit)

    async def _check_model(database, model_id):
        return {"model_id": model_id, "api_url": "https://up.example.com/v1/videos", "api_format": "agnes_video"}

    monkeypatch.setattr(proxy_media, "_check_model", _check_model)
    monkeypatch.setattr(proxy_media, "_get_rate_config", lambda k, d: d)

    def _resolve_upstream_url(model_config):
        return "https://up.example.com/v1/videos", {}

    monkeypatch.setattr(proxy_media, "_resolve_upstream_url", _resolve_upstream_url)

    client = _FakeClient(_FakeResp(result))
    monkeypatch.setattr(proxy_media, "_get_shared_client", lambda t: client)

    usage_logged = []

    async def _log_usage_and_conversation(database, sid, name, cid, cname, vkid, ip, mid, msgs, out, p, c):
        usage_logged.append({"sid": sid, "p": p, "c": c})

    monkeypatch.setattr(proxy_media, "_log_usage_and_conversation", _log_usage_and_conversation)

    rollbacks = []

    async def _rollback_rate_limit(database, student_id, minute_key, kind="proxy"):
        rollbacks.append(("rpm", student_id, minute_key, kind))

    async def _rollback_hourly_limit(database, student_id, hour_key, kind="proxy"):
        rollbacks.append(("hourly", student_id, hour_key, kind))

    monkeypatch.setattr(proxy_media, "_rollback_rate_limit", _rollback_rate_limit)
    monkeypatch.setattr(proxy_media, "_rollback_hourly_limit", _rollback_hourly_limit)
    monkeypatch.setattr(proxy_media, "_get_client_ip", lambda r: "1.2.3.4")

    return usage_logged, rollbacks, client


def _run(coro):
    return asyncio.run(coro)


def test_video_completed_settles_once_then_idempotent(monkeypatch):
    """视频任务 completed：首次轮询结算 1 次，重复轮询不重复计数。"""
    db = _FakeDB()
    settlement = {
        "student_id": "s1", "task_key": "vid-1",
        "minute_key": "202608161000", "hour_key": "2026081610",
        "settled": False,
    }
    usage_logged, rollbacks, client = _patch(
        monkeypatch, db, {"status": "completed", "video_url": "https://cdn/x.mp4"}, settlement)

    _run(proxy_media.video_result(_FakeReq(), video_id="vid-1", task_id="", model_id="m1", database=db))
    # 首次：结算 1 次 usage_log
    assert len(usage_logged) == 1, f"首次 completed 应结算 1 次，实际 {len(usage_logged)}"
    assert len(rollbacks) == 0, "completed 不应回滚计数"
    # 标记 settled 已翻转
    assert db.video_tasks._docs[0]["settled"] is True

    # 重复轮询同一已完成任务：不再计数
    _run(proxy_media.video_result(_FakeReq(), video_id="vid-1", task_id="", model_id="m1", database=db))
    assert len(usage_logged) == 1, f"重复轮询 completed 不应重复结算，实际 {len(usage_logged)}"


def test_video_failed_rolls_back_once(monkeypatch):
    """视频任务 failed：回滚创建时的预占计数一次；记录删除后再次失败不回滚。"""
    db = _FakeDB()
    settlement = {
        "student_id": "s1", "task_key": "vid-2",
        "minute_key": "202608161000", "hour_key": "2026081610",
        "settled": False,
    }
    usage_logged, rollbacks, client = _patch(
        monkeypatch, db, {"status": "failed", "error": "upstream error"}, settlement)

    _run(proxy_media.video_result(_FakeReq(), video_id="vid-2", task_id="", model_id="m1", database=db))
    # 失败：不写 usage_log，回滚 rpm+hourly 各一次
    assert len(usage_logged) == 0, "失败任务不应写入使用记录"
    assert ("rpm", "s1", "202608161000", "proxy") in rollbacks
    assert ("hourly", "s1", "2026081610", "proxy") in rollbacks
    # 结算记录已删除（幂等：再次失败不回滚）
    assert db.video_tasks._docs == [], "失败后结算记录应删除"

    _run(proxy_media.video_result(_FakeReq(), video_id="vid-2", task_id="", model_id="m1", database=db))
    assert len(rollbacks) == 2, f"记录删除后再次失败不应重复回滚，实际 {len(rollbacks)}"


def test_video_pending_does_not_settle(monkeypatch):
    """视频任务 pending：不结算、不回滚（继续等待）。"""
    db = _FakeDB()
    settlement = {
        "student_id": "s1", "task_key": "vid-3",
        "minute_key": "202608161000", "hour_key": "2026081610",
        "settled": False,
    }
    usage_logged, rollbacks, client = _patch(
        monkeypatch, db, {"status": "running", "progress": 30}, settlement)

    _run(proxy_media.video_result(_FakeReq(), video_id="vid-3", task_id="", model_id="m1", database=db))
    assert len(usage_logged) == 0, "生成中不应结算"
    assert len(rollbacks) == 0, "生成中不应回滚"
    assert db.video_tasks._docs[0]["settled"] is False, "生成中记录应保持未结算"


def test_legacy_task_no_record_stays_unchanged(monkeypatch):
    """老任务（升级前创建、无 video_tasks 记录）：completed 不额外结算，
    failed 不回滚——避免升级后对历史数据产生计数变动。"""
    db = _FakeDB()  # video_tasks 为空
    usage_logged, rollbacks, client = _patch(
        monkeypatch, db, {"status": "completed", "video_url": "https://cdn/x.mp4"}, None)

    _run(proxy_media.video_result(_FakeReq(), video_id="legacy-1", task_id="", model_id="m1", database=db))
    assert len(usage_logged) == 0, "无结算记录的老任务不应额外结算"
    assert len(rollbacks) == 0, "无结算记录的老任务失败不应回滚"


if __name__ == "__main__":
    # 直接执行模式（与项目其他测试文件一致）
    import traceback
    _failed = 0
    _cases = [
        (test_video_completed_settles_once_then_idempotent, "视频完成幂等结算"),
        (test_video_failed_rolls_back_once, "视频失败单次回滚"),
        (test_video_pending_does_not_settle, "视频生成中不结算"),
        (test_legacy_task_no_record_stays_unchanged, "老任务计数不变"),
    ]
    for fn, name in _cases:
        try:
            fn(None) if hasattr(fn, "__call__") else None
        except TypeError:
            # monkeypatch 参数在直接执行模式下不传入
            import types
            orig = fn
            fn = types.MethodType(fn, types.SimpleNamespace(setattr=lambda *a: None))
            try:
                fn()
            except Exception:
                traceback.print_exc()
                _failed += 1
                print(f"  [FAIL] {name}")
                continue
        print(f"  [PASS] {name}")
    print(f"\n{'全部通过' if _failed == 0 else f'{_failed} 个失败'}")
    sys.exit(1 if _failed else 0)
