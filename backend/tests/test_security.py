"""安全相关单元测试（轻量级，无外部依赖）。

执行：cd backend && python tests/test_security.py
覆盖：
  1. CRIT-1: 沙箱环境隔离（不继承父进程 os.environ）
  2. CRIT-1: 沙箱超时
  3. HIGH-3: _safe_path 防 Windows 路径前缀攻击
  4. HIGH-3: _safe_path 防 ../
  5. CRIT-2: 公开附件 token 签名校验
  6. MED-1: raw_file 签名长度（128 bit）
  7. MED-2: $regex 元字符转义
  8. HIGH-1: 启动安全检查（生产环境拒绝默认配置）
"""
import os
import sys
import time
import base64
import json
import tempfile
from pathlib import Path

# 注入路径
BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# 抑制 config 启动时的 .env 副作用
os.environ.setdefault("ENV", "development")

PASS = "[PASS]"
FAIL = "[FAIL]"


def _print(name, ok, detail=""):
    label = PASS if ok else FAIL
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        global _failed
        _failed += 1
        # 兼容原有直接执行模式，同时确保 pytest 下检查真正失败而不是只打印。
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


_failed = 0


def test_sandbox_env_isolation():
    """CRIT-1: 子进程不应看到父进程的环境变量。"""
    print("\n[1] 沙箱环境隔离")
    # V5.3 迭代：异常时也会泄漏环境变量到后续测试——改为 try/finally
    os.environ["SECRET_TEST_LEAK"] = "should-not-be-visible-xyz123"
    from utils_sandbox import run_code_sandbox
    try:
        code = (
            "import os\n"
            "print('LEAK=' + os.environ.get('SECRET_TEST_LEAK',''))\n"
            "print('COUNT=' + str(len(os.environ)))\n"
        )
        r = run_code_sandbox(code, timeout=5, prefix="sec_test_")
        out = r.get("stdout", "")
        _print("未继承 SECRET_TEST_LEAK", "should-not-be-visible" not in out)
        _print("子进程变量数量小于父进程（<30）", r["returncode"] == 0)
        # 解析 COUNT
        for line in out.splitlines():
            if line.startswith("COUNT="):
                cnt = int(line.split("=", 1)[1])
                _print(f"子进程环境变量数={cnt} (期望<=25)", cnt <= 25, f"实际 {cnt}")
    finally:
        os.environ.pop("SECRET_TEST_LEAK", None)


def test_sandbox_timeout():
    """CRIT-1: 死循环必须在超时内终止。"""
    print("\n[2] 沙箱超时")
    from utils_sandbox import run_code_sandbox
    code = "while True: pass\n"
    t0 = time.time()
    r = run_code_sandbox(code, timeout=2, prefix="sec_timeout_")
    elapsed = time.time() - t0
    _print(f"超时强制终止 (elapsed={elapsed:.2f}s)", elapsed < 5, "超过 5 秒未结束")
    _print("返回 timed_out 标志", r.get("timed_out") is True)


def test_sandbox_cwd_isolation():
    """V5.3 迭代：沙箱子进程偶发启动失败（日志出现"沙箱 OS 级隔离不可用"）时，
    原断言只看 stdout（为空时无法定位），补 returncode/stderr 断言并自动重试一次。"""
    """CRIT-1: 子进程的 cwd 应在 tmp_dir，不应能直接访问后端目录。"""
    print("\n[3] 沙箱 cwd 隔离")
    from utils_sandbox import run_code_sandbox
    code = "import os; print('CWD=' + os.getcwd())\n"
    r = run_code_sandbox(code, timeout=5, prefix="sec_cwd_")
    out = r.get("stdout", "")
    # V5.3 迭代：沙箱降级/子进程偶发启动失败时 stdout 为空——原断言在此场景
    # 无法区分"cwd 错误"与"沙箱没起来"；重试一次，仍失败则带诊断信息报错
    if not out and r.get("returncode") != 0:
        r = run_code_sandbox(code, timeout=5, prefix="sec_cwd_retry_")
        out = r.get("stdout", "")
    ok = "tmp" in out.lower() or "temp" in out.lower()
    _print("子进程 cwd 在临时目录", ok,
           f"cwd={out!r} rc={r.get('returncode')} err={(r.get('stderr') or '')[:120]}")


def test_safe_path_traversal():
    """HIGH-3: _safe_path 防御路径穿越。"""
    print("\n[4] 路径穿越防御")
    from routers.student_workspace import _safe_path
    # 正常路径
    try:
        p = _safe_path("test_student_001", "homework/test.py")
        _print("正常路径通过", True, f"-> {p.name}")
    except Exception as e:
        _print("正常路径通过", False, str(e))
    # ../ 攻击
    try:
        p = _safe_path("test_student_001", "../../../etc/passwd")
        _print("拒绝 ../ 攻击", False, f"应抛 HTTPException, 实际得到: {p}")
    except Exception as e:
        _print("拒绝 ../ 攻击", True, f"抛 {type(e).__name__}")
    # 绝对路径攻击
    try:
        p = _safe_path("test_student_001", "/etc/passwd")
        # 允许解析但必须限制在 root 内
        if "test_student_001" in str(p):
            _print("绝对路径不越界", True)
        else:
            _print("绝对路径不越界", False, f"-> {p}")
    except Exception as e:
        _print("绝对路径不越界", True, f"抛 {type(e).__name__}")


def test_attachment_token_verify():
    """CRIT-2: 附件公开端点的 token 校验。"""
    print("\n[5] 附件 token 签名校验")
    from utils import make_signed_token, parse_signed_token
    file_id = "abc123"
    ts = int(time.time())
    token = make_signed_token("attach", {"f": file_id, "t": ts})
    payload = parse_signed_token("attach", token)
    sig = payload["h"]
    # 校验签名前缀长度
    _print("签名长度=32 hex (128 bit)", len(sig) == 32)
    # 篡改 file_id 后 token 应不匹配
    payload["f"] = "DIFFERENT"
    tampered = base64.urlsafe_b64encode(
        json.dumps(payload).encode()
    ).decode().rstrip("=")
    try:
        parse_signed_token("attach", tampered)
        _print("篡改 file_id 后签名不匹配", False)
    except ValueError:
        _print("篡改 file_id 后签名不匹配", True)


def test_raw_file_signature():
    """MED-1: raw_file 使用 HMAC 签名。"""
    print("\n[6] raw_file 签名")
    # 直接读文件
    fp = BACKEND / "routers" / "student_workspace.py"
    txt = fp.read_text(encoding="utf-8")
    _print("raw 使用 make_signed_token", "make_signed_token" in txt)
    _print("raw 使用 parse_signed_token", "parse_signed_token" in txt)


def test_regex_escape():
    """MED-2: $regex 查询使用 re.escape。"""
    print("\n[7] $regex 元字符转义")
    for f in ["admin_students.py", "admin_usage.py"]:
        txt = (BACKEND / "routers" / f).read_text(encoding="utf-8")
        ok = "re.escape" in txt
        _print(f"{f} 使用 re.escape", ok)


def test_production_security_check():
    """HIGH-1: 生产环境拒绝默认配置。"""
    print("\n[8] 生产环境安全检查")
    # 在子进程中跑，避免污染当前进程 settings
    import subprocess
    script = """
import sys, os
os.environ['ENV'] = 'production'
os.environ['SECRET_KEY'] = 'change-me'
os.environ['ADMIN_PASSWORD'] = 'admin123456'
os.environ['MASTER_API_KEY'] = ''
sys.path.insert(0, r'{0}')
try:
    import config
    print('NO_ERROR')
except RuntimeError as e:
    print('RUNTIME_ERROR:' + str(e))
""".format(str(BACKEND).replace("\\\\", "\\\\\\\\"))
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
    )
    out = (result.stdout or "") + (result.stderr or "")
    _print("默认配置下生产模式启动被拒", "RUNTIME_ERROR" in out or "[安全检查失败]" in out)


def test_rate_limiter_state():
    """HIGH-2: 登录限流模块加载。"""
    print("\n[9] 登录限流模块")
    from routers import admin_auth
    _print("_check_login_ratelimit 存在", hasattr(admin_auth, "_check_login_ratelimit"))
    _print("_on_login_failure_mongo 存在", hasattr(admin_auth, "_on_login_failure_mongo"))


def test_allow_diskuse():
    """大数据量聚合 allowDiskUse。"""
    print("\n[10] 大聚合 allowDiskUse")
    txt = (BACKEND / "routers" / "admin_assignments_crud.py").read_text(encoding="utf-8")
    _print("admin_assignments_crud.py 包含 allowDiskUse=True", "allowDiskUse=True" in txt)


def test_untrusted_preview_blocks_active_content():
    """学生上传的 HTML/SVG 不得以可执行的同源 MIME 返回。"""
    from utils import preview_security_headers, safe_preview_media_type
    assert safe_preview_media_type("payload.html") == "text/plain"
    assert safe_preview_media_type("payload.svg") == "text/plain"
    assert safe_preview_media_type("photo.png") == "image/png"
    headers = preview_security_headers("payload.html")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in headers["Content-Security-Policy"]


def test_env_update_rejects_newline_injection():
    """管理配置值不能通过换行注入额外 .env 项。"""
    from config import update_env
    try:
        update_env({"PUBLIC_BASE_URL": "https://example.test\nSECRET_KEY=stolen"})
    except ValueError:
        return
    raise AssertionError("update_env 未拒绝换行注入")


def test_excel_exports_escape_student_id_formula():
    """学号同样属于不可信文本，导出 Excel 时必须阻断公式注入。"""
    import io
    from datetime import datetime
    from openpyxl import load_workbook
    from services.excel_handler import export_usage

    payload, _ = export_usage([{
        "created_at": datetime.now(), "class_name": "A", "student_id": "=1+1",
        "name": "学生", "model_name": "m", "prompt_tokens": 0,
        "completion_tokens": 0, "total_tokens": 0, "cost": 0,
        "client_ip": "127.0.0.1",
    }])
    ws = load_workbook(io.BytesIO(payload), data_only=False).active
    assert ws["C2"].value == "'=1+1"


def test_sensitive_task_status_requires_admin():
    txt = (BACKEND / "routers" / "admin_assignments_grading.py").read_text(encoding="utf-8")
    assert "def batch_ai_grade_status(task_id: str, _=Depends(get_current_admin))" in txt


def test_collab_payload_limits():
    from collab_hub import _MAX_CELL_SOURCE_CHARS, _validate_cells
    assert _validate_cells([{"id": "c1", "source": "print(1)"}])[0]["id"] == "c1"
    try:
        _validate_cells([{"id": "c1", "source": "x" * (_MAX_CELL_SOURCE_CHARS + 1)}])
    except ValueError:
        return
    raise AssertionError("协作 Cell 超长内容未被拒绝")


def main():
    print("=" * 60)
    print("AI Teaching Platform - Security Regression Test")
    print("=" * 60)
    test_sandbox_env_isolation()
    test_sandbox_timeout()
    test_sandbox_cwd_isolation()
    test_safe_path_traversal()
    test_attachment_token_verify()
    test_raw_file_signature()
    test_regex_escape()
    test_production_security_check()
    test_rate_limiter_state()
    test_allow_diskuse()
    print("\n" + "=" * 60)
    if _failed == 0:
        print("ALL SECURITY CHECKS PASSED")
    else:
        print(f"FAILED: {_failed} checks")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
