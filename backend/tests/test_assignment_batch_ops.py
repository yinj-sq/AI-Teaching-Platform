"""作业管理批量操作与分页回归测试。

覆盖本次新增的三个功能：
- POST /admin/assignments/batch-publish：勾选作业统一发布并统一设定接收班级
  （覆盖各作业原 target_class_ids；逐作业返回结果，单个失败不影响其余）；
- POST /admin/assignments/submissions/clear-batch：按「班级 × 作业」组合一次性
  清除提交记录与批改记录（与按提交 id 的 /submissions/batch-delete 互补）；
- GET /admin/assignments?page=&page_size=：作业列表按页码分页（每页 20 条），
  前端页码导航替代原"加载更多"。

执行：cd backend && python -m pytest tests/test_assignment_batch_ops.py -q
（集成用例需本地 MongoDB，不可用时自动跳过）
"""
import pathlib
import shutil
import sys
import time
from datetime import datetime

from bson import ObjectId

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
        from database import get_db
        get_db().client.admin.command("ping")
        return True
    except Exception as e:  # pragma: no cover - 环境相关
        print(f"  [SKIP] MongoDB 不可用，跳过集成验证：{type(e).__name__}")
        return False


def _make_admin():
    """创建独立测试管理员并登录，返回 (headers, 用户名, 密码)。"""
    from auth import hash_password
    from database import get_db
    username = f"bp_admin_{int(time.time())}"
    password = "bp-pass-123456"
    get_db()["admins"].delete_many({"username": {"$regex": r"^bp_admin_"}})
    get_db()["admins"].insert_one({
        "username": username,
        "password_hash": hash_password(password),
        "token_version": 0,
        "created_at": time.time(),
    })
    return username, password


# ── 端点注册 ─────────────────────────────────────────────────────────────

def test_endpoints_registered():
    """新端点必须出现在 OpenAPI 路径表中（静态路径与动态 /{aid} 不冲突）。"""
    from main import app
    paths = app.openapi().get("paths", {})
    _check("POST /admin/assignments/batch-publish 已注册",
           "/admin/assignments/batch-publish" in paths
           and "post" in paths.get("/admin/assignments/batch-publish", {}))
    _check("POST /admin/assignments/submissions/clear-batch 已注册",
           "/admin/assignments/submissions/clear-batch" in paths
           and "post" in paths.get("/admin/assignments/submissions/clear-batch", {}))
    _check("GET /admin/assignments 支持 page/page_size 查询参数",
           "page" in str(paths.get("/admin/assignments", {}).get("get", {})))
    # 前端：分页容器与两个新按钮必须存在（防止改回"加载更多"/漏掉工具栏按钮）
    js = (PROJECT / "frontend" / "app.js").read_text(encoding="utf-8")
    _check("前端作业列表含分页容器 #assign-pager", 'id="assign-pager"' in js)
    _check("前端含批量发布按钮", "batch-pub-assign" in js)
    _check("前端含批量清除提交按钮", "clear-sub-assign" in js)
    _check("前端已移除「加载更多」", "load-more-assign" not in js)
    _check("前端批量发布调用 batch-publish 端点", "/admin/assignments/batch-publish" in js)
    _check("前端清除提交调用 clear-batch 端点", "/admin/assignments/submissions/clear-batch" in js)
    _check("前端每页条数为 20", "const PAGE_SIZE = 20;" in js)


def test_batch_publish_core_is_shared():
    """单作业发布与批量发布必须复用同一核心函数（发布保护逻辑不漂移）。"""
    import inspect
    from routers import admin_assignments_crud as crud
    src_pub = inspect.getsource(crud.publish_assignment)
    _check("publish_assignment 薄封装调用 _publish_assignment_core",
           "_publish_assignment_core" in src_pub)
    _check("_publish_assignment_core 存在", hasattr(crud, "_publish_assignment_core"))
    _check("MAX_BATCH_PUBLISH 上限已定义", getattr(crud, "MAX_BATCH_PUBLISH", 0) == 50)


# ── 集成：真实 MongoDB + TestClient（不可用时跳过） ──────────────────────

def test_batch_publish_api_flow():
    """批量发布：设定接收班级 → 逐作业发布到班级学生网盘 → 状态置 published。"""
    if not _mongodb_available():
        return
    from fastapi.testclient import TestClient
    from main import app
    from database import get_db
    db = get_db()

    admin_user, admin_pass = _make_admin()
    ts = int(time.time())
    with TestClient(app) as c:
        r = c.post("/admin/login", json={"username": admin_user, "password": admin_pass})
        _check("测试管理员登录", r.status_code == 200, f"status={r.status_code}")
        H = {"Authorization": f"Bearer {r.json()['token']}"}

        # 班级 + 2 名学生
        r = c.post("/admin/classes", json={"class_name": f"批发布测试班{ts}"}, headers=H)
        _check("创建班级", r.status_code == 200, f"status={r.status_code}")
        class_id = r.json()["id"]
        r = c.post("/admin/students/generate-codes",
                   json={"class_id": class_id, "student_count": 2}, headers=H)
        codes = r.json().get("codes", []) if r.status_code == 200 else []
        _check("生成 2 名学生", len(codes) == 2, f"生成{len(codes)}名")
        student_ids = [str(d["_id"]) for d in db["students"].find({"class_id": class_id})]

        # 两个作业（先不设接收班级）
        aids = []
        for i in (1, 2):
            r = c.post("/admin/assignments", json={
                "title": f"批发布测试作业{i}-{ts}",
                "description": "测试",
                "assignment_type": "programming",
            }, headers=H)
            _check(f"创建作业{i}", r.status_code == 200, f"status={r.status_code}")
            aids.append(r.json()["id"])

        # 校验：缺班级 → 400
        r = c.post("/admin/assignments/batch-publish",
                   json={"assignment_ids": aids}, headers=H)
        _check("缺接收班级 → 400", r.status_code == 400, f"status={r.status_code}")
        # 校验：缺作业 → 400
        r = c.post("/admin/assignments/batch-publish",
                   json={"class_ids": [class_id]}, headers=H)
        _check("缺作业列表 → 400", r.status_code == 400, f"status={r.status_code}")

        # 正常批量发布
        r = c.post("/admin/assignments/batch-publish",
                   json={"assignment_ids": aids, "class_ids": [class_id]}, headers=H)
        body = r.json() if r.status_code == 200 else {}
        _check("批量发布 → 200 且全部成功",
               r.status_code == 200 and body.get("succeeded") == 2 and body.get("failed") == 0,
               f"status={r.status_code} body={str(body)[:200]}")
        results = body.get("results", [])
        _check("逐作业结果均为 ok", len(results) == 2 and all(x.get("ok") for x in results))
        _check("每作业发布到 2 名学生",
               all(x.get("published") == 2 and x.get("total_students") == 2 for x in results),
               str(results)[:200])

        # DB 校验：状态 + 接收班级已设定
        for aid in aids:
            m = db["assignments"].find_one({"_id": ObjectId(aid)})
            _check(f"作业 {aid[:8]}… 状态为 published", m and m.get("status") == "published")
            _check(f"作业 {aid[:8]}… 接收班级已设定",
                   [str(x) for x in (m.get("target_class_ids") or [])] == [class_id])
        # 网盘校验：每个学生均有两份作业的题目文件
        for sid in student_ids:
            for aid, i in zip(aids, (1, 2)):
                f = (BACKEND.parent / "data" / "workspaces" / sid / "作业"
                     / f"批发布测试作业{i}-{ts}" / "题目.md")
                _check(f"学生网盘已收到作业{i}", f.exists(), str(f))

        # 不存在的作业 id：结果行 ok=False，不影响其余
        r = c.post("/admin/assignments/batch-publish",
                   json={"assignment_ids": ["000000000000000000000000", aids[0]],
                         "class_ids": [class_id]}, headers=H)
        body = r.json() if r.status_code == 200 else {}
        _check("含不存在作业时逐作业报告失败",
               r.status_code == 200 and body.get("failed") == 1 and body.get("succeeded") == 1
               and body["results"][0].get("ok") is False,
               str(body)[:200])

        # 清理：作业、班级（级联学生/网盘）
        for aid in aids:
            c.delete(f"/admin/assignments/{aid}", headers=H)
        c.delete(f"/admin/classes/{class_id}", headers=H)
    for sid in student_ids:
        shutil.rmtree(BACKEND.parent / "data" / "workspaces" / sid, ignore_errors=True)
    db["admins"].delete_many({"username": {"$regex": r"^bp_admin_"}})
    db["assignments"].delete_many({"title": {"$regex": r"^批发布测试作业"}})
    assert _failed == 0


def test_clear_submissions_api_flow():
    """批量清除提交：只删「所选班级 × 所选作业」交集，其他班级/作业不受影响。"""
    if not _mongodb_available():
        return
    from fastapi.testclient import TestClient
    from main import app
    from database import get_db
    db = get_db()

    admin_user, admin_pass = _make_admin()
    sub_ids_all = []
    try:
        with TestClient(app) as c:
            r = c.post("/admin/login", json={"username": admin_user, "password": admin_pass})
            _check("测试管理员登录", r.status_code == 200)
            H = {"Authorization": f"Bearer {r.json()['token']}"}

            # 两个班级（B 班用于验证隔离性），一个作业
            ts = int(time.time())
            r = c.post("/admin/classes", json={"class_name": f"清提交测试班A{ts}"}, headers=H)
            cid_a = r.json()["id"]
            r = c.post("/admin/classes", json={"class_name": f"清提交测试班B{ts}"}, headers=H)
            cid_b = r.json()["id"]
            r = c.post("/admin/assignments", json={
                "title": f"清提交测试作业{ts}", "description": "x",
                "target_class_ids": [cid_a, cid_b],
            }, headers=H)
            aid = r.json()["id"]

            # 直插提交记录：A 班 2 条（1 条带批改）、B 班 1 条
            def _ins(cid):
                doc = {
                    "assignment_id": aid, "student_id": str(ObjectId()), "class_id": cid,
                    "status": "submitted", "submitted_at": datetime.now(),
                    "files": [], "note": "", "submit_count": 1,
                }
                rid = db["submissions"].insert_one(doc).inserted_id
                sub_ids_all.append(str(rid))
                return str(rid)
            s1, s2, s3 = _ins(cid_a), _ins(cid_a), _ins(cid_b)
            db["gradings"].insert_one({
                "submission_id": s1, "score": 88, "comment": "ok",
                "graded_at": datetime.now(),
            })

            # 校验：缺班级 / 缺作业 → 400
            r = c.post("/admin/assignments/submissions/clear-batch",
                       json={"assignment_ids": [aid]}, headers=H)
            _check("缺班级 → 400", r.status_code == 400, f"status={r.status_code}")
            r = c.post("/admin/assignments/submissions/clear-batch",
                       json={"class_ids": [cid_a]}, headers=H)
            _check("缺作业 → 400", r.status_code == 400, f"status={r.status_code}")

            # 清除 A 班 × 该作业
            r = c.post("/admin/assignments/submissions/clear-batch",
                       json={"class_ids": [cid_a], "assignment_ids": [aid]}, headers=H)
            body = r.json() if r.status_code == 200 else {}
            _check("清除 → 200，删除 2 条提交 1 条批改",
                   r.status_code == 200 and body.get("deleted") == 2
                   and body.get("deleted_gradings") == 1,
                   f"status={r.status_code} body={str(body)[:150]}")
            _check("A 班提交已清除",
                   db["submissions"].count_documents({"_id": ObjectId(s1)}) == 0
                   and db["submissions"].count_documents({"_id": ObjectId(s2)}) == 0)
            _check("关联批改已清除",
                   db["gradings"].count_documents({"submission_id": s1}) == 0)
            _check("B 班提交不受影响",
                   db["submissions"].count_documents({"_id": ObjectId(s3)}) == 1)
            # 清理班级（级联）与作业
            c.delete(f"/admin/classes/{cid_a}", headers=H)
            c.delete(f"/admin/classes/{cid_b}", headers=H)
            c.delete(f"/admin/assignments/{aid}", headers=H)
    finally:
        if sub_ids_all:
            db["gradings"].delete_many({"submission_id": {"$in": sub_ids_all}})
            db["submissions"].delete_many({"_id": {"$in": [ObjectId(s) for s in sub_ids_all]}})
        db["admins"].delete_many({"username": {"$regex": r"^bp_admin_"}})
        db["classes"].delete_many({"class_name": {"$regex": r"^清提交测试班"}})
        db["assignments"].delete_many({"title": {"$regex": r"^清提交测试作业"}})
    assert _failed == 0


def test_list_pagination():
    """作业列表分页：page_size=20 时第 1 页 20 条、第 2 页余量、越界页为空。"""
    if not _mongodb_available():
        return
    from fastapi.testclient import TestClient
    from main import app
    from database import get_db
    db = get_db()

    admin_user, admin_pass = _make_admin()
    ts = int(time.time())
    try:
        with TestClient(app) as c:
            r = c.post("/admin/login", json={"username": admin_user, "password": admin_pass})
            H = {"Authorization": f"Bearer {r.json()['token']}"}

            r = c.post("/admin/classes", json={"class_name": f"分页测试班{ts}"}, headers=H)
            cid = r.json()["id"]
            # 直插 25 份挂在该班级下的作业
            docs = [{
                "title": f"分页测试作业{ts}-{i:02d}", "description": "",
                "target_class_ids": [cid], "target_student_ids": [],
                "status": "draft", "created_at": datetime.now(),
            } for i in range(25)]
            db["assignments"].insert_many(docs)

            r = c.get(f"/admin/assignments?class_id={cid}&page_size=20&page=1", headers=H)
            body = r.json() if r.status_code == 200 else {}
            _check("第 1 页 → 20 条，total=25",
                   r.status_code == 200 and len(body.get("items", [])) == 20
                   and body.get("total") == 25,
                   f"status={r.status_code} items={len(body.get('items', []))} total={body.get('total')}")
            _check("第 1 页返回页码元信息",
                   body.get("page") == 1 and body.get("page_size") == 20)
            p1_ids = {it["id"] for it in body.get("items", [])}

            r = c.get(f"/admin/assignments?class_id={cid}&page_size=20&page=2", headers=H)
            body2 = r.json() if r.status_code == 200 else {}
            _check("第 2 页 → 5 条且与第 1 页无重叠",
                   r.status_code == 200 and len(body2.get("items", [])) == 5
                   and not ({it["id"] for it in body2.get("items", [])} & p1_ids),
                   f"items={len(body2.get('items', []))}")
            r = c.get(f"/admin/assignments?class_id={cid}&page_size=20&page=9", headers=H)
            _check("越界页 → 空列表", r.status_code == 200 and r.json().get("items") == [])
            r = c.get(f"/admin/assignments?class_id={cid}&page_size=0&page=1", headers=H)
            _check("page_size=0 兼容旧全量调用", r.status_code == 200
                   and isinstance(r.json(), list) and len(r.json()) == 25)
            r = c.get(f"/admin/assignments?class_id={cid}&page_size=20&page=0", headers=H)
            _check("page=0 被拒（ge=1）", r.status_code == 422, f"status={r.status_code}")

            c.delete(f"/admin/classes/{cid}", headers=H)
    finally:
        db["assignments"].delete_many({"title": {"$regex": rf"^分页测试作业{ts}"}})
        db["admins"].delete_many({"username": {"$regex": r"^bp_admin_"}})
        db["classes"].delete_many({"class_name": {"$regex": r"^分页测试班"}})
    assert _failed == 0


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"作业管理批量操作与分页回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())
