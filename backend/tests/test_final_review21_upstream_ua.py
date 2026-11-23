"""终审二十一批（上游 403 error code 1010 实测事故）回归测试。

事故：C:\\AITP 正式部署下 claude-opus-4-8（TaBiAI 中转站）全部请求返回 403。
排查结论：该中转站由 Cloudflare 托管，按 User-Agent 黑名单拦截库默认标识
（python-httpx/x.x → CF error code 1010），桌面客户端可通而服务端被拦；
生产日志佐证 upstream 403 响应体为 Cloudflare HTML 拦截页。

修复：utils 新增 UPSTREAM_USER_AGENT（主流浏览器 UA）；共享客户端池
（proxy_common._get_shared_client，覆盖 chat/媒体/AI 评分全部转发路径）与
模型同步（services/model_sync）统一携带。

执行：cd backend && pytest tests/test_final_review21_upstream_ua.py -q
"""
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def test_shared_client_carries_browser_ua():
    """共享客户端池必须携带统一浏览器 UA——httpx 默认 'python-httpx/x.x'
    被 Cloudflare 托管的中转站按黑名单拦截（实测 403 error code 1010）。"""
    from routers.proxy_common import _get_shared_client
    from utils import UPSTREAM_USER_AGENT

    _check("UPSTREAM_USER_AGENT 已定义且非库默认",
           bool(UPSTREAM_USER_AGENT)
           and "python" not in UPSTREAM_USER_AGENT.lower()
           and "httpx" not in UPSTREAM_USER_AGENT.lower(),
           UPSTREAM_USER_AGENT[:40])

    client = _get_shared_client(30.0)
    try:
        ua = client.headers.get("user-agent", "")
        _check("共享客户端 UA 为统一值", ua == UPSTREAM_USER_AGENT,
               f"实际: {ua[:40]}")
    finally:
        # V5.3 迭代：关闭本测试创建的真实 AsyncClient（原实现泄漏连接池对象）
        import asyncio as _asyncio
        try:
            _asyncio.run(client.aclose())
        except Exception:
            pass
    assert _failed == 0


def test_model_sync_carries_ua():
    """聚合平台模型同步的独立客户端同样必须携带 UA（否则「从聚合平台同步」
    在同类网关上也会 403）。"""
    src = (PROJECT / "backend/services/model_sync.py").read_text(encoding="utf-8")
    _check("model_sync 导入并使用 UPSTREAM_USER_AGENT",
           "from utils import UPSTREAM_USER_AGENT" in src
           and src.count("UPSTREAM_USER_AGENT") >= 2)
    assert _failed == 0