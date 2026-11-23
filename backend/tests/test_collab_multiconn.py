"""V4.4.4：协作多连接引用计数回归测试（M-1 修复）。

验证：同一学生多条 WebSocket 连接（多标签页/双设备）时——
- 第 2 条连接注册不重复写 online 记录；
- 任一连接断开不清理该生在线状态/房间资格；
- 仅全部连接断开时才下线。
"""
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from collab_hub import CollabHub


class FakeWs:
    def __init__(self, name):
        self.name = name
        self.closed = False

    async def close(self, *a, **k):
        self.closed = True

    async def send_text(self, *a, **k):
        pass


class FakeBackend:
    """记录 online 状态的假后端（替代 LocalStateBackend 验证 hub 层计数）。"""

    def __init__(self):
        self.online = {}
        self.room_participants = {}
        self._calls = []

    def register_online(self, student_id, info):
        self.online[student_id] = info
        self._calls.append(("register", student_id))

    def unregister_online(self, student_id):
        self._calls.append(("unregister", student_id))
        return self.online.pop(student_id, None)

    def get_online(self, student_id):
        return self.online.get(student_id)

    def get_all_online(self):
        return dict(self.online)


@pytest.fixture
def hub(monkeypatch):
    h = CollabHub()
    backend = FakeBackend()
    # backend 是只读 property（缓存于 _backend 字段，惰性重建），直接注入缓存；
    # is_redis_backend 基于 backend 类型自动判定（FakeBackend → False）
    monkeypatch.setattr(h, "_backend", backend)
    return h


def test_second_conn_does_not_re_register(hub):
    """第 2 条连接注册不重复写 online 记录。"""
    ws1, ws2 = FakeWs("w1"), FakeWs("w2")
    hub.register_online("s1", ws1, "张三", "c1")
    hub.register_online("s1", ws2, "张三", "c1")
    regs = [c for c in hub.backend._calls if c[0] == "register"]
    assert len(regs) == 1, "同一学生第 2 条连接不应重复写 online 记录"
    assert hub.backend.get_online("s1") is not None
    assert len(hub._ws_map["s1"]) == 2


def test_one_conn_disconnect_keeps_online(hub):
    """任一连接断开不清该生在线状态。"""
    ws1, ws2 = FakeWs("w1"), FakeWs("w2")
    hub.register_online("s1", ws1, "张三", "c1")
    hub.register_online("s1", ws2, "张三", "c1")
    hub.unregister_online("s1", ws1)
    assert hub.backend.get_online("s1") is not None, "仍有存活连接时不得下线"
    assert hub._ws_map.get("s1") == {ws2}
    assert "s1" in hub._ws_meta


def test_all_conns_disconnect_offline(hub):
    """全部连接断开才下线。"""
    ws1, ws2 = FakeWs("w1"), FakeWs("w2")
    hub.register_online("s1", ws1, "张三", "c1")
    hub.register_online("s1", ws2, "张三", "c1")
    hub.unregister_online("s1", ws1)
    hub.unregister_online("s1", ws2)
    assert hub.backend.get_online("s1") is None
    assert "s1" not in hub._ws_map
    assert "s1" not in hub._ws_meta


def test_legacy_unregister_without_ws_clears(hub):
    """无 ws 参数的调用（遗留路径）仍清除全部连接。"""
    ws1 = FakeWs("w1")
    hub.register_online("s1", ws1, "张三", "c1")
    hub.unregister_online("s1")
    assert hub.backend.get_online("s1") is None


def test_get_local_ws_any_conn(hub):
    """多连接下 _get_local_ws 返回任一存活连接。"""
    ws1, ws2 = FakeWs("w1"), FakeWs("w2")
    hub.register_online("s1", ws1, "张三", "c1")
    hub.register_online("s1", ws2, "张三", "c1")
    got = hub._get_local_ws("s1")
    assert got in (ws1, ws2)
    hub.unregister_online("s1", ws1)
    assert hub._get_local_ws("s1") == ws2
