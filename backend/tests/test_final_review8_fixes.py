"""终审八批（最后一次全面审查）修复项回归测试。

覆盖：
  P2  access 日志脱敏过滤器挂载点统一（main._attach_access_log_sanitizer）：
      此前 _AccessQuerySanitizeFilter 只在 `python main.py`（__main__ 块）与
      gunicorn（logconfig_dict）两条路径挂载——Windows NSSM 生产部署注册的
      启动命令是 `python -m uvicorn main:app --workers N`，main.py 以模块
      身份被导入（__name__ == "main"），__main__ 块不执行：NSSM 落盘的
      stdout.log/stderr.log 明文记录 /ws/collab?token=...（60 秒可重放握手票）
      与 /student/raw?token=...（10 分钟有效网盘签名链接）。
      修复后挂载点移入 lifespan 启动期——任意入口与全部 worker 进程生效。

执行：cd backend && pytest tests/test_final_review8_fixes.py -q
"""
import inspect
import logging
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

PASS = "[PASS]"
FAIL = "[FAIL]"
_failed = 0


def _print(name, ok, detail=""):
    label = PASS if ok else FAIL
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        global _failed
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _fresh_logger():
    """取 uvicorn.access logger 并摘掉既有过滤器，模拟未挂载的全新进程。"""
    lg = logging.getLogger("uvicorn.access")
    lg.filters.clear()
    return lg


# ── P2：脱敏过滤器挂载点（lifespan 路径全覆盖）──────────────────────────

def test_sanitizer_attaches_to_uvicorn_access_logger():
    """_attach_access_log_sanitizer() 后 uvicorn.access 必须带上脱敏过滤器。"""
    import main
    from gunicorn_conf import _AccessQuerySanitizeFilter
    lg = _fresh_logger()
    main._attach_access_log_sanitizer()
    ok = any(isinstance(f, _AccessQuerySanitizeFilter) for f in lg.filters)
    _print("挂载后 uvicorn.access 含 _AccessQuerySanitizeFilter", ok)
    assert ok


def test_sanitizer_filter_strips_query_from_uvicorn_style_record():
    """过滤器按 uvicorn access 日志的真实形态（record.args 元组）剥离 query。"""
    import main
    from gunicorn_conf import _AccessQuerySanitizeFilter
    _fresh_logger()
    main._attach_access_log_sanitizer()
    lg = logging.getLogger("uvicorn.access")

    captured = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record):
            captured.append(self.format(record))

    h = _CaptureHandler()
    lg.addHandler(h)
    lg.propagate = False
    # main.py 的 basicConfig(WARNING) 使 logger 继承级别高于 INFO，
    # 显式降到 INFO 才能捕获 access 日志级别的记录
    lg.setLevel(logging.INFO)
    try:
        # uvicorn AccessFormatter 传给 record 的 args 形态：
        # (client_addr, method, full_path_with_query, http_version, status_code)
        lg.info('%s - "%s %s HTTP/%s" %d',
                "('127.0.0.1', 12096)", "GET",
                "/ws/collab?token=eyJhbGci.tokEn.secRet", "1.1", 200)
        line = captured[0]
        ok = "token=" not in line and "/ws/collab" in line
        _print("uvicorn 风格记录剥离 query（保留 path/状态码）", ok, line.strip())
        assert ok
    finally:
        lg.removeHandler(h)
        lg.propagate = True
        lg.setLevel(logging.NOTSET)


def test_lifespan_calls_sanitizer_during_startup():
    """lifespan 启动序列必须调用 _attach_access_log_sanitizer——保证
    `python -m uvicorn main:app`（NSSM 生产路径）与多 worker 的每个进程
    都完成挂载（__main__ 块不再承担该职责）。"""
    import main
    src = inspect.getsource(main.lifespan)
    ok = "_attach_access_log_sanitizer()" in src
    _print("lifespan 启动期调用 _attach_access_log_sanitizer", ok)
    assert ok, "脱敏挂载必须位于 lifespan（模块导入即随任意入口生效），不能只留在 __main__"


def test_dunder_main_no_longer_owns_sanitizer_attachment():
    """__main__ 块不应再单独挂载（已移至 lifespan）——防止两处并存造成
    语义分叉；source 检查确保删的是 __main__ 内的副本而非 lifespan 的。"""
    import main
    src = inspect.getsource(main)
    main_block = src.split('if __name__ == "__main__":', 1)[1]
    ok = "addFilter" not in main_block
    _print("__main__ 块不再重复挂载（单一挂载点）", ok)
    assert ok


if __name__ == "__main__":
    test_sanitizer_attaches_to_uvicorn_access_logger()
    test_sanitizer_filter_strips_query_from_uvicorn_style_record()
    test_lifespan_calls_sanitizer_during_startup()
    test_dunder_main_no_longer_owns_sanitizer_attachment()
    print("=" * 60)
    print(f"终审八批修复回归：{'全部通过' if _failed == 0 else f'{_failed} 项失败'}")
    sys.exit(1 if _failed else 0)
