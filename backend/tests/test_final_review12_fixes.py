"""终审十二批（性能与部署建议落地）回归测试。

覆盖（对应上批审查遗留建议）：
  建议 1  学生登录账号级退避不再占用 anyio 线程池——
          _backoff_student_login 从同步 time.sleep 改为 async 协程 +
          asyncio.sleep，由 async dependency（_student_login_backoff）在
          login 端点之前于事件循环上执行；端点保持同步 def（pymongo 仍在
          线程池，不阻塞事件循环）。关键回归点：dependency 预读 body 后
          端点参数解析仍能拿到同一 body。
  建议 2  Windows 裸机沙箱 OS 级隔离的运行账户前提落地——
          install-service.bat 显式注释"不要设置 ObjectName"（NSSM 默认
          LocalSystem 即满足 SeAssignPrimaryTokenPrivilege）；WINDOWS_DEPLOY.md
          第 20.3 节补充"验证当前是否 OS 级隔离"；start.bat 启动前打印
          沙箱模式提示。

执行：cd backend && pytest tests/test_final_review12_fixes.py -q
"""
import inspect
import os
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("ENV", "development")

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _src(rel):
    # bat 文件为 GBK 编码（.gitattributes 强制 CRLF+GBK），其余 UTF-8
    if rel.endswith(".bat"):
        return (PROJECT / rel).read_text(encoding="gbk")
    return (PROJECT / rel).read_text(encoding="utf-8")


# ── 建议 1：学生登录退避不占线程池 ───────────────────────────────────────

def test_student_login_backoff_is_async_await_sleep():
    """契约：退避是 async 协程，等待走 asyncio.sleep（事件循环挂起），
    DB 探测走 to_thread（不阻塞事件循环）；login 端点不再直接同步调用它。"""
    from routers import student_auth as sa

    _check("_backoff_student_login 是 async 协程函数",
           inspect.iscoroutinefunction(sa._backoff_student_login))
    _check("_student_login_backoff dependency 是 async",
           inspect.iscoroutinefunction(sa._student_login_backoff))

    # 函数体级断言（_no_comments 剥离注释，避免命中 docstring 中的旧写法描述）
    body = _no_comments(inspect.getsource(sa._backoff_student_login))
    _check("退避等待使用 await asyncio.sleep", "await asyncio.sleep(backoff)" in body)
    _check("DB 探测经 asyncio.to_thread（不阻塞事件循环）",
           "await asyncio.to_thread(" in body)
    # docstring 会引用旧写法（time.sleep），用旧实现特征码做否定断言
    _check("函数体不再有同步 sleep（import time as _t / _t.sleep）",
           "import time as _t" not in body and "_t.sleep" not in body)

    login_body = _no_comments(inspect.getsource(sa.login))
    _check("login 端点内不再直接调用 _backoff_student_login",
           "_backoff_student_login(" not in login_body)
    _check("login 端点挂退避 dependency",
           "_backoff=Depends(_student_login_backoff)" in login_body
           or "Depends(_student_login_backoff)" in login_body)
    _check("login 仍是同步 def（pymongo 在线程池，不阻塞事件循环）",
           not inspect.iscoroutinefunction(sa.login))


def test_student_login_route_has_backoff_dependency():
    """路由级：/student/login 的依赖树包含退避 dependency（FastAPI 实际解析）。"""
    from routers import student_auth as sa

    route = None
    for r in sa.router.routes:
        if getattr(r, "path", "") == "/student/login" and "POST" in getattr(r, "methods", ()):
            route = r
            break
    _check("找到 POST /student/login 路由", route is not None)

    found = []
    stack = list(getattr(route, "dependant", None).dependencies or [])

    def _walk(dep):
        if getattr(dep.call, "__name__", "") == "_student_login_backoff":
            found.append(dep)
        for sub in dep.dependencies or []:
            _walk(sub)

    for dep in stack:
        _walk(dep)
    _check("路由依赖树含 _student_login_backoff", bool(found))


def test_student_login_backoff_runs_before_endpoint_with_body_reuse():
    """集成（真实 MongoDB + main.app）：退避 dependency 在端点之前执行且
    预读 body 后端点参数解析仍正常（关键回归点——若 body 被依赖消费，
    端点会 422/解析为空）。MongoDB 不可用时跳过。"""
    try:
        from database import get_db
        db = get_db()
        db.command("ping")
    except Exception as e:  # pragma: no cover - 环境相关
        print(f"  [SKIP] MongoDB 不可用，跳过集成验证：{type(e).__name__}")
        return

    import uuid as _uuid
    from datetime import datetime
    from utils import utcnow

    # 准备：临时班级 + 学生（班级名带 uuid 后缀，class_name 唯一索引——
    # 进程被强杀时 finally 清理不到，重跑也不撞键）
    cls_id = db["classes"].insert_one({
        "class_name": "__rv12__" + _uuid.uuid4().hex[:8], "grade": "2026级",
        "is_active": True, "created_at": datetime.now(),
    }).inserted_id
    stu_id = str(_uuid.uuid4().hex[:20])
    inv = "INV-RV12-" + _uuid.uuid4().hex[:6].upper()
    db["students"].insert_one({
        "student_id": stu_id, "invite_code": inv, "name": "RV12探针",
        "class_id": cls_id, "is_active": True, "created_at": datetime.now(),
    })
    def _now():
        import time as _tm
        return _tm.monotonic()

    try:
        from fastapi.testclient import TestClient
        from main import app

        # 注意：不能全局桩 asyncio.sleep——starlette/httpx 内部会
        # `await asyncio.sleep(0)` 让出事件循环，桩返回非 awaitable 会让
        # 内部任务抛 TypeError 并永久挂起（上轮超时即由此而来）。
        # 退避档位用真实等待：failures=5 → 2^1=2 秒，两次请求共 +4 秒。
        db["login_lockouts"].update_one(
            {"username": f"student_global:{stu_id}"},
            {"$set": {"failures": 5, "created_at": utcnow()}},
            upsert=True,
        )
        with TestClient(app) as c:
            _t0 = _now()
            r = c.post("/student/login", json={"student_id": stu_id, "invite_code": "WRONG"})
            _t1 = _now()
            _check("高失败计数登录请求完成且返回 401（退避不中断登录链路）",
                   r.status_code == 401, f"status={r.status_code} body={r.text[:80]}")
            _check("退避 dependency 真实等待了 2 秒档（事件循环上，非线程 sleep）",
                   _t1 - _t0 >= 1.5 and _t1 - _t0 < 15, f"耗时 {_t1 - _t0:.1f}s")
            # 正确凭据：dependency 预读 body 后端点仍能解析 body → 200
            r2 = c.post("/student/login", json={"student_id": stu_id, "invite_code": inv})
            _check("预读 body 后端点正常解析并登录成功（200）",
                   r2.status_code == 200, f"status={r2.status_code} body={r2.text[:80]}")
            # 清除全局计数后不再退避（快速返回）
            db["login_lockouts"].delete_many({"username": f"student_global:{stu_id}"})
            _t2 = _now()
            r3 = c.post("/student/login", json={"student_id": stu_id, "invite_code": "WRONG"})
            _t3 = _now()
            _check("清除全局计数后不再退避（401 正常返回，耗时 <1s）",
                   r3.status_code == 401 and _t3 - _t2 < 1.0, f"耗时 {_t3 - _t2:.2f}s")
    finally:
        # 清理：按学号删除探针学生（含占位标记），删班级与退避计数
        sdoc = db["students"].find_one({"student_id": stu_id})
        if sdoc:
            db["students"].delete_one({"_id": sdoc["_id"]})
        db["classes"].delete_one({"_id": cls_id})
        db["login_lockouts"].delete_many({"username": {"$regex": "^student_global:__rv12__"}})


# ── 建议 2：OS 级隔离运行账户前提落地 ────────────────────────────────────

def test_install_service_bat_documents_localsystem_prereq():
    """install-service.bat：显式注释"不要设置 ObjectName"（NSSM 默认以
    LocalSystem 运行 = SeAssignPrimaryTokenPrivilege 唯一来源）。"""
    bat = _src("pack/install-service.bat")
    _check("注释说明不要设置 ObjectName", "ObjectName" in bat
           and "LocalSystem" in bat)
    _check("注释点明沙箱 OS 级隔离前提（SeAssignPrimaryTokenPrivilege）",
           "SeAssignPrimaryTokenPrivilege" in bat)
    # V5.0.4 重写后 install 调用走 %NSSM% 变量（脚本开头解析 nssm.exe 绝对路径），
    # 字面量 "nssm.exe install" 不再出现——两种写法都算有效调用
    install_lines = [l for l in bat.splitlines()
                     if "nssm.exe install" in l.lower() or '"%nssm%" install' in l.lower()]
    _check("NSSM install 调用存在", bool(install_lines))
    _check("install 命令行不含 ObjectName 参数（保持默认 LocalSystem）",
           all("ObjectName" not in l for l in install_lines))


def test_windows_deploy_docs_os_isolation_verification():
    """WINDOWS_DEPLOY.md 20.3：补充"验证当前是否 OS 级隔离"指引。"""
    doc = _src("docs/WINDOWS_DEPLOY.md")
    _check("第 20.3 节含验证小节", "验证当前是否 OS 级隔离" in doc)
    _check("说明降级日志关键字与 NSSM 默认满足",
           "进程内防护" in doc and "install-service.bat" in doc)


def test_start_bat_prints_sandbox_mode_hint():
    """start.bat：直接运行（非服务）时打印沙箱模式提示。V5.1 起文件为纯 ASCII
    （避免 GBK/UTF-8 代码页解析差异），提示文案为英文等价表述。"""
    bat = _src("start.bat")
    _check("启动前打印沙箱模式提示（OS 级隔离需 NSSM 服务）",
           ("沙箱" in bat or "Sandbox" in bat) and "install-service.bat" in bat)


def _no_comments(text):
    """词法感知的注释剥离（V5.3 迭代）：字符串内的 #（URL/颜色值）不截断，
    避免"旧写法已消失"类否定断言假通过。"""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        quote = None
        for i, ch in enumerate(line):
            if ch in ("'", '"', "`"):
                if quote is None:
                    quote = ch
                elif quote == ch:
                    quote = None
            if quote is None and ch == "#":
                line = line[:i]
                break
        out.append(line)
    return "\n".join(out)


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"终审十二批修复回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        try:
            fn()
        except AssertionError as e:
            print(f"  [FAIL] {e}")
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())