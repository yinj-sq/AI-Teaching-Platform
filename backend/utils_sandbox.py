"""安全子进程执行：用于学生/教师代码沙箱。

关键安全设计：
- 最小化环境变量（仅 PATH / PYTHONIOENCODING / TMPDIR），禁止继承父进程
  的 MASTER_API_KEY / SECRET_KEY / MONGOD_URI 等敏感信息。
- 使用独立临时目录作为 HOME / TMPDIR，避免访问后端数据目录。
- 显式设置进程优先级（低 CPU/IO 优先级），降低 DoS 影响。
- 超时硬终止，并清理临时文件。
- 可选 cgroups / Job Object 限制（Linux/Windows 平台特定）。
"""
import os
import signal
import sys
import subprocess
import tempfile
import shutil
import json
import stat
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Optional
from utils import utcnow

# POSIX 专属的 resource 模块在 Windows 上不可用，需延迟导入
try:
    import resource  # type: ignore[import]
    _HAS_RESOURCE = True
except ImportError:
    _HAS_RESOURCE = False


# 最小的安全环境变量（绝对不继承父进程 os.environ）
def _build_safe_env(tmp_dir: str) -> dict:
    """构造隔离的子进程环境：仅保留最少必要变量。"""
    safe = {
        "PATH": "/usr/bin:/bin" if os.name != "nt" else os.environ.get("PATH", ""),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",            # PEP 540: Windows 上强制 UTF-8 模式，解决汉字乱码
        "PYTHONUNBUFFERED": "1",
        "TMPDIR": tmp_dir,
        "TMP": tmp_dir,
        "TEMP": tmp_dir,
        "HOME": tmp_dir,
        "USERPROFILE": tmp_dir,       # Windows 上 Path.home() 优先读此变量
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        # matplotlib 配置：无 GUI 后端 + 配置/字体缓存目录
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": tmp_dir,
        # 显式清空潜在泄露字段（防御性）
        "MASTER_API_KEY": "",
        "SECRET_KEY": "",
        "MONGODB_URI": "",
        "DATABASE_URL": "",
        "DATABASE_NAME": "",
    }
    # Windows 特有变量：matplotlib font_manager 需要 WINDIR 定位系统字体目录
    if os.name == "nt":
        for _k in ("WINDIR", "SYSTEMROOT", "SystemRoot", "COMSPEC"):
            if _k in os.environ:
                safe[_k] = os.environ[_k]
    return safe


def _build_win32_env_block(safe_env: dict) -> bytes:
    """将环境 dict 序列化为 Win32 环境块（`KEY=value\0...\0\0`，双 NUL 结尾）。

    供账户路径 CreateProcessAsUserW 的 lpEnvironment 使用——lpEnvironment 传
    None 时子进程继承调用进程（后端）的完整环境块，.env 中的全部密钥（MASTER_
    API_KEY/SECRET_KEY/ADMIN_PASSWORD 等）会被学生代码 `os.environ` 直接读取。
    """
    parts = []
    for k, v in safe_env.items():
        if "=" in k:
            continue  # 环境块键名不允许含 '='（防御性跳过）
        parts.append(f"{k}={v}".encode("utf-8", errors="replace"))
    return b"\0".join(parts) + b"\0\0"


# 沙箱子进程内存上限（字节）：1GB。防止 `'a'*10**9` 之类直接打挂服务。
# Windows 无 RLIMIT_AS：改用 Job Object（尽力而为，见 _windows_assign_job_memory）。
_SANDBOX_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024

# 沙箱 stdin 上限（字符数）：64KB（V4.4.6 终审）。code 有 50KB 上限而
# stdin 原无限制——communicate(input=...) 会把整个字符串驻留内存并写入
# 子进程管道，学生提交数十 MB stdin 即可拖垮后端内存。三层防护：
# 路由入口（notebook/run-code）→ worker /run → 本层（run_code_sandbox /
# run_code_isolated 双入口）最后防线。
_SANDBOX_STDIN_LIMIT_CHARS = 64 * 1024

# P1-5 终审修复：沙箱输出上限（200KB，双入口共用）。
# 原实现 communicate() 完整读入内存后才截断（内存 DoS）；账户路径输出
# 落盘文件无大小限制（磁盘 DoS）。现：Popen 路径 drain 时按字符限长丢弃、
# 账户路径读取时按字节检查并删除超限文件。
_OUTPUT_LIMIT_CHARS = 200_000
_OUTPUT_LIMIT_BYTES = 200_000 * 4  # 字符上限 × UTF-8 最大 4 字节，足够宽松
# 轨迹文件读取上限（字节）：防学生篡改/写入超大轨迹文件拖垮后端内存/磁盘
_MAX_TRACE_BYTES = 2 * 1024 * 1024

# ── 沙箱独立线程池（终审 P1-9）──
# 沙箱执行是慢阻塞操作（等待子进程最长可达 timeout 秒）。若经
# loop.run_in_executor(None, ...) 走默认执行器，会与全应用共享的
# DB 往返等任务抢占线程——沙箱并发一高即可占满默认执行器、拖垮全部
# 业务请求。独立 32 线程池隔离（可用 SANDBOX_MAX_WORKERS 调整，范围 4~64）：
# 即使沙箱全部占满也不影响业务线程。
# 注意：本模块为同步模块，无 asyncio 依赖，模块级创建线程池是安全的。
_SANDBOX_EXECUTOR = _ThreadPoolExecutor(
    max_workers=max(4, min(int(os.environ.get("SANDBOX_MAX_WORKERS", "32") or 32), 64)),
    thread_name_prefix="sandbox")


def _windows_assign_job(h_process: int) -> bool:
    """Windows 尽力而为的内存防护：把子进程放入带内存上限的 Job Object。

    说明：Windows 无 RLIMIT_AS，内存炸弹只能靠 Job Object 的 JobMemoryLimit
    兜底。子进程刚启动即 AssignProcess（毫秒级窗口期），失败仅减弱防护
    强度、不影响功能（超时兜底仍在）。返回是否成功。
    """
    try:
        import ctypes
        from ctypes import wintypes  # noqa: F401  确保 kernel32 原型使用宽字符类型

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        _JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
        # 终审十七批（P3）：KILL_ON_JOB_CLOSE——最后一个 job 句柄关闭时杀死
        # job 内全部进程。超时路径 TerminateProcess 只杀主进程，学生代码派生的
        # 孙进程（OS ACL 只挡文件读取、不挡进程派生）此前会存活并持续占用
        # CPU/内存；调用方等待结束后关闭 job 句柄即可整组清场。
        _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        _JobObjectExtendedLimitInformation = 9

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return False
        info = _EXTENDED_LIMIT()
        info.JobMemoryLimit = _SANDBOX_MEMORY_LIMIT_BYTES
        info.BasicLimitInformation.LimitFlags = (_JOB_OBJECT_LIMIT_JOB_MEMORY
                                                 | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        if not kernel32.SetInformationJobObject(
                job, _JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return False
        if not kernel32.AssignProcessToJobObject(job, int(h_process)):
            kernel32.CloseHandle(job)
            return False
        # 终审十七批（P3）：返回句柄供调用方在等待结束后显式关闭（触发
        # KILL_ON_JOB_CLOSE 整组清场）——原实现成功路径从不 CloseHandle，
        # 句柄泄漏且孙进程无法被回收。
        return job
    except Exception:
        return False


def _windows_assign_job_memory(proc: subprocess.Popen) -> int:
    """Popen 兼容入口（见 _windows_assign_job）。

    返回 job 句柄（0 失败）。调用方在等待进程结束后必须 CloseHandle——
    正常完成时 job 已空、关闭无副作用；超时路径关闭时整组杀死残余孙进程。
    """
    try:
        return _windows_assign_job(int(proc._handle))
    except Exception:
        return 0

# ── Windows 独立低权限账户沙箱（V4.4.6 P0 修复：本地沙箱内省绕过）──
# 漏洞背景：进程内文件拦截（_sandbox_open 等）把原始函数句柄保存在默认
# 参数中，学生代码可通过 __builtins__.open.__kwdefaults__['_orig'] 取回
# 未包装的原始 open，绕过全部 deny 检查直接读取 deploy/.env（含
# SECRET_KEY / MASTER_API_KEY / ADMIN_PASSWORD），再用已知密钥自签
# 管理员 JWT 完全接管平台。Python 层无法根治函数内省（闭包 __closure__、
# gc 枚举均可绕过），唯一可靠边界是 OS 级隔离。
# 本修复：Windows 本地模式默认创建独立低权限账户运行沙箱子进程——
#   · 平台敏感目录（deploy/data/backend/frontend/logs/docs）对该账户
#     递归显式 DENY：即使取回原始 open，内核 ACL 检查仍拒绝读取；
#   · 仅沙箱临时目录（每请求新建）对该账户显式授权（读写执行）；
#   · venv 目录对该账户显式授权（读+执行，运行 python 所需）；
#   · 该账户从 Users 组移除（阻止继承的组权限放大）。
# 任一环节失败（如进程无创建本地账户权限）→ 自动降级为原进程内沙箱 +
# 警告日志（功能不破，安全强度回退到纵深防御层）。容器沙箱
# （SANDBOX_URL，Docker Compose 默认）仍是生产推荐形态，隔离更彻底。
_SANDBOX_SENSITIVE_DIRS = ("deploy", "data", "backend", "frontend", "logs", "docs")
_win_acct_lock = threading.Lock()
_win_acct_cache: Optional[tuple] = None  # (name, pwd)；None=不可用（勿反复重试）
_win_acls_ready = False
# 终审修复：ACL 失败状态缓存——原实现失败后 _win_acls_ready 恒 False，
# 每次沙箱执行都重跑 45s+ 的递归 ACL（教师试运行/学生代码执行挂起超时）。
# 失败即降级进程内沙箱，本次进程生命周期内不再重试（重启后重试）。
_win_acls_failed = False
_win_acls_lock = threading.Lock()


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _win_acct_file() -> str:
    return os.path.join(_project_root(), "deploy", "sandbox_acct.txt")


def _win_ps_run(script: str, timeout: int = 120) -> tuple:
    """执行非交互 PowerShell；不继承服务的 stdin/控制台句柄，失败保留退出码。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference='Stop'; " + script],
            stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
        detail = (r.stderr or r.stdout or "").strip()
        # PowerShell 错误可能回显整条命令；凭据不得写入日志。
        import re
        for secret in re.findall(r'ConvertTo-SecureString\s+"([^"]+)"', script):
            detail = detail.replace(secret, "[REDACTED]")
        return r.returncode, f"exit={r.returncode}: {detail}" if r.returncode else ""
    except Exception as e:
        return -1, type(e).__name__


def _win_ps_acl(path: str, identity: str, rights: str, ctrl: str) -> bool:
    """递归设置 ACE（icacls 原生实现，比 PowerShell 逐文件 Get-Acl/Set-Acl 快一个数量级）。

    rights 取值：Read（DENY 敏感目录）、ReadAndExecute（venv，icacls 码 RX）、
    Modify（tmp，码 M）。目录带继承标志（(OI)(CI)，新文件自动继承）。
    ctrl 取值：Allow / Deny。
    终审修复：原 PowerShell 实现对 venv（数千文件）逐文件 Set-Acl 耗时 45s+，
    且失败后不缓存导致每次沙箱执行都重跑——教师试运行/学生代码执行挂起。

    终审七批（P1）：DENY 分支必须先 /remove:d 再 /deny——**icacls /deny 是追加
    语义**（不像 /grant:r 带替换），而 _win_acls_ready 只在进程内缓存，于是
    服务每重启一次就给 deploy/data/backend/frontend/logs/docs 各追加一条重复
    DENY ACE。本机实测已累积到每目录 26~27 条（同一个账户），后果是：
    ① Windows ACL 有 64KB 上限，持续累积最终会让 ACL 写入失败，引发难以定位
       的权限故障；② 每次 icacls /T 递归应用随 ACE 条数变慢（首次执行耗时的
    一部分来源）。加 /remove:d 后同一命令内先清该账户旧 DENY 再写入，幂等
    （已实测：连续多次调用恒为 1 条，且 DENY 仍正确继承到子项）。
    """
    _icacls_rights = {"Read": "R", "ReadAndExecute": "RX", "Modify": "M"}
    code = _icacls_rights.get(rights)
    if code is None:
        _sandbox_logger().warning("沙箱 ACL：未知权限码 %s（%s %s）", rights, path, ctrl)
        return False
    logger = _sandbox_logger()
    started = _time.monotonic()
    logger.info("开始设置沙箱权限：%s %s %s", path, rights, ctrl)
    try:
        # 固定系统工具路径，且不继承安装窗口/服务的输入及控制台句柄。
        icacls = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "icacls.exe")
        args = [icacls, path]
        if ctrl == "Allow":
            args += ["/grant:r", f"{identity}:(OI)(CI){code}"]
        else:
            args += ["/remove:d", identity, "/deny", f"{identity}:(OI)(CI){code}"]
        args += ["/T", "/C", "/Q"]
        r = subprocess.run(
            args, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            capture_output=True, text=True, encoding="mbcs" if os.name == "nt" else "utf-8",
            errors="replace", timeout=300,
        )
        elapsed = _time.monotonic() - started
        detail = (r.stderr or r.stdout or "无工具输出").strip()
        if r.returncode != 0:
            logger.warning("沙箱 ACL 设置失败（%s %s %s）：exit=%s，耗时%.1fs，%s",
                           path, rights, ctrl, r.returncode, elapsed, detail[:1000])
            return False
        logger.info("沙箱权限完成：%s，耗时%.1fs，%s", path, elapsed, detail[:200])
        return True
    except subprocess.TimeoutExpired:
        logger.warning("沙箱 ACL 超时（300s）：%s %s %s", path, rights, ctrl)
        return False
    except Exception as e:
        logger.warning("沙箱 ACL 设置异常（%s %s %s）：%s", path, rights, ctrl, str(e)[:200])
        return False


def _sandbox_logger():
    import logging
    return logging.getLogger("utils_sandbox")


# P1-4 终审修复：POSIX 非 root 本地沙箱无 OS 级隔离——一次性告警（防刷屏）
_posix_no_isolation_warned = False


def sandbox_isolation_status() -> str:
    """当前进程的沙箱 OS 级隔离状态（管理端概览展示，V5.0 P1-3 修复）。

    进程内沙箱（降级态）的函数内省防护可被 Python 代码绕过（模块注释自承）：
    学生代码可在 run-code 中读取 deploy/.env（SECRET_KEY/ADMIN_PASSWORD/上游
    Key），进而自签管理员 JWT 完全接管平台。降级态必须让管理员可见（而非
    仅日志），否则"功能正常"会给人"安全正常"的错误印象。

    返回：
    - container：SANDBOX_URL 已配置（Docker Compose 默认形态，OS 级隔离完整）
    - os_account：Windows 独立低权限账户可用（ACL 隔离，推荐本地形态）
    - degraded：进程内防护（无 OS 级隔离——必须按部署文档以 LocalSystem/NSSM
      运行或改用容器沙箱；管理端概览会显著告警）
    """
    try:
        from config import settings
        if (getattr(settings, "SANDBOX_URL", "") or "").strip():
            return "container"
        if os.name != "nt":
            # POSIX：root 运行时经 preexec setuid 降权（OS 级隔离）；
            # 非 root 本地模式与后端同权限（_warn_posix_no_isolation 同口径）
            return "os_account" if os.geteuid() == 0 else "degraded"
        if _win_acct_cache is False or _win_acls_failed:
            return "degraded"
        if isinstance(_win_acct_cache, tuple) and _win_acls_ready:
            return "os_account"
        # 尚未完成账户和 ACL 初始化，不能仅凭 LocalSystem 特权宣称隔离已生效。
        return "unknown"
    except Exception:
        return "unknown"


def _warn_posix_no_isolation() -> None:
    """非 root 且未走容器沙箱时告警：子进程与后端同权限，仅进程内防护。"""
    global _posix_no_isolation_warned
    if _posix_no_isolation_warned:
        return
    _posix_no_isolation_warned = True
    try:
        from metrics import inc as _metrics_inc
        _metrics_inc("sandbox_os_isolation_degraded_total")
    except Exception:
        pass
    _sandbox_logger().warning(
        "沙箱无 OS 级隔离（POSIX 非 root 本地模式）：子进程与后端同权限，"
        "仅进程内防护（可被函数内省绕过）；建议容器沙箱（SANDBOX_URL）"
        "或以 root 运行并降权 nobody")


def _win_account_exists(name: str) -> bool:
    rc, _ = _win_ps_run(
        f'if (Get-LocalUser -Name "{name}" -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 1 }}'
    )
    return rc == 0


def _win_can_assign_primary_token() -> bool:
    """当前进程是否持有 CreateProcessAsUserW 所需的 SeAssignPrimaryTokenPrivilege。

    终审七批（P2）：此前无前置探测，任何 Windows 环境都要先付出"创建账户 +
    对 deploy/data/backend/frontend/logs/docs 六个目录递归 icacls DENY"的代价
    （实测首次执行约 27 秒，学生第一次点"运行代码"会等到前端超时），之后才在
    CreateProcessAsUserW 处拿到 1314（ERROR_PRIVILEGE_NOT_HELD）并降级——
    代价白付，且留下两样长期垃圾：① 永久残留的 AITP-Sandbox-* 本地账户；
    ② 项目目录上永久残留的 DENY ACE（每次新账户再加一层，ACL 持续膨胀、
    后续 icacls /T 越来越慢）。

    关键事实：SeAssignPrimaryTokenPrivilege 默认只授予 LocalSystem /
    LOCAL SERVICE / NETWORK SERVICE——**提升的管理员进程也不持有**。因此
    OS 级账户隔离仅在 NSSM 以 LocalSystem 运行时可用（文档 20.3 已同步修正）。
    探测为纯本地 token 查询（微秒级，无子进程），失败时保守返回 True 以维持
    原有"尝试后降级"的行为。
    """
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _LUID(ctypes.Structure):
            _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

        class _LUID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Luid", _LUID), ("Attributes", wintypes.DWORD)]

        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.HANDLE)]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        advapi32.LookupPrivilegeValueW.restype = wintypes.BOOL
        advapi32.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                                   ctypes.POINTER(_LUID)]

        tok = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
            return True
        try:
            size = wintypes.DWORD(0)
            advapi32.GetTokenInformation(tok, 3, None, 0, ctypes.byref(size))  # TokenPrivileges
            if not size.value:
                return True
            buf = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(tok, 3, buf, size.value, ctypes.byref(size)):
                return True
            count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0]
            entries = ctypes.cast(ctypes.addressof(buf) + ctypes.sizeof(wintypes.DWORD),
                                 ctypes.POINTER(_LUID_AND_ATTRIBUTES))
            held = {(entries[i].Luid.LowPart, entries[i].Luid.HighPart) for i in range(count)}
        finally:
            kernel32.CloseHandle(tok)
        wanted = _LUID()
        if not advapi32.LookupPrivilegeValueW(None, "SeAssignPrimaryTokenPrivilege",
                                              ctypes.byref(wanted)):
            return True
        return (wanted.LowPart, wanted.HighPart) in held
    except Exception:
        return True  # 探测本身异常：保持原行为（尝试创建，失败再降级）


def _win_purge_account_aces(acct_name: str) -> None:
    """清除某沙箱账户在项目目录上的全部 ACE（DENY 与 Allow 一并移除）。

    终审七批（P1）：删除本地账户**不会**自动清理它留在目录 ACL 上的 ACE——
    账户消失后这些条目退化为孤儿 SID 永久残留（icacls 显示为 S-1-5-21-…），
    既污染 ACL 又继续消耗 64KB ACL 预算。故删账户前先按账户名移除 ACE
    （此时还能按名字精确匹配；账户删掉后只能按 SID 处理，更易出错）。
    单个目录失败不影响其余目录与后续的账户删除。
    """
    proj = _project_root()
    targets = [os.path.join(proj, d) for d in _SANDBOX_SENSITIVE_DIRS]
    venv_dir = os.path.dirname(os.path.dirname(sys.executable))
    if os.path.isdir(venv_dir):
        targets.append(venv_dir)
    for path in targets:
        if not os.path.isdir(path):
            continue
        try:
            subprocess.run(["icacls", path, "/remove", acct_name, "/T", "/C", "/Q"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=300)
        except Exception as e:
            _sandbox_logger().debug("清除 %s 在 %s 上的 ACE 失败：%s", acct_name, path, e)


def _win_cleanup_orphan_accounts(keep_names: set) -> int:
    """清理残留的 AITP-Sandbox-* 本地账户及其目录 ACE（返回删除数）。

    终审七批（P2）：凭据文件丢失（清理 deploy/、重装、迁移）后会新建账户，而
    旧账户从不回收——本机实测已堆积 3 个，每个还在六个敏感目录上留有递归
    DENY ACE。只处理 PasswordLastSet 早于 10 分钟的账户：新建账户的该字段
    ≈ 创建时间，据此跳过"另一个 worker 刚刚建好、正在使用"的账户，避免多
    worker 并发初始化时互删（删除失败静默，账户仍可用）。
    keep_names 为必须保留的账户名（本次账户 + 凭据文件当前记录）。
    删除前先清 ACE（见 _win_purge_account_aces），避免留下孤儿 SID。
    """
    keep = "@(" + ",".join(f"'{n}'" for n in sorted(keep_names) if n) + ")" if keep_names else "@()"
    list_script = (
        "$keep = " + keep + "; "
        "$cut = (Get-Date).AddMinutes(-10); "
        "Get-LocalUser -Name 'AITP-Sandbox-*' -ErrorAction SilentlyContinue | "
        "Where-Object { $keep -notcontains $_.Name -and "
        "($_.PasswordLastSet -eq $null -or $_.PasswordLastSet -lt $cut) } | "
        "Select-Object -ExpandProperty Name"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", list_script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        victims = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    except Exception as e:
        _sandbox_logger().debug("沙箱残留账户枚举跳过：%s", e)
        return 0
    removed = 0
    for name in victims:
        if not name.startswith("AITP-Sandbox-"):
            continue  # 防御：只处理本平台前缀
        _win_purge_account_aces(name)
        rc, _ = _win_ps_run(f'Remove-LocalUser -Name "{name}" -ErrorAction Stop')
        if rc == 0:
            removed += 1
    if removed:
        _sandbox_logger().warning(
            "已清理 %d 个残留沙箱账户及其目录 ACE（凭据文件丢失后遗留）", removed)
    return removed


def _win_ensure_sandbox_account(*, provision_only: bool = False):
    """获取或创建低权限账户；安装器可仅预置账户，不执行学生代码。"""
    global _win_acct_cache
    with _win_acct_lock:
        # 缓存三态：None=未初始化（继续下方流程）；False=不可用（不再重试）；
        # (name, pwd)=可用。终审十一批（P3）：原条件多写了
        # `or _win_acct_cache is False`——False is not None 已为真，该子句
        # 恒不改变结果，属冗余（易被误读为"三态判定缺一"）。
        if _win_acct_cache is not None:
            return _win_acct_cache if _win_acct_cache is not False else None

        import secrets as _secrets

        # 1) 前置特权探测（终审七批 P2）：不具备 SeAssignPrimaryTokenPrivilege 时
        #    CreateProcessAsUserW 必然 1314，直接降级——不读凭据、不创建账户、
        #    不改 ACL，省下约 27 秒首次等待（六个目录递归 icacls），也不留
        #    残留账户与永久 DENY ACE。必须先于凭据复用路径：已有凭据文件的机器
        #    否则仍会走"应用 ACL → CreateProcessAsUserW 失败 → 降级"的白付路径。
        if not provision_only and not _win_can_assign_primary_token():
            _sandbox_logger().warning(
                "当前进程不持有 SeAssignPrimaryTokenPrivilege（该特权默认只授予 "
                "LocalSystem，提升的管理员亦不持有），无法以独立账户运行沙箱："
                "本地沙箱降级为进程内防护。需要 OS 级隔离请将后端注册为 NSSM "
                "服务（默认以 LocalSystem 运行），或改用 Docker 容器沙箱（SANDBOX_URL）。")
            _win_acct_cache = False
            return None

        # 2) 复用既有凭据文件（服务重启/多 worker 共享）
        name = pwd = ""
        existing_name = ""
        try:
            if os.path.exists(_win_acct_file()):
                for line in open(_win_acct_file(), encoding="utf-8"):
                    line = line.strip()
                    if line.startswith("name="):
                        name = line.split("=", 1)[1].strip()
                    elif line.startswith("pwd="):
                        pwd = line.split("=", 1)[1].strip()
                existing_name = name
                if name and pwd and _win_account_exists(name):
                    _win_acct_cache = (name, pwd)
                    return _win_acct_cache
        except Exception:
            pass

        # 3) 创建新账户（需要 LocalSystem；失败自动降级，不阻断功能）
        try:
            import string as _string
            # 终审修复（P1-4）：原 "AITP-Sandbox-" + token_hex(4) = 21 字符，
            # 超过 New-LocalUser 的 20 字符上限，Windows 上 OS 级隔离从未生效
            # （创建必失败→永远降级进程内防护）。改 token_hex(3) = 19 字符。
            name = "AITP-Sandbox-" + _secrets.token_hex(3)
            alphabet = _string.ascii_letters + _string.digits
            pwd = "".join(_secrets.choice(alphabet) for _ in range(24)) + "Aa1!"
            rc, err = _win_ps_run(
                f'$p = ConvertTo-SecureString "{pwd}" -AsPlainText -Force; '
                f'New-LocalUser -Name "{name}" -Password $p -PasswordNeverExpires -AccountNeverExpires'
            )
            if rc != 0:
                _sandbox_logger().warning(
                    "无法创建沙箱低权限账户（%s），本地沙箱降级为进程内防护：%s", name, err[:200])
                _win_acct_cache = False
                return None
            # 从 Users 组移除：项目目录若继承 Users 权限，账户将不可读（默认拒绝）
            _win_ps_run(f'Remove-LocalGroupMember -Group "Users" -Member "{name}" -ErrorAction SilentlyContinue')
            # 4) 持久化凭据（与 .env 同级）
            try:
                os.makedirs(os.path.dirname(_win_acct_file()), exist_ok=True)
                with open(_win_acct_file(), "w", encoding="utf-8") as f:
                    f.write("# AI Teaching Platform sandbox account (low-privilege)\n")
                    f.write(f"name={name}\n")
                    f.write(f"pwd={pwd}\n")
            except Exception as e:
                _sandbox_logger().warning("沙箱账户凭据文件写入失败（账户仍可用）: %s", e)
            # 终审修复（P2-8）：sandbox_acct.txt 含明文口令，写入后立即用 icacls
            # 收紧 ACL——仅当前用户可读写（含 SYSTEM，服务进程所需），关闭继承。
            # icacls 失败不阻断主流程（凭据文件仍在，账户仍可用），记 warning。
            try:
                subprocess.run(
                    ["icacls", _win_acct_file(), "/inheritance:r",
                     "/grant:r", f"{os.environ.get('USERNAME', '')}:(R,W)", "SYSTEM:(R,W)"],
                    capture_output=True, timeout=15,
                )
            except Exception as e:
                _sandbox_logger().warning(
                    "sandbox_acct.txt 权限收紧失败（icacls）：%s —— 明文口令文件"
                    "可能可被其他用户读取，建议手动执行 icacls 收紧", e)
            _win_acct_cache = (name, pwd)
            _sandbox_logger().warning(
                "已创建沙箱低权限账户 %s（本地沙箱 OS 级隔离生效）", name)
            # 5) 清理历史残留账户（终审七批 P2）：凭据已换新，旧账户不再被任何
            #    进程使用；保留本次账户与凭据文件原记录，且只删 10 分钟前建的。
            _win_cleanup_orphan_accounts({name, existing_name})
            return _win_acct_cache
        except Exception as e:
            _sandbox_logger().warning("沙箱账户初始化异常，降级为进程内防护: %s", e)
            _win_acct_cache = False
            return None


def _win_acls_marker_file() -> str:
    return os.path.join(_project_root(), "deploy", "sandbox_acls_ready.txt")


def _win_ensure_platform_acls(acct_name: str) -> bool:
    """一次性应用平台级 ACL：敏感目录 DENY + venv 授权。成功才缓存。

    V6.2.2：成功后把账户名写入 deploy/sandbox_acls_ready.txt。服务重启后
    若标记与当前沙箱账户一致，直接认为平台 ACL 已就绪，避免每次重启后
    第一个运行代码的学生等待 1~2 分钟重新递归 icacls（venv + Python 数万文件）。
    """
    global _win_acls_ready, _win_acls_failed
    with _win_acls_lock:
        if _win_acls_ready:
            return True
        if _win_acls_failed:
            # 终审修复：失败已缓存，本次进程不再重跑慢 ACL（原每次执行 45s+）
            return False
        marker = _win_acls_marker_file()
        try:
            if os.path.isfile(marker):
                with open(marker, encoding="utf-8") as _f:
                    if _f.read().strip() == acct_name:
                        _win_acls_ready = True
                        return True
        except OSError:
            pass
        ok = True
        proj = _project_root()
        for _d in _SANDBOX_SENSITIVE_DIRS:
            _p = os.path.join(proj, _d)
            if os.path.isdir(_p) and not _win_ps_acl(_p, acct_name, "Read", "Deny"):
                ok = False
        venv_dir = os.path.dirname(os.path.dirname(sys.executable))
        if os.path.isdir(venv_dir) and not _win_ps_acl(venv_dir, acct_name, "ReadAndExecute", "Allow"):
            ok = False
        # Windows venv 的 python.exe 是启动器；基础 Python 安装在个人目录时，
        # 仅授权 venv 仍无法启动真正的解释器（启动器退出码 103，无 Python traceback）。
        base_python_dir = os.path.abspath(sys.base_prefix)
        if base_python_dir != os.path.abspath(venv_dir) and os.path.isdir(base_python_dir):
            if not _win_ps_acl(base_python_dir, acct_name, "ReadAndExecute", "Allow"):
                ok = False
        if ok:
            _win_acls_ready = True
            try:
                with open(marker, "w", encoding="utf-8") as _f:
                    _f.write(acct_name + "\n")
            except OSError as _e:
                _sandbox_logger().warning("沙箱 ACL 就绪标记写入失败（不影响本次运行）：%s", _e)
        else:
            _win_acls_failed = True
            _sandbox_logger().warning("沙箱 ACL 应用不完整：本进程将降级为进程内防护（重启后重试）")
        return ok


def _win_apply_tmp_acl(tmp_dir: str, acct_name: str) -> bool:
    """每次执行：授权沙箱账户读写执行临时目录。"""
    return _win_ps_acl(tmp_dir, acct_name, "Modify", "Allow")


def _win_run_as_account(acct, tmp_dir: str, tmp_path: str, stdin_text: str, timeout: int) -> dict:
    """以独立低权限账户运行沙箱子进程（IO 走临时文件，无管道句柄）。

    返回 {"stdout","stderr","returncode","timed_out"}；异常向上抛由调用方降级。
    """
    name, pwd = acct
    stdout_path = os.path.join(tmp_dir, "stdout.txt")
    stderr_path = os.path.join(tmp_dir, "stderr.txt")
    stdin_path = os.path.join(tmp_dir, "stdin.txt")
    if stdin_text:
        with open(stdin_path, "w", encoding="utf-8") as f:
            f.write(stdin_text)

    import ctypes
    from ctypes import wintypes  # noqa: F401
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class _STARTUPINFO(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
        ]

    advapi32.LogonUserW.restype = wintypes.BOOL
    advapi32.LogonUserW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                    wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.CreateProcessAsUserW.restype = wintypes.BOOL
    advapi32.CreateProcessAsUserW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                              ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
                                              wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                              ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    tok = wintypes.HANDLE()
    if not advapi32.LogonUserW(name, ".", pwd, 3, 0, ctypes.byref(tok)):  # LOGON32_LOGON_NETWORK
        raise RuntimeError(f"LogonUserW 失败（{ctypes.get_last_error()}）")
    try:
        si = _STARTUPINFO()
        si.cb = ctypes.sizeof(_STARTUPINFO)
        pi = _PROCESS_INFORMATION()
        cmdline = f'"{sys.executable}" -I -X utf8 -u "{tmp_path}"'
        # P0 终审修复：lpEnvironment 必须显式传白名单环境块——传 None 时子进程继承
        # 后端进程完整环境（含 .env 全部密钥），学生 print(os.environ) 即可 dump。
        # 与 Popen 路径显式传 _build_safe_env 的行为对齐（键值对已含密钥清空项）。
        _env_buf = ctypes.create_string_buffer(_build_win32_env_block(_build_safe_env(tmp_dir)))
        if not advapi32.CreateProcessAsUserW(
                tok, None, cmdline, None, None, False,
                0x08000000, ctypes.addressof(_env_buf), tmp_dir, ctypes.byref(si), ctypes.byref(pi)):  # CREATE_NO_WINDOW
            raise RuntimeError(f"CreateProcessAsUserW 失败（{ctypes.get_last_error()}）")
    finally:
        kernel32.CloseHandle(tok)

    # Job Object 内存上限（尽力而为，与 Popen 路径一致）
    # 终审十七批（P3）：保存 job 句柄，等待结束后 CloseHandle 触发
    # KILL_ON_JOB_CLOSE 整组清场（杀掉主进程派生的残余孙进程）
    _job_handle = _windows_assign_job(pi.hProcess)

    # 等待 / 超时终止
    wait_rc = kernel32.WaitForSingleObject(pi.hProcess, timeout * 1000)
    timed_out = wait_rc == 0x102  # WAIT_TIMEOUT
    if timed_out:
        kernel32.TerminateProcess(pi.hProcess, 1)
        kernel32.WaitForSingleObject(pi.hProcess, 5000)
    exit_code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
    kernel32.CloseHandle(pi.hProcess)
    kernel32.CloseHandle(pi.hThread)
    if _job_handle:
        kernel32.CloseHandle(_job_handle)

    def _read(p):
        # P1-5 终审修复：输出文件无大小上限时学生可写爆系统盘——
        # 只读前 200KB，读毕删除超限文件释放磁盘（tmp 目录本就由调用方清理）
        try:
            if os.path.getsize(p) > _OUTPUT_LIMIT_BYTES:
                with open(p, encoding="utf-8", errors="replace") as f:
                    data = f.read(_OUTPUT_LIMIT_CHARS)
                try:
                    os.remove(p)
                except OSError:
                    pass
                return data
            with open(p, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""
    stdout = _read(stdout_path)
    stderr = _read(stderr_path)
    if timed_out:
        stderr = f"执行超时（{timeout} 秒）" + (f"\n{stderr}" if stderr else "")
        exit_code.value = -1
    return {
        "stdout": stdout,
        "stderr": stderr,
        "returncode": exit_code.value,
        "timed_out": timed_out,
    }


# ── 沙箱执行限流（修复：run-code / notebook-run 无任何限流，可并发刷沙箱进程）──
_sandbox_run_times: dict[str, list[float]] = {}
_sandbox_run_lock = threading.Lock()


def check_sandbox_rate(student_id: str, max_per_minute: int = 20) -> None:
    """沙箱执行限流：单学生每分钟最多 max_per_minute 次。

    修复：原为进程内滑动窗口——多 worker 下上限放宽 N 倍（每 worker 各自
    计数）。改为 MongoDB 原子计数器（rate_limits 集合，与代理限流同构，
    跨 worker 精确）；MongoDB 不可用时回退进程内窗口（保底限流）。
    修复：计数器带 kind="sandbox" 字段，与代理 AI 请求限流（kind="proxy"）
    分离——原实现共用 {"student_id", "minute_key"} 键，聊天与运行代码
    互相消耗配额、误拦学生。
    超限抛 PermissionError，由路由层转 429。
    """
    # ── MongoDB 原子计数（主路径，跨 worker 精确）──
    try:
        from database import get_db
        db = get_db()
        now_dt = datetime.now()
        minute_key = now_dt.strftime("%Y%m%d%H%M")
        expires_at = utcnow() + timedelta(minutes=2)
        doc = db["rate_limits"].find_one_and_update(
            {"student_id": student_id, "minute_key": minute_key, "kind": "sandbox"},
            {"$inc": {"count": 1},
             "$set": {"expires_at": expires_at},
             "$setOnInsert": {"created_at": now_dt, "kind": "sandbox"}},
            upsert=True,
            return_document=True,
        )
        if doc and doc.get("count", 1) > max_per_minute:
            # 回滚超出部分的占位（与代理限流"预占+回滚"同构）
            db["rate_limits"].update_one(
                {"student_id": student_id, "minute_key": minute_key, "kind": "sandbox"},
                {"$inc": {"count": -1}},
            )
            raise PermissionError(f"代码执行过于频繁，请稍后再试（上限 {max_per_minute} 次/分钟）")
        return
    except PermissionError:
        raise
    except Exception:
        pass  # MongoDB 不可用 → 回退进程内窗口保底

    # ── 进程内滑动窗口（兜底）──
    now = _time.time()
    with _sandbox_run_lock:
        window = _sandbox_run_times.setdefault(student_id, [])
        cutoff = now - 60.0
        window[:] = [ts for ts in window if ts > cutoff]
        if not window:
            # 终审修复（P2）：窗口清空后直接删除该学生条目，惰性回收空闲键——
            # 原实现仅置空 list，Mongo 不可用的长运行期内存中每学生永久残留
            # 一个 list（学生数 × 空列表），与 _student_sem 30 分钟空闲回收同思路
            _sandbox_run_times.pop(student_id, None)
            window = _sandbox_run_times.setdefault(student_id, [])
        if len(window) >= max_per_minute:
            raise PermissionError(f"代码执行过于频繁，请稍后再试（上限 {max_per_minute} 次/分钟）")
        window.append(now)


def _set_resource_limits(timeout: int) -> None:
    """设置子进程资源限制（仅 POSIX 生效，Windows 静默跳过）。"""
    if not _HAS_RESOURCE:
        return
    try:
        # CPU 时间限制（秒）。留 1 秒缓冲给清理。
        cpu_limit = max(1, int(timeout) + 1)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
    except (ValueError, OSError):
        pass
    try:
        # 文件大小限制 10MB，防止写出巨型文件占满磁盘
        resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 1024 * 1024, 10 * 1024 * 1024))
    except (ValueError, OSError):
        pass
    try:
        # 内存上限（含堆/栈/映射），防内存炸弹（安全加固：原实现缺失此限制）
        resource.setrlimit(resource.RLIMIT_AS, (_SANDBOX_MEMORY_LIMIT_BYTES, _SANDBOX_MEMORY_LIMIT_BYTES))
    except (ValueError, OSError):
        pass
    try:
        # 进程数上限：限制 fork 派生（安全加固：ctypes fork 孤儿进程不受 timeout 控制）
        resource.setrlimit(resource.RLIMIT_NPROC, (16, 16))
    except (ValueError, OSError):
        pass


def _load_flow_trace(tmp_dir):
    """读取流程图运行轨迹（仅在 trace=True 时由 preamble 写入）。

    安全加固：轨迹文件位于学生可写临时目录，可能被学生替换为 FIFO/符号链接/
    超大文件。这里只接受普通文件（lstat + fstat 双重校验）、非阻塞打开、
    最多读取 _MAX_TRACE_BYTES 字节，避免挂死线程或整行读入导致 OOM。
    """
    entries = []
    truncated = False
    if not tmp_dir:
        return entries, truncated
    path = os.path.join(tmp_dir, "_flow_trace.jsonl")
    fd = None
    try:
        try:
            lst = os.lstat(path)
        except OSError:
            return entries, truncated
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return entries, truncated
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(path, flags)
        except OSError:
            return entries, truncated
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return entries, truncated
        if fst.st_size > _MAX_TRACE_BYTES:
            truncated = True
        chunks = []
        remaining = _MAX_TRACE_BYTES
        while remaining > 0:
            try:
                chunk = os.read(fd, min(65536, remaining))
            except (BlockingIOError, InterruptedError):
                break
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining <= 0:
            try:
                if os.read(fd, 1):
                    truncated = True
            except OSError:
                pass
        data = b"".join(chunks).decode("utf-8", "replace")
        for raw in data.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            ev = obj.get("e")
            if ev == "trunc":
                truncated = True
                continue
            if ev not in ("line", "call", "return"):
                continue
            try:
                entry = {
                    "e": ev,
                    "l": int(obj.get("l") or 0),
                    "f": str(obj.get("f") or "<module>")[:60],
                    "d": int(obj.get("d") or 0),
                }
            except Exception:
                continue
            v = obj.get("v")
            if isinstance(v, dict):
                snap = {}
                for k, val in list(v.items())[:12]:
                    if isinstance(k, str) and not k.startswith("__"):
                        snap[k[:30]] = str(val)[:80]
                entry["v"] = snap
            entries.append(entry)
            if len(entries) >= 2000:
                truncated = True
                break
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return entries, truncated


def _attach_flow_trace(out, tmp_dir, trace):
    if trace:
        entries, truncated = _load_flow_trace(tmp_dir)
        out["trace"] = entries
        out["trace_truncated"] = truncated
    return out


def run_code_sandbox(
    code: str,
    stdin_text: str = "",
    timeout: int = 10,
    prefix: str = "sandbox_",
    trace: bool = False,
) -> dict:
    """在隔离环境中执行 Python 代码。

    Args:
        code: Python 源码（必须 str，且建议限制长度）
        stdin_text: 标准输入
        timeout: 执行超时（秒）
        prefix: 临时文件前缀
        trace: 是否采集逐行执行轨迹（流程图回放用；默认关闭，不影响普通运行）

    Returns:
        {"stdout": str, "stderr": str, "returncode": int, "timed_out": bool}
        trace=True 时额外包含 "trace": list 与 "trace_truncated": bool
    """
    tmp_dir = None
    tmp_path = None
    timed_out = False
    # P0 修复：Windows 本地模式优先独立低权限账户执行（OS 级 ACL 隔离）。
    # 账户/ACL 任一环节不可用 → _use_acct_io=False，自动降级进程内沙箱。
    _use_acct_io = False
    _acct = None
    if os.name == "nt":
        try:
            _acct = _win_ensure_sandbox_account()
            if _acct and _win_ensure_platform_acls(_acct[0]):
                _use_acct_io = True
        except Exception as _e:
            _use_acct_io = False
            # P1-4 终审修复：降级必须显式可见（此前仅初始化期内部日志，此处
            # 每次降级执行补一条警告 + 监控指标，便于运维发现"无 OS 隔离"状态）
            try:
                from metrics import inc as _metrics_inc
                _metrics_inc("sandbox_os_isolation_degraded_total")
            except Exception:
                pass
            _sandbox_logger().warning(
                "沙箱 OS 级隔离初始化异常（%r），本地沙箱降级为进程内防护"
                "（可被函数内省绕过，仅纵深防御）；建议容器沙箱（SANDBOX_URL）", _e)
    if os.name == "nt" and not _use_acct_io:
        try:
            from metrics import inc as _metrics_inc
            _metrics_inc("sandbox_os_isolation_degraded_total")
        except Exception:
            pass
        _sandbox_logger().warning(
            "沙箱 OS 级隔离不可用（账户/ACL 未就绪），本地沙箱降级为进程内防护；"
            "建议容器沙箱（SANDBOX_URL）或检查部署权限与 deploy/sandbox_acct.txt")
    # 最后防线：stdin 超限直接拒绝（路由层已校验，此处兜底容器/worker 直连场景）
    if stdin_text and len(stdin_text) > _SANDBOX_STDIN_LIMIT_CHARS:
        return _attach_flow_trace({
            "stdout": "",
            "stderr": f"标准输入过长（上限 {_SANDBOX_STDIN_LIMIT_CHARS} 字符）",
            "returncode": -1,
            "timed_out": False,
        }, None, trace)
    # 监控：沙箱执行次数
    try:
        from metrics import inc as _metrics_inc
        _metrics_inc("sandbox_executions_total")
    except Exception:
        pass
    try:
        tmp_dir = tempfile.mkdtemp(prefix=prefix)
        tmp_path = os.path.join(tmp_dir, "user_code.py")

        # 预注入代码：
        #   1) plt.show() 自动保存 PNG → base64（无 GUI 方案）
        #   2) tkinter / pygame 提前拦截，给出友好错误提示
        #   3) 文件系统 / 命令执行 / 网络 防护（进程内纵深防御，非绝对边界）
        # 注意：tmp_dir / deny_roots 通过 repr() 安全转义，防止路径含引号时注入代码
        _tmp_dir_repr = repr(tmp_dir)
        # 平台自身敏感目录：源码(backend)、密钥配置(deploy)、全体学生数据(data)、
        # 前端静态资源(frontend——被篡改 JS 将投毒所有访问者)。
        # 另加系统敏感路径 /proc /sys /etc /root /dev（进程内 open 拦截，
        # 防止读取容器环境变量与内核信息；Windows 下这些路径不存在，无害）。
        # 终审修复（P1）：加 logs/ 与 /var/log——access.log 记录完整请求 URL，
        # 含网盘 raw 预览签名 token（10 分钟有效），学生代码读日志即可提取
        # 他人 token 横向下载网盘文件（本地沙箱模式下的真实泄露链）。
        # 放行 venv/site-packages 与学生自己的临时工作目录，避免误伤库与正常练习。
        _proj_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        _deny_roots = [os.path.join(_proj_root, _d) for _d in ("deploy", "data", "backend", "frontend", "logs")]
        _deny_roots += ["/proc", "/sys", "/etc", "/root", "/dev", "/var/log"]
        _deny_roots_repr = repr(_deny_roots)
        # P0 修复（纵深防御）：隐藏解释器真实路径——原实现 sys.executable
        # 直接泄露 venv 安装路径，学生据此可定位项目根（配合内省绕过读取
        # deploy/.env 的完整攻击链）。所有路径统一打码。
        _exec_hide = (
            "try:\n"
            "    import sys as _sx\n"
            "    _sx.executable = '<sandboxed-python>'\n"
            "except Exception:\n"
            "    pass\n"
        )
        _io_prefix = ""
        if _use_acct_io:
            # 独立账户路径无管道句柄：stdin/stdout/stderr 全部经临时文件
            # 传递（tmp 目录已对该账户授权 Modify）。dup2 保证 os.write(1)
            # 等直接 fd 写入同样落盘。
            _stdout_path = os.path.join(tmp_dir, "stdout.txt")
            _stderr_path = os.path.join(tmp_dir, "stderr.txt")
            _stdin_path = os.path.join(tmp_dir, "stdin.txt")
            _io_prefix = (
                "# 0) IO 重定向：独立低权限账户无管道，走临时文件\n"
                "import os as _sio, sys as _ssys\n"
                f"_so = open({_stdout_path!r}, 'w', encoding='utf-8', errors='replace', buffering=1)\n"
                f"_se = open({_stderr_path!r}, 'w', encoding='utf-8', errors='replace', buffering=1)\n"
                "_ssys.stdout = _so\n"
                "_ssys.stderr = _se\n"
                "_sio.dup2(_so.fileno(), 1)\n"
                "_sio.dup2(_se.fileno(), 2)\n"
                + (f"_ssys.stdin = open({_stdin_path!r}, encoding='utf-8')\n" if stdin_text else "")
                + "del _so, _se, _sio, _ssys\n"
            )
        # P1-5 修复：IO 重定向段（_io_prefix）不再拼入通用 preamble——账户路径
        # 执行前单独注入文件头，失败降级 Popen 前恢复原文件（见下方账户分支）。
        # 否则账户执行失败降级后，子进程仍把输出写向 tmp 下 stdout.txt
        # （随 tmp_dir 清理而丢失），Popen 管道恒空、学生结果静默丢失。
        # ── 流程图运行轨迹（仅在 trace=True 时注入，普通运行 preamble 完全不变）──
        _trace_head = ""
        _exec_default = (
            "# --- 学生代码隔离执行：独立全局命名空间，仅暴露 __builtins__/__name__/__file__ ---\n"
            "_sandbox_globals = {'__builtins__': __builtins__, '__name__': '__main__', '__file__': __file__}\n"
            "try:\n"
            "    exec(compile(" + repr(code) + ", '<student-code>', 'exec'), _sandbox_globals, _sandbox_globals)\n"
            "except SystemExit:\n"
            "    pass\n"
            "del _sandbox_globals\n"
        )
        _exec_block = _exec_default
        if trace:
            _trace_path = os.path.join(tmp_dir, "_flow_trace.jsonl")
            _trace_head = (
                "# --- flow trace collector (only when requested) ---\n"
                "import sys as _sft_sys, json as _sft_json\n"
                "def _sft_make_collector(_path):\n"
                "    import sys, json\n"
                "    from itertools import islice\n"
                "    fp = open(_path, 'w', encoding='utf-8', errors='replace', buffering=1)\n"
                "    st = {'n': 0, 'truncated': False, 'max': 800, 'chars': 0, 'max_chars': 600000}\n"
                "    def _safe(v, d=0):\n"
                "        try:\n"
                "            if v is None or isinstance(v, (bool, int, float)):\n"
                "                r = repr(v)\n"
                "            elif isinstance(v, str):\n"
                "                r = repr(v[:80]) if len(v) > 80 else repr(v)\n"
                "            elif isinstance(v, (bytes, bytearray)):\n"
                "                r = repr(v[:60]) if len(v) > 60 else repr(v)\n"
                "            elif d >= 2:\n"
                "                return '{…}' if isinstance(v, dict) else '[…]' if isinstance(v, (list, tuple, set, frozenset)) else '<' + type(v).__name__ + '>'\n"
                "            elif isinstance(v, (list, tuple)):\n"
                "                r = '[' + ', '.join(_safe(x, d + 1) for x in islice(v, 10)) + (', …' if len(v) > 10 else '') + ']'\n"
                "            elif isinstance(v, dict):\n"
                "                items = list(islice(v.items(), 8))\n"
                "                r = '{' + ', '.join(_safe(k, d + 1) + ': ' + _safe(x, d + 1) for k, x in items) + (', …' if len(v) > 8 else '') + '}'\n"
                "            elif isinstance(v, (set, frozenset)):\n"
                "                r = '{' + ', '.join(_safe(x, d + 1) for x in islice(v, 8)) + (', …' if len(v) > 8 else '') + '}'\n"
                "            else:\n"
                "                r = '<' + type(v).__name__ + '>'\n"
                "            return r if len(r) <= 80 else r[:79] + '…'\n"
                "        except Exception:\n"
                "            return '<值>'\n"
                "    def _snap(frame):\n"
                "        out = {}\n"
                "        try:\n"
                "            items = list(islice(frame.f_locals.items(), 40))\n"
                "        except Exception:\n"
                "            return out\n"
                "        for k, v in items:\n"
                "            if len(out) >= 12:\n"
                "                break\n"
                "            if not isinstance(k, str) or k.startswith('__'):\n"
                "                continue\n"
                "            out[k[:30]] = _safe(v)\n"
                "        return out\n"
                "    def _emit(obj):\n"
                "        try:\n"
                "            line = json.dumps(obj, ensure_ascii=False) + '\\n'\n"
                "            if st['chars'] + len(line) > st['max_chars']:\n"
                "                st['truncated'] = True\n"
                "                try: fp.write('{\"e\":\"trunc\"}\\n')\n"
                "                except Exception: pass\n"
                "                sys.settrace(None)\n"
                "                return False\n"
                "            fp.write(line)\n"
                "            st['chars'] += len(line)\n"
                "            return True\n"
                "        except Exception:\n"
                "            return False\n"
                "    def _depth(frame):\n"
                "        d = 0\n"
                "        fb = frame.f_back\n"
                "        while fb is not None and fb.f_code.co_filename == '<student-code>':\n"
                "            d += 1\n"
                "            fb = fb.f_back\n"
                "        return d\n"
                "    def _trace(frame, event, arg):\n"
                "        if frame.f_code.co_filename != '<student-code>':\n"
                "            return None\n"
                "        if st['n'] >= st['max'] or st['truncated']:\n"
                "            if not st['truncated']:\n"
                "                st['truncated'] = True\n"
                "                try: fp.write('{\"e\":\"trunc\"}\\n')\n"
                "                except Exception: pass\n"
                "            sys.settrace(None)\n"
                "            return None\n"
                "        try:\n"
                "            if event == 'call':\n"
                "                if frame.f_code.co_name != '<module>':\n"
                "                    st['n'] += 1\n"
                "                    if not _emit({'e': 'call', 'l': frame.f_lineno, 'f': frame.f_code.co_name[:60], 'd': _depth(frame)}):\n"
                "                        return None\n"
                "                return _trace\n"
                "            if event == 'line':\n"
                "                st['n'] += 1\n"
                "                if not _emit({'e': 'line', 'l': frame.f_lineno, 'f': frame.f_code.co_name[:60], 'd': _depth(frame), 'v': _snap(frame)}):\n"
                "                    return None\n"
                "                return _trace\n"
                "            if event == 'return':\n"
                "                if frame.f_code.co_name != '<module>':\n"
                "                    st['n'] += 1\n"
                "                    if not _emit({'e': 'return', 'l': frame.f_lineno, 'f': frame.f_code.co_name[:60], 'd': _depth(frame)}):\n"
                "                        return None\n"
                "                return _trace\n"
                "        except Exception:\n"
                "            pass\n"
                "        return _trace\n"
                "    def _run(_code):\n"
                "        _main = sys.modules.get('__main__')\n"
                "        if _main is not None:\n"
                "            for _k in [k for k in list(vars(_main)) if k.startswith('_sft_')]:\n"
                "                vars(_main).pop(_k, None)\n"
                "        _globals = {'__builtins__': __builtins__, '__name__': '__main__', '__file__': __file__}\n"
                "        sys.settrace(_trace)\n"
                "        try:\n"
                "            exec(compile(_code, '<student-code>', 'exec'), _globals, _globals)\n"
                "        except SystemExit:\n"
                "            pass\n"
                "        finally:\n"
                "            sys.settrace(None)\n"
                "            try: fp.close()\n"
                "            except Exception: pass\n"
                "    return _run\n"
                f"_sft_runner = _sft_make_collector({_trace_path!r})\n"
                "del _sft_make_collector\n"
                "# --- end flow trace head ---\n"
            )
            _exec_block = (
                "# --- 学生代码隔离执行（带运行轨迹采集）---\n"
                "_sft_runner(" + repr(code) + ")\n"
            )

        _preamble = (
            _exec_hide
            + _trace_head
            + "# --- sandbox preamble: GUI compatibility layer ---\n"
            "# 1) matplotlib 延迟加载：只有学生真的 import 时才加载，\n"
            "#    避免每次运行都付 matplotlib/numpy 约 2 秒的启动开销\n"
            "def _sandbox_show(*args, **kwargs):\n"
            "    import os as _os, base64 as _b64\n"
            "    import matplotlib.pyplot as _plt\n"
            f"    _png = _os.path.join({_tmp_dir_repr}, '_figure.png')\n"
            "    _plt.savefig(_png, dpi=100, bbox_inches='tight')\n"
            "    _plt.close('all')\n"
            "    with open(_png, 'rb') as _f:\n"
            "        _data = _b64.b64encode(_f.read()).decode()\n"
            "    print(f'__SANDBOX_FIGURE__:{_data}')\n"
            "# 2) tkinter / pygame: 服务端沙箱无显示器，提前拦截\n"
            "import builtins as __builtins__\n"
            "_orig_import = __builtins__.__import__\n"
            "def _sandbox_import(name, *args, __orig=_orig_import, __show=_sandbox_show, **kwargs):\n"
            "    _m = name.split('.')[0].lower()\n"
            "    if _m in ('tkinter', 'tk', 'pygame', 'turtle', 'pyglet', 'panda3d', 'pyqt5', 'pyqt6', 'pyside2', 'pyside6', 'wx'):\n"
            "        raise ImportError(\n"
            f"            f'沙箱环境不支持 \"{{name}}\"（需要图形界面/显示器）。'\n"
            "            f'\\n替代方案：'\n"
            "            f'\\n  - 数据可视化 → matplotlib（plt.show() 自动显示在 Notebook 中）'\n"
            "            f'\\n  - 游戏开发 → 请在本地 Python 环境中运行'\n"
            "        )\n"
            "    if _m == 'matplotlib':\n"
            "        _mod = __orig(name, *args, **kwargs)\n"
            "        if name == 'matplotlib':\n"
            "            try:\n"
            "                _mod.use('Agg')\n"
            "            except Exception:\n"
            "                pass\n"
            "            try:\n"
            "                import sys as _sys\n"
            "                _plt = _sys.modules.get('matplotlib.pyplot')\n"
            "                if _plt is not None:\n"
            "                    _plt.show = __show\n"
            "            except Exception:\n"
            "                pass\n"
            "        elif name == 'matplotlib.pyplot':\n"
            "            try:\n"
            "                _mod.show = __show\n"
            "            except Exception:\n"
            "                pass\n"
            "        return _mod\n"
            "    return __orig(name, *args, **kwargs)\n"
            "__builtins__.__import__ = _sandbox_import\n"
            "# 将原始 import 捕获到 _sandbox_import 的默认参数中，故此处删除全局名不影响导入，\n"
            "# 同时防止学生代码通过 _orig_import 绕过导入过滤。\n"
            "del _orig_import\n"
            "# 3) 文件系统防护：禁止读写平台自身目录（源码/密钥配置/其他学生数据）\n"
            "#    说明：进程内防护属纵深防御，非绝对安全边界——函数内省（__defaults__/__globals__）\n"
            "#    与库的 C 层读取在理论上可绕过，真正的隔离由容器/OS 层（独立用户 + 目录 ACL）保证。\n"
            "#    本修复已做到：学生代码经 exec 隔离执行，模块级不保留任何名称（含原始句柄），\n"
            "#    _io.open（C 层 builtins.open 实现）一并替换，堵住全部非内省利用路径。\n"
            "import os as _os2, builtins as _b2\n"
            f"_SANDBOX_DENY = [_os2.path.realpath(_p) for _p in {_deny_roots_repr}]\n"
            "def _sandbox_in_deny(_p, _os=_os2, _deny=_SANDBOX_DENY):\n"
            "    try:\n"
            "        _rp = _os.path.realpath(_os.fspath(_p))\n"
            "    except Exception:\n"
            "        return False\n"
            "    for _root in _deny:\n"
            "        if _rp == _root or _rp.startswith(_root + _os.sep):\n"
            "            return True\n"
            "    return False\n"
            "_sandbox_orig_open = _b2.open\n"
            "def _sandbox_open(_file, *args, _orig=_sandbox_orig_open, _deny=_sandbox_in_deny, _os=_os2, **kwargs):\n"
            "    if isinstance(_file, (str, bytes, _os.PathLike)) and _deny(_file):\n"
            "        raise PermissionError('沙箱禁止访问平台目录（源码/配置/其他学生数据）')\n"
            "    return _orig(_file, *args, **kwargs)\n"
            "_b2.open = _sandbox_open\n"
            "try:\n"
            "    import io as _io2\n"
            "    _io2.open = _sandbox_open\n"
            "except Exception:\n"
            "    pass\n"
            "_sandbox_orig_os_open = _os2.open\n"
            "def _sandbox_os_open(_path, *args, _orig=_sandbox_orig_os_open, _deny=_sandbox_in_deny, **kwargs):\n"
            "    if _deny(_path):\n"
            "        raise PermissionError('沙箱禁止访问平台目录')\n"
            "    return _orig(_path, *args, **kwargs)\n"
            "_os2.open = _sandbox_os_open\n"
            "# 4) 命令执行防护：禁用 shell / 进程派生\n"
            "def _sandbox_blocked_exec(*args, **kwargs):\n"
            "    raise PermissionError('沙箱禁止执行系统命令 / 派生进程')\n"
            "for _fn in ('system','popen','execv','execve','execvp','execvpe','execl','execle','execlp','execlpe','spawnv','spawnve','spawnl','spawnle','spawnlp','spawnlpe','posix_spawn','posix_spawnp','fork','forkpty','mkfifo','mknod','startfile','_popen'):\n"
            "    if hasattr(_os2, _fn):\n"
            "        try: setattr(_os2, _fn, _sandbox_blocked_exec)\n"
            "        except Exception: pass\n"
            "try:\n"
            "    import subprocess as _sp2\n"
            "    for _fn in ('Popen','run','call','check_call','check_output','getoutput','getstatusoutput'):\n"
            "        if hasattr(_sp2, _fn):\n"
            "            try: setattr(_sp2, _fn, _sandbox_blocked_exec)\n"
            "            except Exception: pass\n"
            "except Exception:\n"
            "    pass\n"
            "# 4.5) C 层进程派生补丁：_winapi/_posixsubprocess 不经过 os/subprocess 包装，可绕过上方补丁\n"
            "try:\n"
            "    import _winapi as _wa\n"
            "    _wa.CreateProcess = _sandbox_blocked_exec\n"
            "    _wa.CreatePipe = _sandbox_blocked_exec\n"
            "    _wa.WaitForSingleObject = _sandbox_blocked_exec\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    import _posixsubprocess as _psp\n"
            "    _psp.fork_exec = _sandbox_blocked_exec\n"
            "except Exception:\n"
            "    pass\n"
            "# 4.6) 底层 C 模块补丁：nt（Windows）/ posix（Linux）不经过 os 包装，\n"
            "#      可完全绕过上方补丁（os.system 与 nt.system 是独立 C 函数对象）。\n"
            "#      命令执行全部置为 blocked；open 用与 os.open 相同的 deny 检查包装。\n"
            "try:\n"
            "    import nt as _nt_sb\n"
            "    for _fn in ('system','popen','_popen','spawnv','spawnve','spawnl','spawnle','spawnlp','spawnlpe','execv','execve','execvp','execvpe','execl','execle','execlp','execlpe','startfile'):\n"
            "        if hasattr(_nt_sb, _fn):\n"
            "            try: setattr(_nt_sb, _fn, _sandbox_blocked_exec)\n"
            "            except Exception: pass\n"
            "    _sandbox_orig_nt_open = _nt_sb.open\n"
            "    def _sandbox_nt_open(_path, *args, _orig=_sandbox_orig_nt_open, _deny=_sandbox_in_deny, **kwargs):\n"
            "        if _deny(_path):\n"
            "            raise PermissionError('沙箱禁止访问平台目录')\n"
            "        return _orig(_path, *args, **kwargs)\n"
            "    _nt_sb.open = _sandbox_nt_open\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    import posix as _posix_sb\n"
            "    for _fn in ('system','popen','fork','forkpty','spawnv','spawnve','spawnl','spawnle','spawnlp','spawnlpe','posix_spawn','posix_spawnp','execv','execve','execvp','execvpe','execl','execle','execlp','execlpe'):\n"
            "        if hasattr(_posix_sb, _fn):\n"
            "            try: setattr(_posix_sb, _fn, _sandbox_blocked_exec)\n"
            "            except Exception: pass\n"
            "    _sandbox_orig_posix_open = _posix_sb.open\n"
            "    def _sandbox_posix_open(_path, *args, _orig=_sandbox_orig_posix_open, _deny=_sandbox_in_deny, **kwargs):\n"
            "        if _deny(_path):\n"
            "            raise PermissionError('沙箱禁止访问平台目录')\n"
            "        return _orig(_path, *args, **kwargs)\n"
            "    _posix_sb.open = _sandbox_posix_open\n"
            "except Exception:\n"
            "    pass\n"
            "# 5) 网络防护：禁止建立连接与 UDP/DNS 外传（阻断内网服务访问与数据外泄）\n"
            "try:\n"
            "    import socket as _sock2\n"
            "    def _sandbox_blocked_connect(*args, **kwargs):\n"
            "        raise PermissionError('沙箱禁止发起网络连接')\n"
            "    _sock2.socket.connect = _sandbox_blocked_connect\n"
            "    _sock2.socket.connect_ex = _sandbox_blocked_connect\n"
            "    _sock2.create_connection = _sandbox_blocked_connect\n"
            "    # 修复：UDP sendto/sendmsg 未被拦截，可绕过 TCP connect 限制外传数据；\n"
            "    # DNS 解析 getaddrinfo 未拦截，可做 DNS 隧道外传。一并封堵。\n"
            "    _sock2.socket.sendto = _sandbox_blocked_connect\n"
            "    _sock2.socket.sendmsg = _sandbox_blocked_connect\n"
            "    _sock2.getaddrinfo = _sandbox_blocked_connect\n"
            "    _sock2.getnameinfo = _sandbox_blocked_connect\n"
            "    _sock2.gethostbyname = _sandbox_blocked_connect\n"
            "    _sock2.gethostbyname_ex = _sandbox_blocked_connect\n"
            "    _sock2.gethostbyaddr = _sandbox_blocked_connect\n"
            "    _sock2.sethostname = _sandbox_blocked_connect\n"
            "except Exception:\n"
            "    pass\n"
            "# 5.5) C 层 socket 补丁：_socket.getaddrinfo 可做 DNS 隧道外传，绕过上方 Python 层补丁\n"
            "try:\n"
            "    import _socket as _sockc\n"
            "    _sockc.getaddrinfo = _sandbox_blocked_connect\n"
            "    _sockc.gethostbyname = _sandbox_blocked_connect\n"
            "except Exception:\n"
            "    pass\n"
            "# 6) 动态库加载防护：ctypes.CDLL 可直达 libc.system 绕过全部进程内补丁（安全加固）\n"
            "try:\n"
            "    import ctypes as _ctypes\n"
            "    def _sandbox_blocked_cdll(*args, **kwargs):\n"
            "        raise PermissionError('沙箱禁止加载动态库 / 调用原生代码')\n"
            "    for _n in ('CDLL','PyDLL','WinDLL','OleDLL','windll','oledll','pydll','cdll','pythonapi'):\n"
            "        _obj = getattr(_ctypes, _n, None)\n"
            "        if _obj is not None:\n"
            "            try: setattr(_ctypes, _n, _sandbox_blocked_cdll)\n"
            "            except Exception: pass\n"
            "    try:\n"
            "        import _ctypes as _c2\n"
            "        for _n in ('dlopen','LoadLibrary','LoadLibraryEx','FreeLibrary'):\n"
            "            if hasattr(_c2, _n):\n"
            "                try: setattr(_c2, _n, _sandbox_blocked_cdll)\n"
            "                except Exception: pass\n"
            "    except Exception:\n"
            "        pass\n"
            "except Exception:\n"
            "    pass\n"
            "# 7) 底层 _io.open 拦截：builtins.open 与 io.open 在 CPython 中实现于 C 层（_io.open），\n"
            "#    若只替换 Python 层包装，学生可 import _io 直接取回原始 C 函数绕过全部文件拦截。\n"
            "try:\n"
            "    import _io as _io3\n"
            "    def _sandbox_io_open(_file, *args, _orig=_sandbox_orig_open, _deny=_sandbox_in_deny, _os=_os2, **kwargs):\n"
            "        if isinstance(_file, (str, bytes, _os.PathLike)) and _deny(_file):\n"
            "            raise PermissionError('沙箱禁止访问平台目录（源码/配置/其他学生数据）')\n"
            "        return _orig(_file, *args, **kwargs)\n"
            "    _io3.open = _sandbox_io_open\n"
            "    # open_code 是 importlib 读取 Python 源码的入口（含 PEP 263 编码声明处理），\n"
            "    # 也必须是学生不可用的攻击面——用原始 C 实现 + deny 检查包装，避免破坏编码解析。\n"
            "    _sandbox_orig_open_code = _io3.open_code\n"
            "    def _sandbox_open_code(_path, *args, _orig=_sandbox_orig_open_code, _deny=_sandbox_in_deny, **kwargs):\n"
            "        if _deny(_path):\n"
            "            raise PermissionError('沙箱禁止访问平台目录（源码/配置/其他学生数据）')\n"
            "        return _orig(_path, *args, **kwargs)\n"
            "    _io3.open_code = _sandbox_open_code\n"
            "    try:\n"
            "        import io as _io4\n"
            "        _io4.open_code = _sandbox_open_code\n"
            "    except Exception:\n"
            "        pass\n"
            "except Exception:\n"
            "    pass\n"
            "# 7.5) V4.4.6 修复：_io.FileIO / io.FileIO（C 层文件对象构造器）可直接构造绕过\n"
            "#      open 拦截——将其替换为 deny 检查包装（模块属性替换；io.open 内部 C 引用\n"
            "#      不受影响，其入口已由 _sandbox_open 拦截）。\n"
            "try:\n"
            "    import io as _io5\n"
            "    _sandbox_orig_fileio = _io5.FileIO\n"
            "    def _sandbox_fileio(_file, *args, _orig=_sandbox_orig_fileio, _deny=_sandbox_in_deny, _os=_os2, **kwargs):\n"
            "        if isinstance(_file, (str, bytes, _os.PathLike)) and _deny(_file):\n"
            "            raise PermissionError('沙箱禁止访问平台目录（源码/配置/其他学生数据）')\n"
            "        return _orig(_file, *args, **kwargs)\n"
            "    _io5.FileIO = _sandbox_fileio\n"
            "    try:\n"
            "        import _io as _io6\n"
            "        _io6.FileIO = _sandbox_fileio\n"
            "    except Exception:\n"
            "        pass\n"
            "except Exception:\n"
            "    pass\n"
            "# 8) V4.4.6 修复：os 文件管理函数（remove/unlink/rename/listdir/stat 等）此前未\n"
            "#    修补，可绕过 open 拦截枚举/删除平台目录——逐一以 deny 检查包装（学生仍可\n"
            "#    正常管理自己的 tmp 目录）。\n"
            "for _fn in ('remove','unlink','rmdir','removedirs','rename','renames','replace',\n"
            "            'listdir','scandir','stat','lstat','access','chmod','chown','truncate',\n"
            "            'utime','lexists','exists','readlink','link','symlink'):\n"
            "    _orig_fn = getattr(_os2, _fn, None)\n"
            "    if _orig_fn is not None:\n"
            "        try:\n"
            "            def _sandbox_deny_wrap(_p, *args, _orig=_orig_fn, _deny=_sandbox_in_deny, _os=_os2, **kwargs):\n"
            "                if isinstance(_p, (str, bytes, _os.PathLike)) and _deny(_p):\n"
            "                    raise PermissionError('沙箱禁止访问平台目录（源码/配置/其他学生数据）')\n"
            "                return _orig(_p, *args, **kwargs)\n"
            "            setattr(_os2, _fn, _sandbox_deny_wrap)\n"
            "        except Exception:\n"
            "            pass\n"
            "# 9) V4.4.6 修复：nt/posix（C 模块）的文件管理函数同 8——不经过 os 包装，\n"
            "    #    可完全绕过上方补丁。\n"
            "try:\n"
            "    import nt as _nt2\n"
            "    for _fn in ('remove','unlink','rmdir','rename','renames','replace','listdir','scandir','stat','lstat','access','chmod','chown','truncate','utime','readlink','link','symlink'):\n"
            "        _orig_fn = getattr(_nt2, _fn, None)\n"
            "        if _orig_fn is not None:\n"
            "            try:\n"
            "                def _sandbox_nt_deny(_p, *args, _orig=_orig_fn, _deny=_sandbox_in_deny, _os=_os2, **kwargs):\n"
            "                    if isinstance(_p, (str, bytes, _os.PathLike)) and _deny(_p):\n"
            "                        raise PermissionError('沙箱禁止访问平台目录')\n"
            "                    return _orig(_p, *args, **kwargs)\n"
            "                setattr(_nt2, _fn, _sandbox_nt_deny)\n"
            "            except Exception:\n"
            "                pass\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    import posix as _posix2\n"
            "    for _fn in ('remove','unlink','rmdir','rename','renames','replace','listdir','scandir','stat','lstat','access','chmod','chown','truncate','utime','readlink','link','symlink'):\n"
            "        _orig_fn = getattr(_posix2, _fn, None)\n"
            "        if _orig_fn is not None:\n"
            "            try:\n"
            "                def _sandbox_posix_deny(_p, *args, _orig=_orig_fn, _deny=_sandbox_in_deny, _os=_os2, **kwargs):\n"
            "                    if isinstance(_p, (str, bytes, _os.PathLike)) and _deny(_p):\n"
            "                        raise PermissionError('沙箱禁止访问平台目录')\n"
            "                    return _orig(_p, *args, **kwargs)\n"
            "                setattr(_posix2, _fn, _sandbox_posix_deny)\n"
            "            except Exception:\n"
            "                pass\n"
            "except Exception:\n"
            "    pass\n"
            "# 10) V4.4.6 修复：C 层 _socket.socket 的 connect 槽位无法 setattr，用 Python\n"
            "    #    子类包装后替换模块属性——import _socket 取到的是拦截版本（Python 层\n"
            "    #    socket.socket 的方法替换在步骤 5 已完成，双路径均拦截）。\n"
            "try:\n"
            "    import _socket as _sockc3\n"
            "    class _SandboxSocketProxy(_sockc3.socket):\n"
            "        def connect(self, *a, **k):\n"
            "            raise PermissionError('沙箱禁止发起网络连接')\n"
            "        def connect_ex(self, *a, **k):\n"
            "            raise PermissionError('沙箱禁止发起网络连接')\n"
            "        def sendto(self, *a, **k):\n"
            "            raise PermissionError('沙箱禁止发送数据')\n"
            "        def sendmsg(self, *a, **k):\n"
            "            raise PermissionError('沙箱禁止发送数据')\n"
            "    _sockc3.socket = _SandboxSocketProxy\n"
            "except Exception:\n"
            "    pass\n"
            "try:\n"
            "    import socket as _sock3\n"
            "    for _fn in ('sendto','sendmsg'):\n"
            "        if hasattr(_sock3.socket, _fn):\n"
            "            try: setattr(_sock3.socket, _fn, _sandbox_blocked_connect)\n"
            "            except Exception: pass\n"
            "except Exception:\n"
            "    pass\n"
            "# --- 安全清除：删除全部防护名称（函数名、模块引用、原始句柄、常量）。\n"
            "# 防护函数体所需依赖已全部通过默认参数捕获，模块级不留任何名称——\n"
            "# 学生代码（经 exec 隔离执行）与 import __main__ 均无法按名称拿到任何句柄。\n"
            "# 剩余风险：函数对象内省（builtins.open.__defaults__ 等）与库 C 层读取理论上可绕过，\n"
            "# 由容器/OS 层隔离（独立用户 + 目录 ACL）兜底。 ---\n"
            "# 修复（V5.1）：原为无条件 del——matplotlib 未安装时 _mpl/_plt/_sandbox_show\n"
            "# 从未定义（上方 try/except 跳过），del 抛 NameError 使预留的清理段中断，\n"
            "# 学生代码在本文件第 ~300 行之前即崩溃（stdout 为空 + 晦涩 traceback），\n"
            "# 未装 matplotlib 的部署上「代码运行」整体失效。改为 globals().pop(name, None)\n"
            "# 逐名安全删除：缺失名称静默跳过，其余名称一律清除（安全语义不降级）。\n"
            "_sandbox_purge_names = (\n"
            "    '_mpl', '_plt', '_sandbox_show', '_sandbox_import', '_sandbox_in_deny',\n"
            "    '_sandbox_orig_open', '_sandbox_open', '_sandbox_io_open',\n"
            "    '_sandbox_open_code', '_sandbox_orig_open_code',\n"
            "    '_sandbox_orig_os_open', '_sandbox_os_open',\n"
            "    '_sandbox_blocked_exec', '_sandbox_blocked_connect', '_sandbox_blocked_cdll',\n"
            "    '_sandbox_orig_fileio', '_sandbox_fileio',\n"
            "    '_orig_fn', '_sandbox_deny_wrap', '_sandbox_nt_deny', '_sandbox_posix_deny',\n"
            "    '_nt_sb', '_sandbox_orig_nt_open', '_sandbox_nt_open',\n"
            "    '_posix_sb', '_sandbox_orig_posix_open', '_sandbox_posix_open',\n"
            "    '_nt2', '_posix2', '_sockc3', '_SandboxSocketProxy', '_sock3', '_io5', '_io6',\n"
            "    '_b2', '_os2', '_io2', '_io3', '_io4', '_sp2', '_sock2', '_ctypes', '_c2', '_SANDBOX_DENY',\n"
            ")\n"
            "for _n in _sandbox_purge_names:\n"
            "    globals().pop(_n, None)\n"
            "del _n, _sandbox_purge_names\n"
            + _exec_block
            + "# --- end preamble ---\n"
        )

        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(_preamble)

        # ── P0 修复主路径：独立低权限账户执行（Windows 本地模式）──
        # 临时目录先授权账户（Modify），再以该账户启动子进程；输出经
        # tmp 下 stdout.txt/stderr.txt 落盘。任何异常降级到下方 Popen 路径
        # （进程内防护 + 警告已在初始化时给出）。
        _base_preamble = None
        if _use_acct_io and _acct and _win_apply_tmp_acl(tmp_dir, _acct[0]):
            # P1-5：IO 重定向段仅在账户执行前注入文件头（preamble 已不含）；
            # 无论成功失败，finally 恢复无重定向版本——降级 Popen 时子进程
            # 输出才能回到管道（否则写向 tmp 文件、随目录清理静默丢失）
            if _io_prefix:
                with open(tmp_path, "r", encoding="utf-8") as _f:
                    _base_preamble = _f.read()
                with open(tmp_path, "w", encoding="utf-8") as _f:
                    _f.write(_io_prefix + _base_preamble)
            try:
                _acct_result = _win_run_as_account(
                    _acct, tmp_dir, tmp_path, stdin_text, timeout)
                stdout = _acct_result["stdout"] or ""
                stderr = _acct_result["stderr"] or ""
                returncode = _acct_result["returncode"]
                timed_out = _acct_result["timed_out"]
                if len(stdout) > _OUTPUT_LIMIT_CHARS:
                    stdout = stdout[:_OUTPUT_LIMIT_CHARS] + "\n...（输出过长已截断）"
                if len(stderr) > _OUTPUT_LIMIT_CHARS:
                    stderr = stderr[:_OUTPUT_LIMIT_CHARS] + "\n...（输出过长已截断）"
                return _attach_flow_trace({
                    "stdout": stdout,
                    "stderr": stderr,
                    "returncode": returncode,
                    "timed_out": timed_out,
                }, tmp_dir, trace)
            except Exception as _e:
                _sandbox_logger().warning("账户沙箱执行失败，降级为进程内沙箱: %s", _e)
            finally:
                if _base_preamble is not None:
                    with open(tmp_path, "w", encoding="utf-8") as _f:
                        _f.write(_base_preamble)

        safe_env = _build_safe_env(tmp_dir)
        # 启动参数：Popen（与 run 语义等价，但可在子进程启动后立即挂入 Job Object）
        popen_kwargs = {
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": safe_env,
            "cwd": tmp_dir,
        }
        if os.name != "nt":
            # P0 修复（POSIX 本地模式）：root 时把 tmp 目录让渡给 nobody——
            # 配合 preexec 内 setuid 降权，子进程才有读写权限（其他路径不变）
            # P1-4 终审修复：非 root（普通用户 / 容器内 appuser）运行且未走
            # 容器沙箱时子进程与后端同权限、无 OS 级隔离——一次性告警 + 指标
            # 终审十七批（P3）：start_new_session——子进程成为新会话/进程组长，
            # 超时时 os.killpg 可整组杀死（原仅 proc.kill() 杀直接子进程，
            # 学生代码派生的孙进程存活并持续占用 CPU/内存）
            popen_kwargs["start_new_session"] = True
            _posix_isolated = False
            try:
                if os.geteuid() == 0:
                    import pwd as _pwd
                    _pw = _pwd.getpwnam("nobody")
                    os.chown(tmp_dir, _pw.pw_uid, _pw.pw_gid)
                    _posix_isolated = True
            except Exception:
                pass
            if not _posix_isolated:
                _warn_posix_no_isolation()
            popen_kwargs["preexec_fn"] = _set_resource_limits_factory(timeout)
        else:
            # Windows：CREATE_NO_WINDOW 防弹窗；Job Object 内存上限见下
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]

        # Popen 启动失败由外层 except Exception 统一兜底
        # 修复（审查遗留）：原缺 stdin=PIPE——proc.stdin 为 None 时
        # communicate(input=...) 在 Python 3.11 静默丢弃输入，学生代码
        # 的 stdin 恒为空（input() 永远读到 EOF）。仅非账户路径使用
        # 管道（账户路径走 stdin.txt 文件）。
        proc = subprocess.Popen(
            [sys.executable, "-I", "-X", "utf8", "-u", tmp_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        # Windows 内存上限：子进程刚启动即挂入 Job Object（毫秒级窗口期，
        # 失败仅减弱防护强度，超时兜底仍在）。终审十七批（P3）：保存 job
        # 句柄，等待结束后 CloseHandle 触发 KILL_ON_JOB_CLOSE 整组清场。
        _job_handle = 0
        if os.name == "nt":
            _job_handle = _windows_assign_job_memory(proc)
        # P1-5 终审修复：原 communicate() 把子进程全部输出完整读入内存后才截断
        # ——学生代码 10 秒内可写数百 MB（Windows 无 RLIMIT 限制），直接打挂
        # 后端进程内存。改为双线程分块 drain + 200KB 上限：超限后继续读管道
        # （防止子进程写阻塞）但丢弃数据，内存有界。
        _OUTPUT_LIMIT = _OUTPUT_LIMIT_CHARS  # 模块级常量（与账户路径共用）
        _stdout_buf: list[str] = [""]
        _stderr_buf: list[str] = [""]
        _stdout_trunc: list[bool] = [False]
        _stderr_trunc: list[bool] = [False]

        def _drain(pipe, sink, trunc):
            try:
                # 注意：TextIOWrapper 在 Python 3.11 无 read1（3.12+ 才有），
                # 必须走底层 BufferedReader.buffer.read1（阻塞按块返回 bytes）
                _buf = pipe.buffer
                while True:
                    chunk = _buf.read1(65536)
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", "replace")
                    if not trunc[0]:
                        if len(sink[0]) < _OUTPUT_LIMIT:
                            sink[0] = sink[0] + text
                        else:
                            trunc[0] = True
            except Exception:
                pass
            finally:
                try:
                    pipe.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, _stdout_buf, _stdout_trunc), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, _stderr_buf, _stderr_trunc), daemon=True)
        t_out.start()
        t_err.start()

        # stdin 写入放独立线程：子进程不读 stdin 时管道缓冲（默认 64KB）写满
        # 会阻塞主线程——原 communicate 内部有通信线程处理，此处等价实现
        if stdin_text:
            def _write_stdin(p, data):
                try:
                    p.write(data)
                except Exception:
                    pass
                try:
                    p.close()
                except Exception:
                    pass
            threading.Thread(target=_write_stdin, args=(proc.stdin, stdin_text), daemon=True).start()
        else:
            try:
                proc.stdin.close()
            except Exception:
                pass

        try:
            returncode = proc.wait(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
            returncode = -1
            # 终审十七批（P3）：POSIX 杀整组进程——proc.kill() 只杀直接子进程，
            # 学生代码派生的孙进程超时后存活并持续占用资源。start_new_session
            # 已让子进程成为组长，killpg 一次清场；组不存在时回退单杀。
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            else:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)  # 等待进程终止，回收句柄
            except Exception:
                pass
        finally:
            # 终审十七批（P3）：无论正常结束还是超时，关闭 job 句柄——
            # 正常完成时 job 已空、关闭无副作用；超时路径整组杀死残余孙进程
            if _job_handle:
                try:
                    import ctypes as _ctypes
                    _ctypes.windll.kernel32.CloseHandle(_job_handle)
                except Exception:
                    pass
        t_out.join(timeout=3)
        t_err.join(timeout=3)
        stdout = _stdout_buf[0]
        stderr = _stderr_buf[0]
        if timed_out:
            stderr = f"执行超时（{timeout} 秒）" + (f"\n{stderr}" if stderr else "")

        # 输出截断（drain 已限长，此处补截断提示；原超时分支 e.stdout 部分
        # 输出由 drain 线程持续读取，行为一致）
        if _stdout_trunc[0]:
            stdout = stdout + "\n...（输出过长已截断）"
        if _stderr_trunc[0]:
            stderr = stderr + "\n...（输出过长已截断）"

        return _attach_flow_trace({
            "stdout": stdout,
            "stderr": stderr,
            "returncode": returncode,
            "timed_out": timed_out,
        }, tmp_dir, trace)
    except Exception as e:
        # 终审修复（P2-01）：异常详情（含路径等内部信息）只记日志，不回显给学生
        _sandbox_logger().error("沙箱执行异常（prefix=%s）：%r", prefix, e, exc_info=True)
        return _attach_flow_trace({
            "stdout": "",
            "stderr": "沙箱执行异常，请重试",
            "returncode": -1,
            "timed_out": False,
        }, None, trace)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if tmp_dir and os.path.isdir(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _set_resource_limits_factory(timeout: int):
    """为 subprocess.preexec_fn 构造子进程资源限制设置函数。"""
    def _apply():
        _set_resource_limits(timeout)
        # P0 修复（尽力而为，POSIX 本地模式）：以 root 启动时降权到 nobody。
        # 与 Windows 账户隔离同理——进程内补丁可被函数内省绕过，OS 级
        # 用户/权限边界才是可靠防线。非 root 运行（Docker 容器内 appuser、
        # 普通用户）无需降权。tmp 目录已在父进程 chown 给 nobody。
        try:
            if os.geteuid() == 0:
                import pwd as _pwd
                _pw = _pwd.getpwnam("nobody")
                os.setgid(_pw.pw_gid)
                os.setuid(_pw.pw_uid)
        except Exception:
            pass
    return _apply


def run_code_isolated(code: str, stdin_text: str = "", timeout: int = 10, prefix: str = "sandbox_", trace: bool = False) -> dict:
    """沙箱统一入口（V4.4.6）：优先容器隔离执行，否则本地子进程沙箱。

    容器模式（SANDBOX_URL 配置时，Docker Compose 部署默认开启）：
      学生代码改由独立沙箱容器执行——容器不挂载任何业务数据/密钥卷、根文件系统
      read-only、cap_drop ALL、no-new-privileges、无外网（独立内部网络），
      即便代码完全逃逸进程内补丁也无法触碰宿主敏感数据。这是 OS 级隔离边界。

    本地模式（Windows 裸机 / SANDBOX_URL 留空）：
      进程内补丁 + 资源限制 + 环境变量清洗，为纵深防御而非绝对安全边界。
      生产环境强烈建议使用容器模式，或按部署文档为沙箱子进程配置
      独立低权限账户 + 目录 ACL（Windows 服务账户 / Linux 独立 uid）。
    """
    from config import settings
    # 容器模式同样先行校验 stdin（worker /run 也会拒绝，此处提前失败免网络往返）
    if stdin_text and len(stdin_text) > _SANDBOX_STDIN_LIMIT_CHARS:
        return _attach_flow_trace({
            "stdout": "",
            "stderr": f"标准输入过长（上限 {_SANDBOX_STDIN_LIMIT_CHARS} 字符）",
            "returncode": -1,
            "timed_out": False,
        }, None, trace)
    url = (getattr(settings, "SANDBOX_URL", "") or "").strip()
    if not url:
        return run_code_sandbox(code, stdin_text=stdin_text, timeout=timeout, prefix=prefix, trace=trace)

    # ── 容器模式：转发到沙箱 worker 服务 ──
    try:
        import httpx
        auth = (getattr(settings, "SANDBOX_AUTH", "") or "").strip()
        headers = {"X-Sandbox-Auth": auth} if auth else {}
        resp = httpx.post(
            url.rstrip("/") + "/run",
            json={"code": code, "stdin": stdin_text, "timeout": timeout, "trace": bool(trace)},
            headers=headers,
            timeout=timeout + 5,
        )
        if resp.status_code == 200:
            data = resp.json()
            out = {
                "stdout": data.get("stdout", ""),
                "stderr": data.get("stderr", ""),
                "returncode": int(data.get("returncode", -1)),
                "timed_out": bool(data.get("timed_out", False)),
            }
            if trace:
                tr = data.get("trace")
                out["trace"] = tr if isinstance(tr, list) else []
                out["trace_truncated"] = bool(data.get("trace_truncated", False))
            return out
        # 终审四批（P3）：错误详情（响应体可能含内部路径/服务内部信息）仅落日志，
        # 不再原样回显给学生（stderr 直接展示在代码运行面板上）。
        _sandbox_logger().warning("沙箱服务错误（HTTP %s）：%s", resp.status_code, resp.text[:500])
        return _attach_flow_trace({
            "stdout": "",
            "stderr": f"沙箱服务错误（HTTP {resp.status_code}），请联系管理员查看服务日志",
            "returncode": -1,
            "timed_out": False,
        }, None, trace)
    except Exception as e:
        # 终审四批（P3）：异常消息（含内部 URL/路径/堆栈详情）仅落日志，学生端
        # 只看到泛化提示——此前 type(e).__name__: e 会把内部网络地址直接展示。
        _sandbox_logger().warning("沙箱服务调用异常：%s", e)
        return _attach_flow_trace({
            "stdout": "",
            "stderr": "沙箱服务不可用，请稍后重试或联系管理员",
            "returncode": -1,
            "timed_out": False,
        }, None, trace)

# ── 单学生沙箱并发占位（V6.3 安全审查）──
# 单学生 20 次/分钟限流只限制频率、不限制同时运行数量；恶意学生可并发
# 启动大量重内存/死循环进程打满全局线程池与内存。这里在路由层配合
# try_enter_sandbox/leave_sandbox 给单个学生设置并发上限（默认 2，
# 可通过 SANDBOX_PER_STUDENT_CONCURRENT 调整，范围 1~16）。
_SANDBOX_ACTIVE: dict = {}
_SANDBOX_ACTIVE_LOCK = threading.Lock()


def _sandbox_per_student_limit() -> int:
    try:
        n = int(os.environ.get("SANDBOX_PER_STUDENT_CONCURRENT", "2") or 2)
    except Exception:
        n = 2
    return max(1, min(n, 16))


def try_enter_sandbox(student_id: str, limit: int | None = None) -> bool:
    """尝试占用该学生的一个沙箱并发名额；超限返回 False。"""
    if not student_id:
        return True
    lim = limit if limit is not None else _sandbox_per_student_limit()
    with _SANDBOX_ACTIVE_LOCK:
        n = _SANDBOX_ACTIVE.get(student_id, 0)
        if n >= lim:
            return False
        _SANDBOX_ACTIVE[student_id] = n + 1
        return True


def leave_sandbox(student_id: str) -> None:
    """释放该学生的沙箱并发名额（幂等，不会出现负数）。"""
    if not student_id:
        return
    with _SANDBOX_ACTIVE_LOCK:
        n = _SANDBOX_ACTIVE.get(student_id, 0) - 1
        if n <= 0:
            _SANDBOX_ACTIVE.pop(student_id, None)
        else:
            _SANDBOX_ACTIVE[student_id] = n

