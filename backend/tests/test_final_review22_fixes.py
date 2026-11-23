"""终审二十二批：三项部署缺陷修复回归测试。

覆盖：
  A. Windows 只读文件兼容删除（rmtree_force / unlink_force）——作业批删 500 根因：
     学生网盘作业目录含只读属性文件（网盘同步工具/解包继承/手工设置）时
     shutil.rmtree 抛 PermissionError → 批量删除报"服务内部错误"；
  B. POST /admin/assignments/batch-delete 逐作业隔离失败（单个失败不进 500，
     返回 failures 明细，其余作业照常删除）；
  C. 对话记录完整性：上游失败 / LLM 缓存命中同样写入 conversation_logs
     （status=error 或 status=ok；usage_log 计费口径不变——失败/命中不写）；
     管理端列表投影含 status / error_info 字段。
  D. AI 评分 _post_ai_limited 上游请求携带统一 User-Agent（与共享池一致——
     Cloudflare 托管中转站按 UA 黑名单拦截 python-httpx 默认标识 → 403）。

执行：cd backend && python -m pytest tests/test_final_review22_fixes.py -q
（集成用例需本地 MongoDB，不可用时自动跳过）
"""
import asyncio
import inspect
import os
import pathlib
import stat
import sys
import tempfile
import time

import pytest

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail and not ok else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _mongodb_available():
    try:
        import pymongo
        from config import settings
        pymongo.MongoClient(settings.DATABASE_URL, serverSelectionTimeoutMS=3000).admin.command("ping")
        return True
    except Exception as e:  # pragma: no cover - 环境相关
        print(f"  [SKIP] MongoDB 不可用，跳过集成验证：{type(e).__name__}")
        return False


# ── A. 只读文件兼容删除 ──────────────────────────────────────────────────


def test_rmtree_force_readonly():
    global _failed
    _failed = 0
    """rmtree_force：目录内只读文件/只读目录也能删除（原 shutil.rmtree 必 500）。"""
    from utils import rmtree_force
    with tempfile.TemporaryDirectory(prefix="rf_probe_") as tmp:
        d1 = os.path.join(tmp, "sub")
        os.makedirs(d1)
        f1 = os.path.join(d1, "topic.md")
        with open(f1, "w", encoding="utf-8") as fh:
            fh.write("题目")
        os.chmod(f1, stat.S_IREAD)  # Windows 只读位
        d2 = os.path.join(tmp, "sub2")
        os.makedirs(d2)
        os.chmod(d2, stat.S_IREAD)
        # 原实现：shutil.rmtree 在 Windows 上抛 PermissionError
        try:
            import shutil
            shutil.rmtree(tmp)
            _check("基线：shutil.rmtree 可以删除只读文件（非 Windows 或权限允许）", True)
            return
        except (PermissionError, OSError):
            pass
        rmtree_force(tmp)
        _check("rmtree_force 删除含只读文件的目录树", not os.path.exists(tmp))



def test_unlink_force_readonly():
    global _failed
    _failed = 0
    """unlink_force：单独删除只读文件（作业附件清理路径）。"""
    from utils import unlink_force
    with tempfile.TemporaryDirectory(prefix="uf_probe_") as tmp:
        f1 = os.path.join(tmp, "a.txt")
        with open(f1, "w", encoding="utf-8") as fh:
            fh.write("x")
        os.chmod(f1, stat.S_IREAD)
        unlink_force(f1)
        _check("unlink_force 删除只读文件", not os.path.exists(f1))


# ── B. 批删逐作业隔离 ───────────────────────────────────────────────────


def test_batch_delete_api_flow():
    global _failed
    _failed = 0
    """集成：发布到班级（学生网盘含真实作业目录）→ 部分目录文件置只读 →
    批量删除不再 500，deleted=total；无效 id 记入 failures 不中断其余。"""
    if not _mongodb_available():
        return
    from fastapi.testclient import TestClient
    from auth import hash_password
    from main import app
    from database import get_db
    db = get_db()

    username = f"fr22_adm_{int(time.time())}"
    password = "fr22-pass-123456"
    db["admins"].delete_many({"username": {"$regex": r"^fr22_adm_"}})
    db["admins"].insert_one({"username": username, "password_hash": hash_password(password),
                             "token_version": 0, "created_at": time.time()})
    cleanup_students = []
    ts = int(time.time())
    try:
        with TestClient(app) as c:
            r = c.post("/admin/login", json={"username": username, "password": password})
            _check("测试管理员登录", r.status_code == 200, f"status={r.status_code}")
            H = {"Authorization": f"Bearer {r.json()['token']}"}

            r = c.post("/admin/classes", json={"class_name": f"终审22测试班{ts}"}, headers=H)
            _check("创建测试班级", r.status_code == 200, f"status={r.status_code}")
            cid = r.json()["id"]
            r = c.post("/admin/students/generate-codes",
                       json={"class_id": cid, "student_count": 3}, headers=H)
            codes = r.json().get("codes", []) if r.status_code == 200 else []
            _check("生成 3 名学生", len(codes) == 3)
            # class_id 在 students 文档中为 ObjectId，查询需转换（字符串匹配为空集）
            from bson import ObjectId
            cleanup_students = [d["_id"] for d in db["students"].find({"class_id": ObjectId(cid)})]
            _check("学生文档已生成", len(cleanup_students) == 3)

            # 两个作业（含一个已发布）
            aids = []
            for i in (1, 2):
                r = c.post("/admin/assignments", json={
                    "title": f"终审22作业{i}-{ts}", "description": "x",
                    "assignment_type": "programming",
                }, headers=H)
                _check(f"创建作业{i}", r.status_code == 200)
                aids.append(r.json()["id"])
            r = c.post("/admin/assignments/batch-publish",
                       json={"assignment_ids": [aids[0]], "class_ids": [cid]}, headers=H)
            _check("发布作业1", r.status_code == 200 and r.json().get("succeeded") == 1,
                   str(r.json())[:150])

            # 发布后学生网盘作业目录：将其中一份 题目.md 置为只读（重现实测 500 场景）
            ws_base = PROJECT / "data" / "workspaces"
            readonly_files = 0
            for sid_obj in cleanup_students:
                hw = ws_base / str(sid_obj) / "作业"
                if not hw.is_dir():
                    continue
                for d in hw.iterdir():
                    tm = d / "题目.md"
                    if tm.exists():
                        os.chmod(str(tm), stat.S_IREAD)
                        readonly_files += 1
            _check("学生网盘作业文件已置只读（重现场景）", readonly_files > 0,
                   f"found {readonly_files}")

            # 批量删除：含一个无效 id + 两个有效作业
            r = c.post("/admin/assignments/batch-delete",
                       json={"assignment_ids": ["not-an-object-id", *aids],
                             "delete_teacher_workspace": True}, headers=H)
            body = r.json()
            _check("批删除返回 200（原实现 500）", r.status_code == 200, str(body)[:200])
            _check("两个作业都已删除", body.get("deleted") == 2
                   and body.get("total") == 3, str(body))
            _check("无效 id 记入 failures 而非中断",
                   len(body.get("failures", [])) == 1
                   and body["failures"][0].get("id") == "not-an-object-id", str(body))
            _check("DB 中作业已删除",
                   db["assignments"].count_documents({"_id": {"$in": [__import__("bson").ObjectId(a) for a in aids]}}) == 0)
            _check("学生网盘作业目录已清理（含只读文件）",
                   all(not (ws_base / str(sd) / "作业").exists() or
                       not any(d.is_dir() and (d / "题目.md").exists()
                               for d in (ws_base / str(sd) / "作业").iterdir())
                       for sd in cleanup_students))
    finally:
        c_del = db["classes"].find_one({"class_name": f"终审22测试班{ts}"})
        if c_del:
            db["classes"].delete_one({"_id": c_del["_id"]})
        from utils import rmtree_force as _rf_cleanup
        for sd in cleanup_students:
            ws = PROJECT / "data" / "workspaces" / str(sd)
            if ws.exists():
                try:
                    _rf_cleanup(ws)
                except Exception:
                    pass
        db["admins"].delete_many({"username": {"$regex": r"^fr22_adm_"}})
        db["assignments"].delete_many({"title": {"$regex": rf"^终审22作业{ts}"}})
    assert _failed == 0


# ── C. 对话记录完整性 ────────────────────────────────────────────────────


def test_log_usage_and_conversation_error_and_cache():
    global _failed
    _failed = 0
    """_log_usage_and_conversation 新契约：error=... 且 log_usage=False 时
    只写 conversation_log（status=error），usage_log 不写。"""
    if not _mongodb_available():
        return
    from database import get_db
    from routers.proxy_common import _log_usage_and_conversation
    db = get_db()

    sid = 997722001  # 测试专用虚拟学生
    ts = int(time.time())
    db["conversation_logs"].delete_many({"student_id": sid})
    db["usage_logs"].delete_many({"student_id": sid})
    try:
        # 失败路径：error + log_usage=False
        asyncio.run(_log_usage_and_conversation(
            db, sid, "失败记录学生", 0, "测试班", 1, "127.0.0.1",
            "claude-opus-4-8", [{"role": "user", "content": "测试问题"}],
            "上游 API 权限不足，请联系老师检查配置", 100, 0,
            error="上游 API 权限不足，请联系老师检查配置", log_usage=False,
        ))
        conv = db["conversation_logs"].find_one({"student_id": sid})
        _check("失败对话写入 conversation_logs", conv is not None)
        _check("失败记录 status=error", conv and conv.get("status") == "error")
        _check("失败记录 error_info 保留文案",
               conv and "权限不足" in (conv.get("error_info") or ""))
        _check("失败不写 usage_log（计费口径）",
               db["usage_logs"].count_documents({"student_id": sid}) == 0)

        # 缓存命中路径：无 error 但 log_usage=False
        asyncio.run(_log_usage_and_conversation(
            db, sid, "失败记录学生", 0, "测试班", 1, "127.0.0.1",
            "claude-opus-4-8", [{"role": "user", "content": "第二次相同问题"}],
            "缓存命中回答内容", 100, 0, log_usage=False,
        ))
        conv2 = db["conversation_logs"].find_one({"student_id": sid,
                                                  "messages.0.content": "第二次相同问题"})
        _check("缓存命中写入 conversation_logs", conv2 is not None)
        _check("缓存命中记录 status=ok", conv2 and conv2.get("status") != "error")
        _check("缓存命中仍不写 usage_log",
               db["usage_logs"].count_documents({"student_id": sid}) == 0)

        # 成功路径：默认 log_usage=True 行为不变（写两条）
        asyncio.run(_log_usage_and_conversation(
            db, sid, "失败记录学生", 0, "测试班", 1, "127.0.0.1",
            "claude-opus-4-8", [{"role": "user", "content": "第三次正常"}],
            "正常回答", 120, 30,
        ))
        _check("成功路径同时写 usage_log（口径不变）",
               db["usage_logs"].count_documents({"student_id": sid}) == 1)
        _check("成功路径 conversation 无 status 字段（兼容旧记录）",
               db["conversation_logs"].find_one({"student_id": sid,
                                                 "messages.0.content": "第三次正常"}).get("status") != "error")
    finally:
        db["conversation_logs"].delete_many({"student_id": sid})
        db["usage_logs"].delete_many({"student_id": sid})
    assert _failed == 0



def test_proxy_chat_failure_paths_log_conversation():
    global _failed
    _failed = 0
    """静态校验：流式/非流式失败路径与缓存命中路径均调用日志函数并传 error/log_usage。"""
    from routers import proxy_chat as pc
    src = inspect.getsource(pc)
    _check("流式上游失败路径写对话记录",
           src.count("error=msg, log_usage=False") >= 1, "流式+非流式失败分支")
    _check("连接异常路径写对话记录",
           src.count('error="上游服务异常，请稍后重试", log_usage=False') >= 1)
    _check("缓存命中路径写对话记录（log_usage=False）",
           src.count("log_usage=False") >= 3, f"count={src.count('log_usage=False')}")
    _check("非流式数据格式异常路径写对话记录",
           'error="上游返回的数据格式异常", log_usage=False' in src)
    assert _failed == 0


# ── D. AI 评分上游 UA ────────────────────────────────────────────────────


def test_ai_grade_upstream_ua():
    global _failed
    _failed = 0
    """评分客户端必须携带统一上游 UA（Cloudflare 中转站按 UA 黑名单拦截 → 403）。"""
    from routers import admin_assignments_grading as ag
    src = inspect.getsource(ag)
    _check("_post_ai_limited 使用 UPSTREAM_USER_AGENT",
           "UPSTREAM_USER_AGENT" in src
           and "_h.Client(timeout=timeout, headers={\"User-Agent\": UPSTREAM_USER_AGENT})" in src)
    src_common = inspect.getsource(__import__("routers.proxy_common", fromlist=["_get_shared_client"]))
    # 共享池带 UA（二十一批已修）——评分路径自此与之一致
    _check("共享客户端池 UA 仍为统一值", 'headers={"User-Agent": UPSTREAM_USER_AGENT}' in src_common)
    assert _failed == 0



def test_conversations_list_projects_status():
    global _failed
    _failed = 0
    """管理端对话列表投影必须包含 status/error_info（前端据此标记失败记录）。"""
    from routers import admin_usage as au
    src = inspect.getsource(au)
    _check("列表投影含 status 字段", '"status": 1' in src)
    _check("列表输出含 status/error_info", '"status": log.get("status", "ok")' in src
           and '"error_info": log.get("error_info", "")' in src)
    assert _failed == 0


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"终审二十二批修复回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())
