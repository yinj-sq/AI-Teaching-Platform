"""安装阶段预置 Windows 沙箱账户和目录权限；不执行学生代码。

窗口实时显示进度，并写入 logs/sandbox-setup.log。实际后端仍需 LocalSystem 身份。
"""
import ctypes
import logging
import os
from pathlib import Path
import sys
import threading
import time


def main():
    if os.name != "nt" or not ctypes.windll.shell32.IsUserAnAdmin():
        print("[ERROR] Sandbox provisioning requires an elevated Windows administrator.")
        return 1
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    log_dir = Path(__file__).resolve().parent.parent / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / "sandbox-setup.log"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(log_file, encoding="utf-8")])
    logger = logging.getLogger("sandbox_setup")
    done = threading.Event()
    started = time.monotonic()

    def report_wait():
        while not done.wait(10):
            logger.info("沙箱初始化仍在处理，已用时 %.0f 秒；详细日志：%s",
                        time.monotonic() - started, log_file)

    reporter = threading.Thread(target=report_wait, daemon=True)
    reporter.start()
    try:
        from utils_sandbox import _win_ensure_sandbox_account, _win_ensure_platform_acls
        logger.info("[1/2] 检查沙箱账户")
        acct = _win_ensure_sandbox_account(provision_only=True)
        if not acct:
            logger.error("沙箱账户不可用，停止服务注册。")
            return 1
        logger.info("[2/2] 设置目录权限；大型 Python 安装目录可能需要数分钟，请勿重复运行。")
        if not _win_ensure_platform_acls(acct[0]):
            logger.error("沙箱权限初始化失败，停止服务注册；见 %s", log_file)
            return 1
        logger.info("[OK] 沙箱账户与权限初始化完成，耗时 %.1f 秒", time.monotonic() - started)
        return 0
    except Exception:
        logger.exception("沙箱初始化异常，停止服务注册")
        return 1
    finally:
        done.set()
        reporter.join(timeout=1)


if __name__ == "__main__":
    sys.exit(main())
