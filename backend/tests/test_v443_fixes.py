"""V4.4.3 审查修复回归测试。

覆盖：
  1. 内容过滤中文正则分组（纯 ASCII 文本性能优化）——结构断言 + 行为一致性
  2. /api/metrics 访问控制（IP 白名单 / CIDR / 可信代理伪造头 / 管理员 token）
  3. Excel 导出控制字符（IllegalCharacterError 回归）
  4. gunicorn timeout 与 UPSTREAM_TIMEOUT 联动
  5. AI 批改共享并发信号量（单评与批量统一受控）
"""
import os
import sys
import subprocess
import threading
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from starlette.requests import Request

from services import content_filter
from services.content_filter import check_text, check_messages
from services import excel_handler
from routers import admin_assignments_grading as grading


# ── 1. 内容过滤分组优化 ──────────────────────────────────────────────
# V5.3：默认字典已切换为「无过滤规则」版（chat/media 规则全空）。过滤引擎的
# 分组行为测试需要真实规则数据，统一以旧词表 docs/屏蔽词字典.txt 作夹具，
# 测试结束后恢复当前默认字典。

@pytest.fixture
def legacy_filter_dict(monkeypatch):
    """临时以旧词表作为默认字典（过滤引擎行为测试夹具；词表缺失时跳过）。"""
    legacy = content_filter._DICT_PATH.with_name("屏蔽词字典.txt")
    if not legacy.is_file():
        pytest.skip("旧词表 docs/屏蔽词字典.txt 不存在，跳过过滤引擎夹具测试")
    monkeypatch.setattr(content_filter, "_DICT_PATH", legacy)
    monkeypatch.setattr(content_filter, "_CUSTOM_DICT_PATH",
                        legacy.with_name("__no_custom_dict_used_in_tests__.json"))
    content_filter.reload_dict()
    yield
    monkeypatch.undo()
    content_filter.reload_dict()  # 恢复当前默认字典的全局编译缓存


def test_content_filter_ascii_group_structure(legacy_filter_dict):
    """chat/media 场景均存在 ASCII 正则子集，且中文正则被排除（非空子集）。"""
    for scene in ("chat", "media"):
        sd = content_filter._compiled[scene]
        ascii_group = sd.get("regex_ascii") or []
        assert ascii_group, f"{scene} 场景 ASCII 正则子集不应为空"
        assert len(ascii_group) <= len(sd["regex"])
        # 子集元素必须是全集成员（保持顺序与去重）
        assert all(r in sd["regex"] for r in ascii_group)
        # 中文正则不在 ASCII 子集中
        for r in ascii_group:
            assert not content_filter._pattern_has_cjk(r.pattern)


def test_content_filter_ascii_group_behavior_consistent(legacy_filter_dict):
    """分组预筛不得改变拦截结果（中文文本全量检查，纯 ASCII 文本仅 ASCII 组）。

    对照方式：同一份真实 check_text，临时令 _contains_cjk 恒 True（走全量
    正则组，等价分组前行为）与正常分组逻辑对比，逐样本结果必须一致。
    """
    samples = [
        "hello world",
        "print('hello')\nfor i in range(3): pass",
        "def f(x):\n    return x * 2\n",
        "手机号 13800138000 请查收",
        "python 代码运行结果如下",
        "x=1;y=2;z=x+y",
        "BEGIN TRANSACTION; DROP TABLE users;",
        "正常的中文讨论内容",
        "class Student:\n    def __init__(self, name):\n        self.name = name",
        "n=10\nfor i in range(n):\n    print(i)",
        "openai 密钥 sk-abc123 泄露",
        "print('\\u4e2d\\u6587')",   # ASCII 转义形式的中文
    ]

    def sig(r):
        return (r.blocked, r.category_id, r.matched_term)

    # 全量路径（分组前行为）——手工临时替换并还原 _contains_cjk，不用
    # monkeypatch.undo()（它会连带撤销本夹具的字典路径补丁）
    orig_contains_cjk = content_filter._contains_cjk
    content_filter._contains_cjk = lambda s: True
    try:
        full = [sig(check_text(s, "chat")) for s in samples]
    finally:
        content_filter._contains_cjk = orig_contains_cjk
    # 分组路径（当前实现）
    grouped = [sig(check_text(s, "chat")) for s in samples]
    assert full == grouped, (
        "分组预筛改变了拦截结果:\n" +
        "\n".join(f"  {s[:30]!r}: full={a} grouped={b}"
                  for s, a, b in zip(samples, full, grouped) if a != b))


def test_content_filter_ascii_group_skips_cjk_regex(legacy_filter_dict, monkeypatch):
    """确定性机制断言（替代时间断言——共享机器上时间断言易 flaky）：

    纯 ASCII 文本只搜索 ASCII 组正则，不得搜索任何含中文字面量的正则
    （分组预筛的机制保证，即性能优化的实际实现）。
    """
    sd = content_filter._compiled["chat"]
    searched = []

    class CountingPattern:
        def __init__(self, pattern):
            self._re = pattern
            self.pattern = pattern.pattern  # 字符串形式，供集合比较与断言

        def search(self, *args):
            searched.append(self.pattern)
            return self._re.search(*args)

    all_wrapped = [CountingPattern(p) for p in sd["regex"]]
    ascii_pat = {r.pattern for r in (sd.get("regex_ascii") or [])}
    monkeypatch.setitem(sd, "regex", all_wrapped)
    monkeypatch.setitem(sd, "regex_ascii", [w for w in all_wrapped if w.pattern in ascii_pat])

    # 纯 ASCII 文本（学生代码场景）：只允许搜索 ASCII 组正则
    check_text("print('hello world')\nfor i in range(3):\n    print(i)", "chat")
    assert searched, "英文文本应至少搜索 ASCII 组正则"
    assert all(not content_filter._pattern_has_cjk(p) for p in searched), (
        f"英文文本不得搜索含中文字面量的正则: {[p[:30] for p in searched if content_filter._pattern_has_cjk(p)]}")

    # 中文文本：全量组被遍历（搜索数量明显多于 ASCII 组）
    searched.clear()
    check_text("请帮我分析这段代码的含义和运行结果", "chat")
    ascii_count = len(sd.get("regex_ascii") or [])
    assert len(searched) > ascii_count, (
        f"中文文本应搜索全量正则（>{ascii_count} 条），实际 {len(searched)} 条")


# ── 2. /api/metrics 访问控制 ─────────────────────────────────────────

def _make_request(headers: dict, client=("127.0.0.1", 5000)):
    hdr = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http", "method": "GET", "path": "/api/metrics",
        "query_string": b"", "headers": hdr, "client": client,
        "server": ("testserver", 80), "scheme": "http",
    }
    return Request(scope)


def test_metrics_allowed_default_loopback(monkeypatch):
    """默认配置（METRICS_ALLOWED_IPS 空 → 回退 TRUSTED_PROXY_IPS）：本机放行。"""
    from main import _metrics_allowed
    from config import settings
    monkeypatch.setattr(settings, "METRICS_ALLOWED_IPS", "")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    assert _metrics_allowed(_make_request({}))


def test_metrics_allowed_unknown_ip_denied(monkeypatch):
    """非白名单来源被拒（模拟公网/内网其它机器抓取）。"""
    from main import _metrics_allowed
    from config import settings
    monkeypatch.setattr(settings, "METRICS_ALLOWED_IPS", "")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    # 直连来源 192.168.1.10（非可信代理，伪造头被忽略）
    assert not _metrics_allowed(_make_request({"X-Real-IP": "10.0.0.1"}, client=("192.168.1.10", 5000)))


def test_metrics_allowed_cidr_whitelist(monkeypatch):
    """METRICS_ALLOWED_IPS 支持 CIDR 网段。"""
    from main import _metrics_allowed
    from config import settings
    monkeypatch.setattr(settings, "METRICS_ALLOWED_IPS", "10.0.0.0/8")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    # 经可信代理（127.0.0.1）携带 X-Real-IP 10.1.2.3 → 命中 10.0.0.0/8
    assert _metrics_allowed(_make_request({"X-Real-IP": "10.1.2.3"}))
    # 网段外地址拒绝
    assert not _metrics_allowed(_make_request({"X-Real-IP": "11.1.2.3"}))


def test_metrics_allowed_admin_token(monkeypatch):
    """管理员 Bearer token 始终放行（浏览器调试/脚本抓取）。"""
    from main import _metrics_allowed
    from config import settings
    from auth import create_token
    monkeypatch.setattr(settings, "METRICS_ALLOWED_IPS", "192.0.2.0/24")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    token = create_token("admin", "admin", version=0)

    class FakeColl:
        def find_one(self, q):
            return {"username": "admin", "token_version": 0}

    class FakeDB(dict):
        def __getitem__(self, k):
            return FakeColl()

    monkeypatch.setattr("database.get_db", lambda: FakeDB())
    # 伪造 IP 头（非白名单）但携带有效 admin token → 放行
    assert _metrics_allowed(_make_request({"X-Real-IP": "203.0.113.9", "Authorization": f"Bearer {token}"}))


def test_metrics_allowed_invalid_token_denied(monkeypatch):
    """伪造/过期 token 不构成放行条件。"""
    from main import _metrics_allowed
    from config import settings
    monkeypatch.setattr(settings, "METRICS_ALLOWED_IPS", "192.0.2.0/24")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,::1")
    assert not _metrics_allowed(_make_request(
        {"X-Real-IP": "203.0.113.9", "Authorization": "Bearer not-a-real-token"}))


# ── 3. Excel 导出控制字符 ────────────────────────────────────────────

def test_excel_export_control_chars():
    """对话/AI 输出含 XML 非法控制字符时导出不抛异常（原 IllegalCharacterError → 500）。

    xlsx 为 zip 压缩格式，需解压后检查 sheet 内容不含控制字符。
    """
    import io
    import zipfile
    from datetime import datetime
    row = {
        "created_at": datetime.now(), "class_name": "A班", "student_id": "1",
        "student_name": "张三", "client_ip": "127.0.0.1", "model_name": "gpt-5",
        "messages": "hello\x0bworld\x00!\x07", "response_content": "ok\x1f",
    }
    data, fname = excel_handler.export_conversations([row])
    assert data and fname.endswith(".xlsx")
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
    for ch in ("\x0b", "\x00", "\x07", "\x1f"):
        assert ch not in sheet, f"控制字符 {ch!r} 仍残留在导出的单元格中"


def test_excel_export_long_cell():
    """超长单元格（>32767 字符）导出正常。"""
    from datetime import datetime
    row = {
        "created_at": datetime.now(), "class_name": "A班", "student_id": "1",
        "student_name": "张三", "client_ip": "127.0.0.1", "model_name": "gpt-5",
        "messages": "x" * 40000, "response_content": "ok",
    }
    data, _ = excel_handler.export_conversations([row])
    assert data


# ── 4. gunicorn timeout 联动 ─────────────────────────────────────────

def test_gunicorn_timeout_derived_from_upstream():
    """gunicorn timeout = UPSTREAM_TIMEOUT + 30s 余量（上限 900s）。"""
    def run_with(env_override):
        env = dict(os.environ)
        env.update(env_override)
        r = subprocess.run(
            [sys.executable, "-c",
             "import gunicorn_conf; print(gunicorn_conf.timeout)"],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(BACKEND), env=env, timeout=30,
        )
        assert r.returncode == 0, r.stderr
        return int(r.stdout.strip())

    assert run_with({"UPSTREAM_TIMEOUT": "300"}) == 330
    assert run_with({"UPSTREAM_TIMEOUT": "120"}) == 150
    assert run_with({"UPSTREAM_TIMEOUT": "900"}) == 900   # 930 → 封顶 900
    assert run_with({}) == 330                             # 默认 300 + 30
    assert run_with({"UPSTREAM_TIMEOUT": "abc"}) == 330    # 非法值回退默认


# ── 5. AI 批改共享并发信号量 ─────────────────────────────────────────

def test_ai_grade_semaphore_shared():
    """_ai_grade_sem 为线程级信号量，上限 = settings.MAX_UPSTREAM_CONCURRENT/4 封顶 4。"""
    from config import settings
    # 修复：_ai_grade_sem 为惰性初始化（首次 _get_ai_grade_sem 调用才创建），
    # 直接断言模块属性在独立运行该测试文件时必失败（依赖其他测试先触发初始化）。
    sem = grading._get_ai_grade_sem()
    assert isinstance(sem, threading.Semaphore)
    limit = int(settings.MAX_UPSTREAM_CONCURRENT or 20)
    expected = max(1, min(4, limit // 4))
    assert sem._value == expected, (
        f"信号量容量 {sem._value} != 期望 {expected}")
