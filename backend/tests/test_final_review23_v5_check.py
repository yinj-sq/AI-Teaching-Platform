"""V5.0 生产就绪审查批回归测试（静态守卫 + 单元）。

覆盖：
  A. 版本号全线一致：前端 APP_VERSION=5.0.0 / FastAPI version=5.0.0 /
     setup.nsi PRODUCT_VERSION=5.0.0（4 段版本约定）;
  B. 管理员登录账号级全局退避挂载与键约定（P2-3）；
  C. 沙箱隔离状态函数与管理端 overview 字段（P1-3）；
  D. safe_filename 长文件名截断（P2-7）；
  E. 批量删除类端点统一 ids 上限（P2-5）；
  F. .env.example MASTER_API_KEY 必须为占位符（防真实令牌再次入库分发）。

执行：cd backend && python -m pytest tests/test_final_review23_v5_check.py -q
"""
import inspect
import pathlib
import stat
import sys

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


def _reset():
    global _failed
    _failed = 0


# ── A. 版本号一致 ────────────────────────────────────────────────────────

def test_version_strings_consistent():
    _reset()
    js = (PROJECT / "frontend" / "app.js").read_text(encoding="utf-8")
    _check("前端 APP_VERSION = 6.4.1", "const APP_VERSION = '6.4.1';" in js)
    main = (BACKEND / "main.py").read_text(encoding="utf-8")
    _check("后端 FastAPI version=\"6.4.1\"", 'version="6.4.1"' in main)
    nsi = (PROJECT / "pack" / "setup.nsi").read_text(encoding="utf-8")
    _check("NSIS PRODUCT_VERSION = 6.4.1", '!define PRODUCT_VERSION "6.4.1"' in nsi)
    _check("NSIS 输出文件为 V6.4.1", 'OutFile "AI-Teaching-Platform-V6.4.1-Setup.exe"' in nsi)
    _check("NSIS 4 段版本约定注释存在（防误改回 4 段）", "切勿把 PRODUCT_VERSION 改成" in nsi)
    html = (PROJECT / "frontend" / "index.html").read_text(encoding="utf-8")
    _check("静态资源戳 20261215e 全量（app.js + style.css）",
           "app.js?v=20261215e" in html and "style.css?v=20261215e" in html)
    bat = (PROJECT / "start.bat").read_bytes()
    _check("start.bat 标题 V6.4.1 且纯 ASCII",
           b"V6.4.1" in bat and all(b < 128 for b in bat))
    assert _failed == 0


def test_setup_stops_service_before_file_overwrite():
    _reset()
    nsi = (PROJECT / "pack" / "setup.nsi").read_text(encoding="utf-8")
    stop_idx = nsi.find("Stopping existing backend service")
    copy_idx = nsi.find('File /r /x venv')
    nssm_idx = nsi.find('File "nssm.exe"')
    _check("覆盖安装前先停旧服务（避免占用 nssm.exe）",
           stop_idx > 0 and 0 < stop_idx < copy_idx < nssm_idx)
    _check("停服务后等待 NSSM 退出释放文件句柄", "WaitForStatus" in nsi and "Sleep 1500" in nsi)
    _check("优雅停止超时有强制结束服务进程兜底",
           'taskkill.exe" /F /FI "SERVICES eq AI-Teaching-Backend"' in nsi)
    assert _failed == 0


def test_env_example_no_real_token():
    _reset()
    env = (BACKEND / ".env.example").read_text(encoding="utf-8")
    _check("MASTER_API_KEY 为占位符（sk-your-*，防真实令牌随包分发）",
           "MASTER_API_KEY=sk-your-master-api-key-here" in env)
    _check("模板不再含真实令牌（ms- 前缀）", "MASTER_API_KEY=ms-" not in env)
    _check("模板头注释说明占位符会被启动校验拒绝",
           "会被启动安全检查" in env)
    assert _failed == 0


# ── B. 管理员全局退避 ───────────────────────────────────────────────────

def test_admin_login_global_backoff():
    _reset()
    from routers import admin_auth as aa
    src = inspect.getsource(aa)
    _check("_admin_login_backoff 已定义且挂到 login 端点",
           "async def _admin_login_backoff" in src
           and "_backoff=Depends(_admin_login_backoff)" in src)
    _check("全局失败计数键前缀 admin_global:",
           'f"admin_global:{username}"' in src)
    _check("失败时计数 update_one（无 IP 维度）",
           '"$inc": {"failures": 1}' in src)
    _check("成功登录清除全局计数",
           'delete_many({"username": _admin_global_key(username)})' in src)
    _check("退避上限 8 秒（防正常用户被锁死）",
           "_ADMIN_GLOBAL_BACKOFF_MAX = 8" in src)
    assert _failed == 0


# ── C. 沙箱隔离可见性 ───────────────────────────────────────────────────

def test_sandbox_isolation_exposed():
    _reset()
    from utils_sandbox import sandbox_isolation_status
    st = sandbox_isolation_status()
    _check("sandbox_isolation_status 返回合法三态", st in ("container", "os_account", "degraded", "unknown"), st)
    from routers import admin_usage as au
    src = inspect.getsource(au)
    _check("overview 返回 sandbox_isolation 字段", '"sandbox_isolation": _sandbox_isolation_status()' in src)
    js = (PROJECT / "frontend" / "app.js").read_text(encoding="utf-8")
    _check("管理端总览降级横幅（sandbox_isolation === 'degraded'）",
           "o.sandbox_isolation === 'degraded'" in js)
    assert _failed == 0


# ── D. 长文件名截断 ─────────────────────────────────────────────────────

def test_safe_filename_truncates_long():
    _reset()
    from utils import safe_filename
    long_name = "x" * 250 + ".docx"
    out = safe_filename(long_name)
    _check("长文件名被截断到 ≤200 字符", len(out) <= 200, f"len={len(out)}")
    _check("扩展名保留", out.endswith(".docx"), out[-20:])
    _check("普通文件名不受影响", safe_filename("作业模板 v1.docx") == "作业模板 v1.docx")
    assert _failed == 0


# ── E. 批量删除上限 ─────────────────────────────────────────────────────

def test_batch_delete_limits():
    _reset()
    from routers import admin_assignments_crud as crud
    src = inspect.getsource(crud)
    _check("作业批删上限 MAX_BATCH_DELETE=1000",
           'MAX_BATCH_DELETE = 1000' in src
           and 'len(aids) > MAX_BATCH_DELETE' in src)
    _check("提交批删合并为单次 $in（原逐条循环）",
           '"submission_id": {"$in": sub_ids}' in src
           and 'database["gradings"].delete_many' in src)
    from routers import admin_usage as au
    _check("对话删除 ids 上限 1000", 'len(ids) > 1000' in inspect.getsource(au))
    from routers import admin_workspace as aw
    _check("网盘批量操作上限 1000（_require_student_ids）",
           'len(student_ids) > 1000' in inspect.getsource(aw))
    from routers import admin_students as as_std
    _check("学生批删上限 1000", 'len(student_ids) > 1000' in inspect.getsource(as_std))
    _check("作业导入 manifest 上限 1000",
           "备份中作业数不能超过 1000" in inspect.getsource(
               __import__("routers.admin_assignments_transfer", fromlist=["x"])))
    assert _failed == 0


def test_delete_class_pulls_targets():
    _reset()
    from routers import admin_classes as ac
    src = inspect.getsource(ac)
    _check("删班级级联 $pull 作业 target_class_ids（ObjectId+字符串双写）",
           '{"$pull": {"target_class_ids": oid}}' in src
           and '{"$pull": {"target_class_ids": str(oid)}}' in src)
    assert _failed == 0


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"V5.0 生产就绪审查批回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())
