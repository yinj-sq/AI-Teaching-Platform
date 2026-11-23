"""完整回归：模块导入 + 路由注册 + 代码级安全修改检查。"""
import pathlib
import sys

backend = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(backend))


def run_checks() -> int:
    failed = 0

    def check(name, ok):
        nonlocal failed
        print(f'  [{"OK" if ok else "FAIL"}] {name}')
        if not ok:
            failed += 1

    print("=" * 60)
    print("AI Teaching Platform - Full Security Regression")
    print("=" * 60)

    print("\n[Stage 1] Module import")
    try:
        import config
        check("config.py", True)
        check(f"ENV={config.settings.ENV}, SECRET_KEY len={len(config.settings.SECRET_KEY)}", True)
    except Exception as e:
        check(f"config.py: {e}", False)

    try:
        import utils_sandbox
        check("utils_sandbox.py", True)
    except Exception as e:
        check(f"utils_sandbox.py: {e}", False)

    try:
        import auth
        check(f"auth.py JWT algo={auth.ALGORITHM}", True)
    except Exception as e:
        check(f"auth.py: {e}", False)

    try:
        import database, cache
        check("database.py / cache.py", True)
    except Exception as e:
        check(f"database/cache: {e}", False)

    print("\n[Stage 2] Route registration")
    try:
        from main import app
        # FastAPI 0.139 起 include_router 使用惰性 _IncludedRouter，业务端点不再
        # 直接平铺为 app.routes 中带 path 的对象；OpenAPI paths 才是稳定的公开视图。
        endpoints = list(app.openapi().get("paths", {}).keys())
        check(f"Total endpoints: {len(endpoints)}", len(endpoints) > 0)
        check(
            "/admin/assignments/attachment/{fid}/public-raw exists",
            any("public-raw" in e for e in endpoints),
        )
        check("/admin/login exists", any(e.endswith("/admin/login") for e in endpoints))
        check(
            "CORS middleware registered",
            any("CORSMiddleware" in str(m) for m in app.user_middleware),
        )
    except Exception as e:
        check(f"main.py: {e}", False)

    print("\n[Stage 3] Code-level security check")

    sb = (backend / "utils_sandbox.py").read_text(encoding="utf-8")
    check("CRIT-1: utils_sandbox._build_safe_env", "_build_safe_env" in sb)

    # admin_assignments.py 已拆分（组合器 + crud/grading/export 子模块），
    # 代码级检查分别在对应子模块上进行
    # V4.4.6：路由统一走 run_code_isolated（容器沙箱优先，本地子进程兜底）
    for f in ["student_auth.py", "student_notebook.py"]:
        txt = (backend / "routers" / f).read_text(encoding="utf-8")
        uses_sandbox = ("run_code_sandbox" in txt) or ("run_code_isolated" in txt)
        no_subprocess = "subprocess.run" not in txt
        check(f"CRIT-1: routers/{f} sandbox-only", uses_sandbox and no_subprocess)
    aa_crud = (backend / "routers" / "admin_assignments_crud.py").read_text(encoding="utf-8")
    check("CRIT-1: routers/admin_assignments_crud.py sandbox-only",
          "run_code_sandbox" in aa_crud and "subprocess.run" not in aa_crud)

    att = (backend / "routers" / "admin_assignments_crud.py").read_text(encoding="utf-8")
    att_common = (backend / "routers" / "admin_assignments_common.py").read_text(encoding="utf-8")
    check("CRIT-2: attachment relative_to(attach_root)", "relative_to(attach_root)" in att_common)
    check("CRIT-2: attachment MIME allowlist", "allowed_exts" in att)
    check("CRIT-2: attachment token required", "if not token:" in att)

    cfg = (backend / "config.py").read_text(encoding="utf-8")
    check("HIGH-1: _enforce_security", "_enforce_security" in cfg)
    check("HIGH-1: insecure default blacklist", "_INSECURE_SECRET_KEYS" in cfg)
    check("HIGH-1: weak password blacklist", "_INSECURE_PASSWORDS" in cfg)

    aa = (backend / "routers" / "admin_auth.py").read_text(encoding="utf-8")
    check("HIGH-2: login rate limit", "_check_login_ratelimit" in aa)
    check("HIGH-2: MongoDB lockout on failure", "_on_login_failure_mongo" in aa and "_LOCKOUT_COLL" in aa)
    check("HIGH-2: thread lock", "_login_lock" in aa)

    sw = (backend / "routers" / "student_workspace.py").read_text(encoding="utf-8")
    check("HIGH-3: relative_to path check", "target.relative_to(root)" in sw)
    check("HIGH-3: null byte filter", 'if "\\x00" in rel' in sw)

    utils_txt = (backend / "utils.py").read_text(encoding="utf-8")
    check("MED-1: HMAC signed token helper", "hmac.new" in utils_txt and "make_signed_token" in utils_txt)
    check("MED-1: raw token uses signed helper", "_make_raw_token" in sw and "parse_signed_token" in sw)

    for f in ["admin_students.py", "admin_usage.py"]:
        txt = (backend / "routers" / f).read_text(encoding="utf-8")
        check(f"MED-2: {f} uses re.escape", "re.escape" in txt)

    check("MED-3: .env permission tightened (POSIX)", "S_IRUSR | stat.S_IWUSR" in cfg or "S_IRUSR" in cfg)
    check("MED-3: .env permission tightened (Windows)", "icacls" in cfg)

    au = (backend / "routers" / "admin_usage.py").read_text(encoding="utf-8")
    check("MED-4: page_size Query(ge, le) in admin_usage", "Query(50, ge=1, le=200" in au)
    aw = (backend / "routers" / "admin_workspace.py").read_text(encoding="utf-8")
    check("MED-4: page_size Query(ge, le) in admin_workspace", "Query(500, ge=1, le=2000" in aw)
    sk = (backend / "routers" / "student_keys.py").read_text(encoding="utf-8")
    check("MED-4: page_size Query(ge, le) in student_keys", "Query(30, ge=1, le=200" in sk)

    main_py = (backend / "main.py").read_text(encoding="utf-8")
    check("CORS: env-driven allow_origins", "ALLOWED_ORIGINS" in main_py)
    check("CORS: production not allow *", "else []" in main_py)

    sa = (backend / "routers" / "student_assignments.py").read_text(encoding="utf-8")
    check("Assignments: submit validates published assignment", "作业不存在或未发布" in sa)
    check("Assignments: submit restricts assignment directory", "_is_assignment_file_path" in sa)
    check("Assignments: submit size limit", "MAX_SUBMISSION_TOTAL_BYTES" in sa)

    check("aggregation allowDiskUse count >= 3", att.count("allowDiskUse=True") >= 3)

    print("\n" + "=" * 60)
    if failed == 0:
        print("ALL CHECKS PASSED")
    else:
        print(f"FAILED: {failed} checks")
    print("=" * 60)
    return failed


def test_full_security_regression():
    assert run_checks() == 0


if __name__ == "__main__":
    sys.exit(0 if run_checks() == 0 else 1)
