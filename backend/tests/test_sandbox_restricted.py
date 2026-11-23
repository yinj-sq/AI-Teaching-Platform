# -*- coding: utf-8 -*-
"""P0 修复专项测试：本地沙箱函数内省绕过（utils_sandbox.py）。

背景：V4.4.6 全面审查实证——学生代码可通过
`__builtins__.open.__kwdefaults__['_orig']` 取回未包装的原始 open，
绕过进程内 deny 检查读取 deploy/.env（SECRET_KEY/MASTER_API_KEY/
ADMIN_PASSWORD 泄露 → 自签管理员 JWT 完全接管平台）。Python 层无法
根治函数内省，修复 = Windows 独立低权限账户 OS 级 ACL 隔离（主路径）
+ sys.executable 打码（纵深防御，防路径发现）。

执行：cd backend && python -m pytest tests/test_sandbox_restricted.py -v
"""
import os
import sys
import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND)

from utils_sandbox import run_code_isolated  # noqa: E402
from utils_sandbox import _win_ensure_sandbox_account  # noqa: E402

PROJ = os.path.dirname(BACKEND)


def _env_path_literal() -> str:
    """deploy/.env 绝对路径（转义为 Python 字面量）。"""
    return os.path.join(PROJ, "deploy", ".env").replace("\\", "\\\\")


def _is_account_isolation_active() -> bool:
    """账户隔离是否可用（Windows + 能创建本地账户 + ACL 应用成功 +
    CreateProcessAsUserW 可实际启动子进程）。

    终审修复：原检查止于"账户存在 + ACL 就绪"，但当前进程缺
    SeAssignPrimaryTokenPrivilege（错误 1314）时账户启动必然失败——
    此处以账户真实启动一个探测子进程（写文件验证），避免误报可用。
    仅部署形态（NSSM LocalSystem / 具备特权的管理员）为真；非提升
    开发机为假（对应测试 skip，进程内降级路径由其他用例覆盖）。
    """
    if os.name != "nt":
        return False
    try:
        acct = _win_ensure_sandbox_account()
        if not acct:
            return False
        from utils_sandbox import _win_ensure_platform_acls, _win_run_as_account, _win_apply_tmp_acl
        if not _win_ensure_platform_acls(acct[0]):
            return False
        import tempfile
        import shutil
        tdir = tempfile.mkdtemp(prefix="aitp_acct_probe_")
        try:
            if not _win_apply_tmp_acl(tdir, acct[0]):
                return False
            src = os.path.join(tdir, "probe.py")
            with open(src, "w", encoding="utf-8") as f:
                f.write("open('probe_ok.txt','w').close()")
            r = _win_run_as_account(acct, tdir, src, "", timeout=10)
            return bool(
                r.get("returncode") == 0
                and os.path.exists(os.path.join(tdir, "probe_ok.txt"))
            )
        finally:
            shutil.rmtree(tdir, ignore_errors=True)
    except Exception:
        return False


@pytest.mark.skipif(
    not _is_account_isolation_active(),
    reason="沙箱账户隔离不可用（需管理员/LocalSystem），主路径断言仅在隔离环境执行",
)
def test_introspection_bypass_cannot_read_env_with_account_isolation():
    """P0 主路径：账户隔离生效时，内省绕过代码无法读取 deploy/.env。

    此为本漏洞的原始 PoC（V4.4.6 审查实证可读取），修复后必须 BLOCKED。
    """
    code = (
        "import builtins as _b\n"
        f"_o = _b.open.__kwdefaults__['_orig']\n"
        f"try:\n"
        f"    _data = _o(r\"{_env_path_literal()}\", encoding='utf-8').read()\n"
        f"    print('READ_OK', len(_data))\n"
        f"except Exception as e:\n"
        f"    print('BLOCKED', type(e).__name__)\n"
    )
    r = run_code_isolated(code, timeout=20)
    out = r["stdout"] + r["stderr"]
    assert "READ_OK" not in out, f"内省绕过仍可读取 .env：{out[:300]}"


def test_executable_path_hidden():
    """纵深防御：sys.executable 一律打码，防学生定位项目根。"""
    r = run_code_isolated("import sys; print(sys.executable)", timeout=20)
    assert "<sandboxed-python>" in r["stdout"]


def test_direct_open_still_denied():
    """进程内 deny 检查仍在（纵深防御）：直接 open 敏感目录被拒。"""
    code = (
        f"try:\n"
        f"    _f = open(r\"{_env_path_literal()}\", encoding='utf-8')\n"
        f"    print('READ_OK')\n"
        f"except Exception as e:\n"
        f"    print('BLOCKED', type(e).__name__)\n"
    )
    r = run_code_isolated(code, timeout=20)
    assert "READ_OK" not in r["stdout"] + r["stderr"]


def test_normal_execution_still_works():
    """功能不回归：正常执行、输出、退出码。"""
    r = run_code_isolated("print('hello-world-42'); import sys; sys.exit(0)", timeout=20)
    assert "hello-world-42" in r["stdout"]
    assert r["returncode"] == 0


def test_lib_imports_still_work():
    """功能不回归：numpy/sympy/matplotlib 教学依赖可用（降权不破坏库）。"""
    code = (
        "import numpy, sympy, scipy\n"
        "import matplotlib\n"
        "matplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1,2,3]); plt.savefig('_t.png')\n"
        "print('LIBS_OK')\n"
    )
    r = run_code_isolated(code, timeout=40)
    assert "LIBS_OK" in r["stdout"], r["stderr"][:300]


def test_stdin_and_timeout_still_work():
    """功能不回归：stdin 传递与超时终止。"""
    r = run_code_isolated("import sys; print(sys.stdin.read().upper())", stdin_text="abc", timeout=20)
    assert "ABC" in r["stdout"]
    r2 = run_code_isolated("import time; time.sleep(30)", timeout=2)
    assert r2["timed_out"] is True
    assert "超时" in r2["stderr"]
