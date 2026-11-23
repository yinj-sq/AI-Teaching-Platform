"""协作编程核心引擎：房间管理、在线状态、WebSocket 消息路由。

设计要点：
- 双后端架构：LocalStateBackend（单 worker）+ RedisStateBackend（多 worker，Redis Pub/Sub）
- WebSocket 始终在各自 worker 进程内持有，不跨进程传递
- Redis 启用时房间状态跨 worker 共享，消息通过 Pub/Sub 广播
- MongoDB 持久化会话记录和邀请记录

已知权衡（终审评估，接受现状）：
- RedisStateBackend 的同步调用（hgetall/eval/publish 等）在事件循环内执行。
  单次往返通常 <1ms 正常无感；仅 Redis 高延迟/抖动时广播会阻塞事件循环
  （所有学生共享）。已评估改造为 redis.asyncio 全链路：30+ 处调用点 + 与
  Lua 脚本/RMW 原子语义的配合，重构风险大于收益，教学场景（单机 Redis、
  低并发）收益有限。若未来 Redis 与后端分离部署且延迟升高，再行改造。
"""
import asyncio
import json
import threading
import time
import logging
from utils import utcnow
from datetime import datetime, timedelta
from fastapi import WebSocketDisconnect
from typing import Any, Callable, Dict, Optional, Set
from bson import ObjectId
from database import get_db

logger = logging.getLogger(__name__)

_INVITATION_TTL = 300  # 邀请有效期 5 分钟
# 单条 WS 消息上限：1MB（协作 cell 内容通常 <100KB，1MB 已足够教学场景；
# 原 2MB 偏大，恶意客户端可发巨型 cell 消耗内存）
_MAX_WS_MESSAGE_BYTES = 1 * 1024 * 1024
# WS 心跳超时：客户端 15s 发一次心跳，3 个周期内无任何消息即视为失联断开
# （修复：原 receive 无超时，客户端异常断连且不发 close 帧时，
# 连接会挂到 nginx proxy_read_timeout=3600s 才被清理）
_WS_RECEIVE_TIMEOUT = 90
_MAX_ROOM_STATE_BYTES = 5 * 1024 * 1024
_MAX_ROOM_CELLS = 500
_MAX_CELL_SOURCE_CHARS = 500_000
_MAX_CELL_ID_CHARS = 128
# ── 广播发送侧防护（终审修复 P2）：接收侧有 _MAX_WS_MESSAGE_BYTES 上限，
# 发送侧（_broadcast_room）无任何大小/速率限制——恶意发起方可广播超大 payload
# 或脚本化高频广播，各 worker 全量序列化+发送。上限与接收侧对齐；限速独立于
# 接收侧令牌桶（接收侧限制"进"，此处限制"出"，各自独立防滥用）。
_BROADCAST_MAX_BYTES = _MAX_WS_MESSAGE_BYTES
_BROADCAST_RATE_PER_SEC = 30.0   # 每房间每秒广播令牌数
_BROADCAST_BURST = 60            # 突发容量（与接收侧 _WS_MSG_BURST 对齐）
_BROADCAST_BUCKET_MAX = 200      # 桶表最大条目数，超出触发惰性清退
_BROADCAST_BUCKET_IDLE = 300     # 桶空闲 5 分钟后回收

# ── 协作滥用防护（修复：原实现无速率/连接数限制，脚本可轰炸消息、反复建房间）──
# 每连接消息速率限制：令牌桶 30 条/秒、突发上限 60 条（心跳 15s 一条远低于上限，
# 不影响正常教学协作；脚本化轰炸会被快速断开）
_WS_MSG_RATE_PER_SEC = 30.0
_WS_MSG_BURST = 60
# 每学生同时连接数上限（超出拒绝新连接，防止单学生耗尽 worker 连接资源）
_MAX_WS_PER_STUDENT = 3
# 房间键 TTL（秒）：V4.4.4（M-2）Redis 房间键无过期时间——所有 worker 重启后
# 幽灵房间永久残留，学生重连被"已在协作中"卡死且无法退出。TTL 24h 与活跃会话
# 无关（活跃房间的 cell 原子更新会续期，见 _CELL_RMW_LUA 的 EXPIRE）。
_ROOM_KEY_TTL = 24 * 3600
# collab-start 频率限制：每学生每分钟最多 3 次（防止脚本反复建房间）
_COLLAB_START_MAX_PER_MINUTE = 3
# 邀请 MongoDB 落库过期时间（分钟）：pending 邀请永不过期修复（内存 TTL 仍为 5 分钟）
_INVITATION_DB_TTL_MINUTES = 30
# 协作开关缓存惰性清理阈值：超过 _COLLAB_ENABLED_CACHE_MAX 项时清除
# _COLLAB_ENABLED_CACHE_STALE 秒未使用的旧项（防止学生基数增长时无限膨胀）
_COLLAB_ENABLED_CACHE_MAX = 1000
_COLLAB_ENABLED_CACHE_STALE = 600


# ── 监控：当前协作 WS 连接数（gauge，跨 worker 各自计数）──
_ws_active_lock = threading.Lock()
_ws_active = 0


def _ws_gauge_delta(delta: int) -> None:
    """维护本进程内 WS 连接数并写入 metrics gauge（异常不影响业务）。"""
    global _ws_active
    try:
        from metrics import gauge as _metrics_gauge
        with _ws_active_lock:
            _ws_active = max(0, _ws_active + delta)
            _metrics_gauge("ws_connections_current", None, _ws_active)
    except Exception:
        pass


class _TokenBucket:
    """进程内令牌桶：每连接消息速率限制（固定速率 + 突发容量）。"""

    __slots__ = ("_rate", "_capacity", "_tokens", "_ts")

    def __init__(self, rate: float, capacity: float):
        self._rate = rate
        self._capacity = capacity
        self._tokens = float(capacity)
        self._ts = time.monotonic()

    def consume(self) -> bool:
        """消耗一个令牌；令牌不足返回 False（连接应被断开）。"""
        now = time.monotonic()
        self._tokens = min(self._capacity, self._tokens + (now - self._ts) * self._rate)
        self._ts = now
        if self._tokens < 1.0:
            return False
        self._tokens -= 1.0
        return True

# 协作设置缓存（避免每次 get_online_peers 都查 DB）
_settings_cache: dict = {"data": None, "ts": 0}
_SETTINGS_CACHE_TTL = 10  # 秒


def _validate_cells(cells: Any) -> list[dict]:
    """校验客户端提交的协作 Cell，防止畸形数据和内存放大。"""
    if not isinstance(cells, list):
        raise ValueError("cells 必须为数组")
    if len(cells) > _MAX_ROOM_CELLS:
        raise ValueError(f"协作 Cell 数量不能超过 {_MAX_ROOM_CELLS}")
    out: list[dict] = []
    for raw in cells:
        if not isinstance(raw, dict):
            raise ValueError("Cell 格式错误")
        cell = dict(raw)
        cell_id = str(cell.get("id", ""))
        source = cell.get("source", "")
        if len(cell_id) > _MAX_CELL_ID_CHARS:
            raise ValueError("Cell ID 过长")
        if not isinstance(source, str):
            raise ValueError("Cell source 必须为字符串")
        if len(source) > _MAX_CELL_SOURCE_CHARS:
            raise ValueError("单个 Cell 内容过长")
        if cell_id:
            cell["id"] = cell_id
        cell["source"] = source
        out.append(cell)
    if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > _MAX_ROOM_STATE_BYTES:
        raise ValueError("协作内容总大小超限")
    return out


def _get_collab_settings():
    """读取协作设置（带缓存）。"""
    now = time.time()
    if _settings_cache["data"] is not None and (now - _settings_cache["ts"]) < _SETTINGS_CACHE_TTL:
        return _settings_cache["data"]
    try:
        db = get_db()
        _settings_cache["data"] = db["system_config"].find_one({"_id": "collab_settings"}) or {}
        _settings_cache["ts"] = now
    except Exception:
        _settings_cache["data"] = {}
    return _settings_cache["data"]


# _is_redis_available 结果缓存：该函数每次都会新建+关闭 Redis client
# （无谓的 TCP 握手开销），且在启动期与 hub.backend 首次初始化时都会被调用；
# 结果缓存 60s，后端类型一经选定不受影响（RedisStateBackend.client 自带懒连接单例）
_redis_avail_cache: dict = {"ts": 0.0, "ok": False}
_REDIS_AVAIL_TTL = 60


def _is_redis_available() -> bool:
    """检测 Redis 是否可用（延迟导入避免循环依赖；60s 结果缓存）。"""
    now = time.time()
    if now - _redis_avail_cache["ts"] < _REDIS_AVAIL_TTL:
        return _redis_avail_cache["ok"]
    ok = False
    try:
        from config import settings
        if settings.REDIS_ENABLED:
            import redis as _redis
            r = _redis.Redis(
                host=settings.REDIS_HOST or "127.0.0.1",
                port=settings.REDIS_PORT or 6379,
                password=settings.REDIS_PASSWORD or None,
                db=settings.REDIS_DB or 0,
                socket_connect_timeout=2,
                decode_responses=True,
            )
            try:
                r.ping()
                ok = True
            finally:
                r.close()
    except Exception:
        ok = False
    _redis_avail_cache["ts"] = now
    _redis_avail_cache["ok"] = ok
    return ok


# ═══════════════════════════════════════════════════════════
# 状态后端抽象
# ═══════════════════════════════════════════════════════════

class CollabStateBackend:
    """协作状态存储后端接口。"""

    # ── 房间 ──
    def create_room(self, room_id: str, initiator_id: str, initiator_name: str, cells_data: list) -> dict:
        raise NotImplementedError
    def get_room(self, room_id: str) -> Optional[dict]:
        raise NotImplementedError
    def delete_room(self, room_id: str) -> None:
        raise NotImplementedError
    def update_room_cells(self, room_id: str, cells_data: list) -> None:
        raise NotImplementedError
    def add_room_participant(self, room_id: str, student_id: str, name: str) -> None:
        raise NotImplementedError
    def remove_room_participant(self, room_id: str, student_id: str) -> bool:  # returns is_empty
        raise NotImplementedError
    def get_participant_names(self, room_id: str) -> Dict[str, str]:
        raise NotImplementedError
    def get_all_active_rooms(self) -> list:
        raise NotImplementedError
    def apply_cell_op(self, room_id: str, op: str, **kwargs) -> Optional[list]:
        """原子执行 cell 读-改-写，返回合并后的 cells_data（房间不存在返回 None）。

        op: "update"（cell_id, source）/ "add"（cell, after_id）/ "delete"（cell_id）
        本地后端单 worker 下直接 RMW（无协程切换点，天然原子）；
        Redis 后端必须用 Lua 脚本原子执行（否则跨 worker 并发编辑会互相覆盖）。
        """
        raise NotImplementedError

    # ── 在线状态 ──
    def register_online(self, student_id: str, info: dict) -> None:
        raise NotImplementedError
    def unregister_online(self, student_id: str) -> Optional[dict]:
        raise NotImplementedError
    def get_online(self, student_id: str) -> Optional[dict]:
        raise NotImplementedError
    def get_all_online(self) -> Dict[str, dict]:
        raise NotImplementedError
    def update_online_room(self, student_id: str, room_id: Optional[str]) -> None:
        raise NotImplementedError

    # ── 邀请 ──
    def add_invitation(self, to_id: str, inv: dict) -> None:
        raise NotImplementedError
    def get_pending_invitations(self, student_id: str) -> list:
        raise NotImplementedError
    def remove_invitation(self, student_id: str, room_id: str) -> None:
        raise NotImplementedError
    def cleanup_expired_invitations(self, student_id: str) -> None:
        raise NotImplementedError

    # ── Pub/Sub（仅 Redis 后端有效，本地后端为空操作）──
    async def subscribe_room(self, room_id: str, handler: Callable) -> None:
        raise NotImplementedError
    async def unsubscribe_room(self, room_id: str) -> None:
        raise NotImplementedError
    async def publish_room(self, room_id: str, message: dict) -> None:
        raise NotImplementedError
    async def publish_global(self, message: dict) -> None:
        """向所有 worker 广播全局消息（如 collab-disabled）。本地后端为空操作。"""
        raise NotImplementedError
    def set_global_handler(self, handler: Callable) -> None:
        """设置全局频道消息处理器（Redis 后端监听线程分发时调用）。"""
        raise NotImplementedError
    async def start_pubsub_listener(self) -> None:
        raise NotImplementedError
    async def stop_pubsub_listener(self) -> None:
        raise NotImplementedError


# ═══════════════════════════════════════════════════════════
# 本地内存后端（单 worker，无 Redis）
# ═══════════════════════════════════════════════════════════

class LocalStateBackend(CollabStateBackend):
    """进程内内存状态存储（单 worker 场景）。"""

    def __init__(self):
        self._rooms: Dict[str, dict] = {}
        self._online: Dict[str, dict] = {}
        self._invitations: Dict[str, list] = {}
        self._lock = threading.RLock()

    # ── 房间 ──
    def create_room(self, room_id, initiator_id, initiator_name, cells_data):
        room = {
            "room_id": room_id,
            "initiator_id": initiator_id,
            "initiator_name": initiator_name,
            "cells_data": cells_data,
            "participant_names": {initiator_id: initiator_name},
            "created_at": datetime.now(),
        }
        with self._lock:
            self._rooms[room_id] = room
        return room

    def get_room(self, room_id):
        return self._rooms.get(room_id)

    def delete_room(self, room_id):
        with self._lock:
            self._rooms.pop(room_id, None)

    def update_room_cells(self, room_id, cells_data):
        room = self._rooms.get(room_id)
        if room:
            room["cells_data"] = cells_data

    def add_room_participant(self, room_id, student_id, name):
        room = self._rooms.get(room_id)
        if room:
            room["participant_names"][student_id] = name

    def remove_room_participant(self, room_id, student_id):
        room = self._rooms.get(room_id)
        if room:
            room["participant_names"].pop(student_id, None)
            return len(room["participant_names"]) == 0
        return True

    def get_participant_names(self, room_id):
        room = self._rooms.get(room_id)
        return dict(room["participant_names"]) if room else {}

    def get_all_active_rooms(self):
        return list(self._rooms.values())

    def apply_cell_op(self, room_id, op, **kwargs):
        """本地后端：直接读-改-写。单 worker 下 cell 处理路径中无 await 切换点，
        由 GIL + 无切换保证原子性（与 Redis 后端 Lua 行为等价）。"""
        room = self.get_room(room_id)
        if not room:
            return None
        cells_data = list(room.get("cells_data", []))
        if op == "update":
            for c in cells_data:
                if c.get("id") == kwargs["cell_id"]:
                    c["source"] = kwargs["source"]
                    break
        elif op == "add":
            cell = kwargs["cell"]
            after_id = kwargs.get("after_id")
            idx = -1
            if after_id:
                idx = next((i for i, c in enumerate(cells_data)
                            if c.get("id") == after_id), -1)
            if idx >= 0:
                cells_data.insert(idx + 1, cell)
            else:
                # 终审修复（P2-08）：after_id 不存在（如并发删除）时追加到末尾，
                # 与 Redis Lua 路径行为一致——原实现 insert(0) 会把新 cell 插到最前
                cells_data.append(cell)
        elif op == "delete":
            cells_data = [c for c in cells_data if c.get("id") != kwargs["cell_id"]]
        else:
            raise ValueError(f"unknown cell op: {op}")
        self.update_room_cells(room_id, cells_data)
        return cells_data

    # ── 在线 ──
    def register_online(self, student_id, info):
        with self._lock:
            self._online[student_id] = info

    def unregister_online(self, student_id):
        with self._lock:
            return self._online.pop(student_id, None)

    def get_online(self, student_id):
        return self._online.get(student_id)

    def get_all_online(self):
        return dict(self._online)

    def update_online_room(self, student_id, room_id):
        info = self._online.get(student_id)
        if info:
            info["room_id"] = room_id

    # ── 全局广播（本地后端：由 hub 层直接遍历本地 WS，此处为空操作）──
    async def publish_global(self, message):
        return None

    def set_global_handler(self, handler):
        return None

    # ── 邀请 ──
    def add_invitation(self, to_id, inv):
        with self._lock:
            self._invitations.setdefault(to_id, []).append(inv)

    def get_pending_invitations(self, student_id):
        return list(self._invitations.get(student_id, []))

    def remove_invitation(self, student_id, room_id):
        with self._lock:
            if student_id in self._invitations:
                self._invitations[student_id] = [
                    i for i in self._invitations[student_id] if i.get("room_id") != room_id
                ]
                if not self._invitations[student_id]:
                    del self._invitations[student_id]

    def cleanup_expired_invitations(self, student_id):
        with self._lock:
            if student_id not in self._invitations:
                return
            now = time.time()
            self._invitations[student_id] = [
                i for i in self._invitations[student_id]
                if now - i.get("timestamp", 0) < _INVITATION_TTL
            ]
            if not self._invitations[student_id]:
                del self._invitations[student_id]

    # ── Pub/Sub（本地无操作）──
    async def subscribe_room(self, room_id, handler): pass
    async def unsubscribe_room(self, room_id): pass
    async def publish_room(self, room_id, message): pass
    async def start_pubsub_listener(self): pass
    async def stop_pubsub_listener(self): pass


# ═══════════════════════════════════════════════════════════
# Redis 后端（多 worker，Pub/Sub 跨进程广播）
# ═══════════════════════════════════════════════════════════

_REDIS_KEY_PREFIX = "collab"

class RedisStateBackend(CollabStateBackend):
    """Redis 状态存储 + Pub/Sub 跨 worker 消息广播。"""

    def __init__(self):
        self._redis = None
        self._pubsub = None
        self._listener_task: Optional[asyncio.Task] = None
        self._handlers: Dict[str, Callable] = {}  # room_id → handler
        self._global_handler: Optional[Callable] = None  # 全局频道消息处理器
        self._lock = threading.Lock()

    @property
    def client(self):
        if self._redis is not None:
            return self._redis
        with self._lock:
            if self._redis is not None:
                return self._redis
            from config import settings
            import redis as _redis
            kwargs = dict(
                host=settings.REDIS_HOST or "127.0.0.1",
                port=settings.REDIS_PORT or 6379,
                db=settings.REDIS_DB or 0,
                socket_connect_timeout=3,
                socket_keepalive=True,
                health_check_interval=30,
                decode_responses=True,
            )
            if settings.REDIS_PASSWORD:
                kwargs["password"] = settings.REDIS_PASSWORD
            r = _redis.Redis(**kwargs)
            r.ping()  # 先验证后赋值，连接失败不污染 self._redis
            self._redis = r
            logger.info("协作状态 Redis 已连接: %s:%d", settings.REDIS_HOST, settings.REDIS_PORT)
            return self._redis

    def _rk(self, *parts) -> str:
        return ":".join((_REDIS_KEY_PREFIX,) + parts)

    # ── 房间 ──
    def create_room(self, room_id, initiator_id, initiator_name, cells_data):
        key = self._rk("room", room_id)
        room = {
            "room_id": room_id,
            "initiator_id": initiator_id,
            "initiator_name": initiator_name,
            "cells_data": json.dumps(cells_data, ensure_ascii=False),
            "participant_names": json.dumps({initiator_id: initiator_name}, ensure_ascii=False),
            "created_at": datetime.now().isoformat(),
        }
        self.client.hset(key, mapping=room)
        # V4.4.4（M-2）：房间键带 TTL，防止 worker 全量重启后幽灵房间永久残留
        self.client.expire(key, _ROOM_KEY_TTL)
        return room

    def get_room(self, room_id):
        # 注意（审查 P2 记录）：返回的是共享后端的原始 JSON 快照 dict——
        # 多 worker 下各进程持有独立副本，修改不互通；编辑写入已走
        # apply_cell_op 原子操作不受影响，纯状态展示可能短暂不一致。
        key = self._rk("room", room_id)
        raw = self.client.hgetall(key)
        if not raw:
            return None
        # V4.4.4（L-1）：裸 hash 校验——房间删除后的在途 cell 原子更新（Lua）
        # 曾重建出仅含 cells_data 的残缺键；缺关键字段视为无效并清除，
        # 防止 get_student_room 把学生"卡"在幽灵房间里
        if "initiator_id" not in raw or "participant_names" not in raw:
            try:
                self.client.delete(key)
            except Exception:
                pass
            return None
        raw["cells_data"] = json.loads(raw.get("cells_data", "[]"))
        raw["participant_names"] = json.loads(raw.get("participant_names", "{}"))
        return raw

    def delete_room(self, room_id):
        self.client.delete(self._rk("room", room_id))

    def update_room_cells(self, room_id, cells_data):
        key = self._rk("room", room_id)
        self.client.hset(key, "cells_data",
                         json.dumps(cells_data, ensure_ascii=False))
        # V4.4.4（M-2）：非原子回退路径同样续期 TTL（与 Lua 路径一致）
        try:
            self.client.expire(key, _ROOM_KEY_TTL)
        except Exception:
            pass

    # Lua 原子 cell 读-改-写（修复：原 get_room→修改→update_room_cells 为
    # fetch-modify-write，两个 worker 同时编辑时后写覆盖先写，跨 worker 丢更新）
    # V4.4.4（L-1）：开头 EXISTS 校验——房间已删除（end_room 广播与删除之间
    # 的飞行更新）时不再重建残缺键；HSET 后 EXPIRE 续期 TTL（与 _ROOM_KEY_TTL
    # 一致，活跃房间不会因 TTL 过期丢失）
    _CELL_RMW_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return nil
end
local raw = redis.call('HGET', KEYS[1], 'cells_data')
local cells = cjson.decode(raw or '[]')
local op = ARGV[1]
if op == 'update' then
  local cell_id = ARGV[2]
  local source = ARGV[3]
  for i, c in ipairs(cells) do
    if c.id == cell_id then c.source = source end
  end
elseif op == 'add' then
  local cell = cjson.decode(ARGV[2])
  local after_id = ARGV[3]
  local pos = #cells + 1
  if after_id ~= '' then
    for i, c in ipairs(cells) do
      if c.id == after_id then pos = i + 1 break end
    end
  end
  table.insert(cells, pos, cell)
elseif op == 'delete' then
  local cell_id = ARGV[2]
  local out = {}
  for i, c in ipairs(cells) do
    if c.id ~= cell_id then out[#out + 1] = c end
  end
  cells = out
end
redis.call('HSET', KEYS[1], 'cells_data', cjson.encode(cells))
redis.call('EXPIRE', KEYS[1], 86400)
return cjson.encode(cells)
"""

    def apply_cell_op(self, room_id, op, **kwargs):
        """Redis 后端：Lua 脚本原子执行 cell 读-改-写，返回合并后的 cells_data。"""
        key = self._rk("room", room_id)
        if op == "update":
            args = ("update", kwargs["cell_id"], kwargs["source"])
        elif op == "add":
            args = ("add", json.dumps(kwargs["cell"], ensure_ascii=False), kwargs.get("after_id") or "")
        elif op == "delete":
            args = ("delete", kwargs["cell_id"])
        else:
            raise ValueError(f"unknown cell op: {op}")
        try:
            raw = self.client.eval(self._CELL_RMW_LUA, 1, key, *args)
        except Exception as e:
            logger.warning("cell 原子更新失败（%s），回退非原子路径", e)
            # 回退：非原子读-改-写（保功能，丢并发一致性）
            return self._apply_cell_op_fallback(room_id, op, **kwargs)
        if not raw:
            return None
        try:
            merged = json.loads(raw)
            return merged if isinstance(merged, list) else None
        except (json.JSONDecodeError, TypeError):
            return None

    def _apply_cell_op_fallback(self, room_id, op, **kwargs):
        """Lua 不可用时的非原子回退（与 LocalStateBackend 逻辑一致）。"""
        room = self.get_room(room_id)
        if not room:
            return None
        cells_data = list(room.get("cells_data", []))
        if op == "update":
            for c in cells_data:
                if c.get("id") == kwargs["cell_id"]:
                    c["source"] = kwargs["source"]
                    break
        elif op == "add":
            cell = kwargs["cell"]
            after_id = kwargs.get("after_id")
            idx = -1
            if after_id:
                idx = next((i for i, c in enumerate(cells_data)
                            if c.get("id") == after_id), -1)
            if idx >= 0:
                cells_data.insert(idx + 1, cell)
            else:
                # 终审修复（P2-08）：after_id 不存在时追加到末尾，与 Lua 路径一致
                cells_data.append(cell)
        elif op == "delete":
            cells_data = [c for c in cells_data if c.get("id") != kwargs["cell_id"]]
        else:
            raise ValueError(f"unknown cell op: {op}")
        self.update_room_cells(room_id, cells_data)
        return cells_data

    # V4.4.4（L-2）：参与者增删原子化——原 hget→修改→hset 读-改-写并发
    # 下丢失参与者（同一学生从两条连接同时进入房间/断开时）。改用 Lua
    # 原子执行，并顺带续期房间键 TTL；remove 清空参与者时返回 'EMPTY'。
    _PARTICIPANT_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return 'EMPTY'
end
local raw = redis.call('HGET', KEYS[1], 'participant_names') or '{}'
local names = cjson.decode(raw)
local sid = ARGV[1]
local op = ARGV[2]
if op == 'add' then
  names[sid] = ARGV[3]
else
  names[sid] = nil
end
redis.call('HSET', KEYS[1], 'participant_names', cjson.encode(names))
redis.call('EXPIRE', KEYS[1], 86400)
if op == 'remove' and next(names) == nil then
  return 'EMPTY'
end
return 'OK'
"""

    # V4.4.8（终审修复 P2）：邀请删除/过期清理原子化——原 lrange→delete→rpush
    # 读-改-写非原子：同一学生两条连接并发操作邀请（或删除与心跳清理并发）时，
    # 先 delete 后按旧快照重建的一方会丢失另一方刚写入的邀请。改为 Lua 原子
    # 过滤重写：按模式过滤后整表重建，并重新续期 TTL（旧实现重建后不设 TTL，
    # 残留邀请恒久有效）。eval 失败回退旧的非原子路径（与 _PARTICIPANT_LUA 同款）。
    _INVITATION_FILTER_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return 'EMPTY'
end
local raw_list = redis.call('LRANGE', KEYS[1], 0, -1)
local mode = ARGV[1]
local arg1 = ARGV[2]
local arg2 = ARGV[3]
local ttl = tonumber(ARGV[4])
local keep = {}
for _, raw in ipairs(raw_list) do
  local ok, inv = pcall(cjson.decode, raw)
  if ok and type(inv) == 'table' then
    local keep_it = false
    if mode == 'remove' then
      keep_it = (inv['room_id'] ~= arg1)
    else
      local ts = tonumber(inv['timestamp'] or 0)
      keep_it = ((tonumber(arg1) - ts) < tonumber(arg2))
    end
    if keep_it then
      keep[#keep + 1] = raw
    end
  end
end
redis.call('DEL', KEYS[1])
if #keep > 0 then
  for _, raw in ipairs(keep) do
    redis.call('RPUSH', KEYS[1], raw)
  end
  redis.call('EXPIRE', KEYS[1], ttl)
end
return 'OK'
"""

    def add_room_participant(self, room_id, student_id, name):
        key = self._rk("room", room_id)
        try:
            self.client.eval(self._PARTICIPANT_LUA, 1, key, student_id, "add", name)
            return
        except Exception as e:
            logger.warning("参与者原子添加失败（%s），回退非原子路径", e)
        raw = self.client.hget(key, "participant_names") or "{}"
        names = json.loads(raw)
        names[student_id] = name
        self.client.hset(key, "participant_names", json.dumps(names, ensure_ascii=False))

    def remove_room_participant(self, room_id, student_id):
        key = self._rk("room", room_id)
        try:
            r = self.client.eval(self._PARTICIPANT_LUA, 1, key, student_id, "remove")
            return (r or "") == "EMPTY"
        except Exception as e:
            logger.warning("参与者原子移除失败（%s），回退非原子路径", e)
        raw = self.client.hget(key, "participant_names") or "{}"
        names = json.loads(raw)
        names.pop(student_id, None)
        if not names:
            return True  # 房间为空
        self.client.hset(key, "participant_names", json.dumps(names, ensure_ascii=False))
        return False

    def get_participant_names(self, room_id):
        raw = self.client.hget(self._rk("room", room_id), "participant_names") or "{}"
        return json.loads(raw)

    def get_all_active_rooms(self):
        rooms = []
        for key in self.client.scan_iter(self._rk("room", "*")):
            raw = self.client.hgetall(key)
            if raw:
                raw["cells_data"] = json.loads(raw.get("cells_data", "[]"))
                raw["participant_names"] = json.loads(raw.get("participant_names", "{}"))
                rooms.append(raw)
        return rooms

    # ── 在线 ──
    def _online_key(self, student_id: str) -> str:
        return self._rk("online", student_id)

    def register_online(self, student_id, info):
        # 存储可序列化的字段（ws 对象除外，各 worker 本地持有）
        # P1 终审修复：redis-py 对 None 值抛 DataError（hset 不接受 NoneType）。
        # 首次注册/心跳重建时 room_id 均为 None（见 update_online_room 的 `or ""`
        # 同型规避）——统一转为空串，否则 Redis 模式下所有 WS 连接注册即断。
        data = {k: (v or "" if k in ("room_id", "class_id", "name") else v)
                for k, v in info.items() if k != "ws"}
        data["_updated"] = str(time.time())
        self.client.hset(self._online_key(student_id), mapping=data)
        self.client.expire(self._online_key(student_id), 120)  # 2 分钟无心跳过期

    def unregister_online(self, student_id):
        key = self._online_key(student_id)
        info = self.client.hgetall(key)
        self.client.delete(key)
        return info if info else None

    def get_online(self, student_id):
        info = self.client.hgetall(self._online_key(student_id))
        return info if info else None

    def get_all_online(self):
        result = {}
        for key in self.client.scan_iter(self._rk("online", "*")):
            sid = key.rsplit(":", 1)[-1]
            info = self.client.hgetall(key)
            if info:
                result[sid] = info
        return result

    def update_online_room(self, student_id, room_id):
        key = self._online_key(student_id)
        if self.client.exists(key):
            self.client.hset(key, "room_id", room_id or "")

    # ── 邀请 ──
    def add_invitation(self, to_id, inv):
        key = self._rk("inv", to_id)
        self.client.lpush(key, json.dumps(inv, ensure_ascii=False))
        self.client.expire(key, _INVITATION_TTL + 60)

    def get_pending_invitations(self, student_id):
        key = self._rk("inv", student_id)
        raw_list = self.client.lrange(key, 0, -1)
        result = []
        for raw in raw_list:
            try:
                result.append(json.loads(raw))
            except json.JSONDecodeError:
                pass
        return result

    def remove_invitation(self, student_id, room_id):
        key = self._rk("inv", student_id)
        try:
            # Lua 原子过滤重写：并发下不会丢失其他操作刚写入的邀请
            self.client.eval(self._INVITATION_FILTER_LUA, 1, key,
                             "remove", room_id, "0", str(_INVITATION_TTL + 60))
            return
        except Exception as e:
            logger.warning("邀请原子删除失败（%s），回退非原子路径", e)
        raw_list = self.client.lrange(key, 0, -1)
        self.client.delete(key)
        for raw in raw_list:
            try:
                inv = json.loads(raw)
                if inv.get("room_id") != room_id:
                    self.client.rpush(key, raw)
            except json.JSONDecodeError:
                pass

    def cleanup_expired_invitations(self, student_id):
        key = self._rk("inv", student_id)
        try:
            # Lua 原子过滤重写（expiry 模式：保留未过期邀请并续期 TTL）
            self.client.eval(self._INVITATION_FILTER_LUA, 1, key,
                             "expiry", repr(time.time()), str(_INVITATION_TTL),
                             str(_INVITATION_TTL + 60))
            return
        except Exception as e:
            logger.warning("邀请过期清理原子化失败（%s），回退非原子路径", e)
        raw_list = self.client.lrange(key, 0, -1)
        now = time.time()
        self.client.delete(key)
        for raw in raw_list:
            try:
                inv = json.loads(raw)
                if now - inv.get("timestamp", 0) < _INVITATION_TTL:
                    self.client.rpush(key, raw)
            except json.JSONDecodeError:
                pass

    # ── Pub/Sub 跨 worker 消息广播 ──
    def _channel(self, room_id: str) -> str:
        return self._rk("chan", room_id)

    _GLOBAL_CHANNEL = "collab:chan:__global__"  # 全局广播频道（跨 worker 管理消息）

    async def publish_global(self, message):
        """向所有 worker 广播全局消息（如 collab-disabled 关闭协作）。"""
        try:
            self.client.publish(self._GLOBAL_CHANNEL,
                                json.dumps(message, ensure_ascii=False))
        except Exception as e:
            logger.debug("Redis 全局广播失败: %s", e)

    def set_global_handler(self, handler):
        self._global_handler = handler

    async def subscribe_room(self, room_id, handler):
        self._handlers[room_id] = handler
        if self._pubsub:
            self._pubsub.subscribe(self._channel(room_id))

    async def unsubscribe_room(self, room_id):
        self._handlers.pop(room_id, None)
        if self._pubsub:
            self._pubsub.unsubscribe(self._channel(room_id))

    async def publish_room(self, room_id, message):
        try:
            self.client.publish(self._channel(room_id),
                                json.dumps(message, ensure_ascii=False))
        except Exception as e:
            logger.debug("Redis Pub/Sub 发布失败: %s", e)

    async def start_pubsub_listener(self):
        """启动 Pub/Sub 监听器（每个 worker 一个后台任务）。"""
        if self._listener_task is not None:
            return
        loop = asyncio.get_running_loop()
        self._listener_task = loop.create_task(self._pubsub_loop())
        logger.info("Redis Pub/Sub 监听器已启动")

    async def stop_pubsub_listener(self):
        if self._listener_task:
            self._listener_task.cancel()
            self._listener_task = None
        if self._pubsub:
            self._pubsub.close()
            self._pubsub = None

    async def _pubsub_loop(self):
        """Pub/Sub 消息循环：在独立线程中阻塞 listen，通过队列回传主事件循环。
        避免同步 redis-py 的 listen() 阻塞 asyncio 事件循环。
        """
        import redis as _redis
        from config import settings
        kwargs = dict(
            host=settings.REDIS_HOST or "127.0.0.1",
            port=settings.REDIS_PORT or 6379,
            db=settings.REDIS_DB or 0,
            socket_connect_timeout=3,
            socket_keepalive=True,
            decode_responses=True,
        )
        if settings.REDIS_PASSWORD:
            kwargs["password"] = settings.REDIS_PASSWORD
        self._pubsub = _redis.Redis(**kwargs).pubsub()

        for room_id in list(self._handlers.keys()):
            self._pubsub.subscribe(self._channel(room_id))
        # 订阅全局频道（跨 worker 管理消息，如关闭协作广播）
        self._pubsub.subscribe(self._GLOBAL_CHANNEL)

        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _listen_thread():
            """在独立线程中阻塞 listen，消息放入 asyncio 队列。"""
            try:
                for msg in self._pubsub.listen():
                    if msg["type"] == "message":
                        loop.call_soon_threadsafe(queue.put_nowait, msg)
            except Exception as e:
                loop.call_soon_threadsafe(queue.put_nowait, {"__error__": str(e)})

        import threading
        t = threading.Thread(target=_listen_thread, daemon=True)
        t.start()

        try:
            while True:
                msg = await queue.get()
                if "__error__" in msg:
                    raise Exception(msg["__error__"])
                channel = msg.get("channel", "")
                if channel == self._GLOBAL_CHANNEL:
                    # 全局频道：交给全局处理器（如跨 worker 关闭协作）
                    handler = self._global_handler
                    if handler:
                        try:
                            data = json.loads(msg["data"])
                            await handler(data)
                        except Exception as e:
                            logger.debug("全局 PubSub handler 异常: %s", e)
                    continue
                room_id = channel.rsplit(":", 1)[-1] if ":" in channel else channel
                handler = self._handlers.get(room_id)
                if handler:
                    try:
                        data = json.loads(msg["data"])
                        await handler(room_id, data)
                    except Exception as e:
                        logger.debug("PubSub handler 异常: %s", e)
        except Exception as e:
            logger.warning("Redis Pub/Sub 监听断开: %s", e)
            if self._pubsub:
                try:
                    self._pubsub.close()
                except Exception:
                    pass
                self._pubsub = None
            await asyncio.sleep(2)
            if self._listener_task and not self._listener_task.cancelled():
                self._listener_task = loop.create_task(self._pubsub_loop())


# ═══════════════════════════════════════════════════════════
# 协作房间（仅持有本进程内的 WebSocket 引用）
# ═══════════════════════════════════════════════════════════

class CollabRoom:
    """协作房间 — WS 连接由各 worker 本地持有。"""

    def __init__(self, room_id: str, initiator_id: str, initiator_name: str,
                 backend: CollabStateBackend):
        self.room_id = room_id
        self.initiator_id = initiator_id
        self.initiator_name = initiator_name
        self.backend = backend
        # ── 仅本进程内的 WebSocket 连接 ──
        self._local_ws: Dict[str, Any] = {}  # student_id → WebSocket

    @property
    def local_participant_ids(self) -> Set[str]:
        return set(self._local_ws.keys())

    def has_local_ws(self, student_id: str) -> bool:
        return student_id in self._local_ws

    def add_local_ws(self, student_id: str, ws):
        self._local_ws[student_id] = ws

    def remove_local_ws(self, student_id: str):
        self._local_ws.pop(student_id, None)

    async def send_to_local(self, student_id: str, data: str):
        """向本进程内的指定学生发送消息。

        终审十七批（P2）：加 5 秒发送超时——原实现裸 await send_text，
        一个停止读取数据但保持心跳的客户端（TCP 接收窗口满）会让流控
        阻塞在 send 上；broadcast_local 是顺序 await，全房广播协程将
        永久挂在该客户端，单人可瘫痪整个房间。超时按连接失效处理，
        移除本地引用，后续消息不再投递给该客户端。
        """
        ws = self._local_ws.get(student_id)
        if ws:
            try:
                await asyncio.wait_for(ws.send_text(data), timeout=5)
            except Exception:
                # 超时/断开均视为连接不可用：仅移除映射，不中断广播循环
                self._local_ws.pop(student_id, None)

    async def broadcast_local(self, message: dict, exclude: str = None,
                              _serialized: str = None):
        """向本进程内房间所有参与者广播。

        终审修复（P2）：_serialized 为 _broadcast_room 已序列化的 payload
        （已做过字节上限检查），本地路径直接复用，避免二次 json.dumps
        的重复内存开销。
        """
        data = _serialized if _serialized is not None else json.dumps(message, ensure_ascii=False)
        for sid in list(self._local_ws.keys()):
            if sid == exclude:
                continue
            await self.send_to_local(sid, data)


# ═══════════════════════════════════════════════════════════
# 协作 Hub（单例）
# ═══════════════════════════════════════════════════════════

class CollabHub:
    """全局协作管理器 — 自动选择本地或 Redis 后端。"""

    def __init__(self):
        self._backend: Optional[CollabStateBackend] = None
        self._backend_lock = threading.Lock()
        # 本进程内的活跃房间引用（持有 WS 对象）
        self._local_rooms: Dict[str, CollabRoom] = {}
        self._rooms_lock = threading.Lock()
        # 本进程内 student_id → WebSocket 映射（修复：Redis 后端会在写入在线状态时
        # 剔除 ws 字段（不可跨进程序列化），原实现从 backend.get_online 取 ws 恒为
        # None，导致 Redis 模式下接受协作邀请永远失败、邀请无法实时推送）
        self._ws_map: Dict[str, set] = {}
        self._ws_meta: Dict[str, tuple] = {}  # student_id -> (name, class_id)，供心跳重建 online 记录
        self._ws_map_lock = threading.Lock()
        # 协作开关缓存
        self._collab_enabled_cache: dict = {}
        self._collab_enabled_global_cache: tuple = (True, 0.0)
        self._COLLAB_CACHE_TTL = 3.0
        # PubSub 消息处理回调
        self._pubsub_ready = False
        # ── 滥用防护状态 ──
        # 每学生同时连接数计数（本地后端：进程内；Redis 后端：Redis INCR 跨 worker 精确）
        self._ws_conn_count: Dict[str, int] = {}
        # collab-start 频率限制的进程内滑动窗口兜底（MongoDB 不可用时）
        self._collab_start_times: Dict[str, list] = {}
        self._collab_start_lock = threading.Lock()
        # 广播发送侧限速：每房间独立令牌桶（懒创建 + 空闲回收）
        self._broadcast_buckets: Dict[str, tuple] = {}
        self._broadcast_buckets_lock = threading.Lock()

    @property
    def backend(self) -> CollabStateBackend:
        """延迟初始化状态后端。"""
        if self._backend is not None:
            return self._backend
        with self._backend_lock:
            if self._backend is not None:
                return self._backend
            if _is_redis_available():
                self._backend = RedisStateBackend()
                logger.info("协作状态后端: Redis（多 worker 共享）")
            else:
                self._backend = LocalStateBackend()
                logger.info("协作状态后端: 本地内存（单 worker）")
            return self._backend

    @property
    def is_redis_backend(self) -> bool:
        return isinstance(self.backend, RedisStateBackend)

    def invalidate_settings_cache(self):
        _settings_cache["data"] = None
        _settings_cache["ts"] = 0
        self._collab_enabled_cache.clear()
        self._collab_enabled_global_cache = (True, 0.0)

    def current_backend_type(self) -> str:
        """当前生效的协作状态后端类型（"redis" / "local"，不触发延迟初始化）。"""
        if self._backend is not None:
            return "redis" if isinstance(self._backend, RedisStateBackend) else "local"
        return "redis" if _is_redis_available() else "local"

    async def reload_backend(self, changed_keys: Optional[Set[str]] = None) -> str:
        """重建协作状态后端（Redis 设置变更后调用，使新配置即时生效）。

        changed_keys：本次改动涉及的设置键（enabled/host/port/password/db）。
        - 仅当改动实际影响当前后端（Redis 模式改任意连接参数、或本地 ↔ Redis
          切换）时才终止活跃房间（广播 collab-end 并落库，房间状态不跨后端迁移、
          记录日志）；无关改动（如 Redis 关闭时改 host）只清缓存，不打断进行中的协作
        - 清空本进程内房间/WS 引用、Pub/Sub 订阅与 Redis 探测缓存，此后首次访问
          backend 属性时按新配置惰性重建
        - 返回重建后生效的后端类型，供管理接口返回给前端展示
        """
        changed_keys = changed_keys or set()
        old_is_redis = self._backend is not None and isinstance(self._backend, RedisStateBackend)
        old_type = "redis" if old_is_redis else self.current_backend_type()
        # 重置 60s 探测缓存，立即按新配置判断 Redis 可用性
        _redis_avail_cache["ts"] = 0.0
        new_type = "redis" if _is_redis_available() else "local"
        needs_rebuild = (old_type != new_type) or (old_is_redis and bool(changed_keys))
        if not needs_rebuild:
            # 改动不影响当前后端（如 Redis 关闭时改 host）：仅清缓存即可
            self.invalidate_settings_cache()
            return old_type

        # 1) 终止旧后端下的活跃房间（参与者收到 collab-end 后退出）
        if self._backend is not None:
            try:
                for r in self.backend.get_all_active_rooms():
                    rid = r.get("room_id", "")
                    if rid:
                        try:
                            await self.end_room(rid, "admin", "backend-reload")
                        except Exception as e:
                            logger.warning("[CollabHub] 重建后端终止房间 %s 失败: %s", rid, e)
            except Exception:
                pass
            try:
                await self.backend.stop_pubsub_listener()
            except Exception:
                pass
        # 2) 丢弃本进程内的旧引用（旧 CollabRoom 持有失效 WS / 旧后端引用）
        with self._rooms_lock:
            self._local_rooms.clear()
        with self._ws_map_lock:
            self._ws_map.clear()
            self._ws_meta.clear()
        self._pubsub_ready = False
        # 3) 清空后端引用与缓存，下次访问 backend 属性时按新配置惰性重建
        with self._backend_lock:
            self._backend = None
        self.invalidate_settings_cache()
        logger.info("[CollabHub] 协作状态后端重建: %s → %s", old_type, new_type)
        return new_type

    # ── 内部：统一广播（自动选择 Pub/Sub 或本地）──

    async def _broadcast_room(self, room_id: str, message: dict,
                              exclude: str = None):
        """向房间所有参与者广播消息。
        Redis 后端：通过 Pub/Sub 发布（所有 worker 包括自己都会收到）。
        本地后端：直接通过本地 WS 广播。
        终审修复（P2）：发送侧防护——序列化一次并检查字节上限（与接收侧
        _MAX_WS_MESSAGE_BYTES 对齐，超限广播直接丢弃；房间状态接近上限时
        接收侧本就无法再收到更大消息，继续广播只会放大各 worker 内存）；
        每房间独立令牌桶限速（复用 _TokenBucket，懒创建 + 空闲回收），
        防脚本化高频广播轰炸。_payload 同时传给本地路径避免二次序列化。
        """
        _payload = json.dumps(message, ensure_ascii=False)
        if len(_payload.encode("utf-8")) > _BROADCAST_MAX_BYTES:
            logger.warning("广播消息超限已丢弃: room=%s, type=%s, bytes=%d",
                           room_id, message.get("type"), len(_payload.encode("utf-8")))
            return
        if not self._broadcast_bucket_consume(room_id):
            logger.warning("广播频率超限已丢弃: room=%s, type=%s",
                           room_id, message.get("type"))
            return
        if self.is_redis_backend:
            if exclude:
                message["_exclude"] = exclude
            await self.backend.publish_room(room_id, message)
        else:
            with self._rooms_lock:
                room = self._local_rooms.get(room_id)
            if room:
                await room.broadcast_local(message, exclude=exclude, _serialized=_payload)

    def _broadcast_bucket_consume(self, room_id: str) -> bool:
        """消耗房间广播令牌；令牌不足返回 False（该次广播丢弃）。

        桶按房间懒创建；条目数超过 _BROADCAST_BUCKET_MAX 时清退空闲
        _BROADCAST_BUCKET_IDLE 秒未活动的桶（与 _student_sem 空闲回收
        同思路，防止房间基数增长时桶表无限膨胀；全量扫描仅在超限时低频触发）。
        """
        now = time.monotonic()
        with self._broadcast_buckets_lock:
            entry = self._broadcast_buckets.get(room_id)
            if entry is None:
                entry = (_TokenBucket(_BROADCAST_RATE_PER_SEC, _BROADCAST_BURST), now)
                self._broadcast_buckets[room_id] = entry
            bucket, _last_active = entry
            ok = bucket.consume()
            self._broadcast_buckets[room_id] = (bucket, now)
            if len(self._broadcast_buckets) > _BROADCAST_BUCKET_MAX:
                stale_rooms = [rid for rid, (_b, ts) in self._broadcast_buckets.items()
                               if now - ts > _BROADCAST_BUCKET_IDLE]
                for rid in stale_rooms:
                    self._broadcast_buckets.pop(rid, None)
            return ok

    # ── 内部：跨 worker Pub/Sub 消息处理 ──

    async def _on_pubsub_message(self, room_id: str, message: dict):
        """收到 Redis Pub/Sub 消息 → 转发给本进程内的房间参与者。"""
        # 修复：房间终止信号（end_room 发布）——房间已在 Redis 删除，参与者已收到
        # collab-end，此处只需淘汰本 worker 的 CollabRoom 对象并退订频道，
        # 避免持有已关闭 WS 引用的房间对象泄漏
        if message.get("type") == "collab-room-closed":
            with self._rooms_lock:
                self._local_rooms.pop(room_id, None)
            # 终审修复（P2）：其他 worker 收到房间终止信号时同步回收广播令牌桶
            with self._broadcast_buckets_lock:
                self._broadcast_buckets.pop(room_id, None)
            await self.backend.unsubscribe_room(room_id)
            return
        with self._rooms_lock:
            room = self._local_rooms.get(room_id)
        if room:
            exclude = message.pop("_exclude", None)
            await room.broadcast_local(message, exclude=exclude)

    # ── 全局广播（跨 worker 管理消息，如关闭协作）──

    async def _broadcast_global(self, message: dict, skip_ids: Optional[Set[str]] = None):
        """向所有 worker 的所有在线学生广播全局消息。

        本地后端：直接遍历本进程 _ws_map 发送并关闭连接；
        Redis 后端：发布到全局频道，各 worker 的 _on_global_message 处理本地连接。
        """
        skip_ids = skip_ids or set()
        if self.is_redis_backend:
            message["_skip"] = list(skip_ids)
            await self.backend.publish_global(message)
        else:
            await self._close_local_ws(message, skip_ids)

    async def _close_local_ws(self, message: dict, skip_ids: Set[str]):
        """向本进程内的协作 WS 发送消息并关闭（协作已终止场景）。

        终审十一批（P1）：_ws_map 的值是**连接集合**（V4.4.4 连接级引用计数改造
        后每学生可有最多 3 条连接），原实现 `for sid, ws in items` 把集合当单个
        WebSocket 用，`ws.send_text` / `ws.close` 必抛 AttributeError 并被就地
        except 吞掉——教师关闭协作功能后，不在房间中的在线学生既收不到
        "教师已关闭协作功能" 提示，连接也不被断开（房间内学生走 end_room 的
        collab-end 广播，故该缺陷此前未被 e2e 协作用例暴露）。现按集合逐条发送。
        """
        data = json.dumps(message, ensure_ascii=False)
        with self._ws_map_lock:
            items = [(sid, list(conns or ())) for sid, conns in self._ws_map.items()]
        for sid, conns in items:
            if sid in skip_ids:
                continue
            for ws in conns:
                try:
                    await ws.send_text(data)
                except Exception:
                    pass
                try:
                    await ws.close(code=4003, reason="协作功能已关闭")
                except Exception:
                    pass

    async def _on_global_message(self, message: dict):
        """收到全局广播（Redis 后端各 worker 触发）→ 按消息类型分发。

        终审修复（P2-3）：原实现仅处理"关闭连接"——跨 worker 邀请等定向
        消息无分发路径，被邀请学生（在另一 worker 上在线）收不到实时提示，
        只能靠手动拉取 pending 邀请。新增 collab-invited 定向投递分支。
        """
        if message.get("type") == "collab-invited":
            to_id = message.get("to_id")
            if to_id:
                await self._send_to_student_if_online(to_id, message.get("payload") or {})
            return
        skip_ids = set(message.get("_skip") or [])
        await self._close_local_ws(message, skip_ids)

    # ── 在线状态（V4.4.4 修复：连接级引用计数）──
    # 原实现 _ws_map 为单值（每学生一条），而滥用防护允许每学生最多 3 条
    # 连接（多标签页/双设备）——第 2 条连接注册时覆盖第 1 条引用；任一条
    # 连接断开，finally 的 unregister_online 都会清掉该生全部在线状态，
    # 其余存活连接成为"已连接但不可见"的僵尸连接（教师端看不到、收不到
    # 邀请），且在房间内时断开一条连接还会把自己踢出房间。
    # 现改为连接集合 + 元信息：仅当连接数 0→1 时写 online 记录，仅当集合
    # 清空时才清理 online/房间资格；心跳发现 online 记录丢失时自动重建。

    def register_online(self, student_id: str, ws, name: str, class_id: str):
        with self._ws_map_lock:
            conns = self._ws_map.get(student_id)
            first = conns is None
            if conns is None:
                self._ws_map[student_id] = {ws}
            else:
                conns.add(ws)
            if first:
                self._ws_meta[student_id] = (name, class_id)
        if first:
            info = {
                "name": name,
                "class_id": class_id,
                "room_id": None,
                "last_heartbeat": time.time(),
            }
            self.backend.register_online(student_id, info)
            logger.info("[CollabHub] 学生 %s(%s) 上线", name, student_id)
        else:
            logger.debug("[CollabHub] 学生 %s 新增连接（已有存活连接，复用在线状态）", student_id)

    def unregister_online(self, student_id: str, ws=None):
        with self._ws_map_lock:
            conns = self._ws_map.get(student_id)
            if conns is None:
                return
            if ws is not None:
                conns.discard(ws)
            else:
                conns.clear()
            if conns:
                # 该生仍有其他存活连接：不清理 online 记录与房间资格
                return
            self._ws_map.pop(student_id, None)
            self._ws_meta.pop(student_id, None)
        info = self.backend.unregister_online(student_id)
        if info:
            logger.info("[CollabHub] 学生 %s(%s) 下线", info.get("name", ""), student_id)

    def is_online(self, student_id: str) -> bool:
        return self.backend.get_online(student_id) is not None

    # ── 滥用防护：每学生同时连接数上限 ──

    def _acquire_ws_slot(self, student_id: str) -> bool:
        """每学生同时连接数上限（默认 3），超出拒绝新连接。

        本地后端：进程内计数；Redis 后端：Redis INCR 计数（跨 worker 精确，
        带 5 分钟 TTL——worker 崩溃遗留的计数自动过期，不会永久占用名额）。
        """
        if self.is_redis_backend:
            try:
                key = "collab:conn:" + student_id
                n = self.backend.client.incr(key)
                if n > _MAX_WS_PER_STUDENT:
                    # 超限回滚占位，避免永久占用名额
                    self.backend.client.decr(key)
                    return False
                try:
                    self.backend.client.expire(key, 300)
                except Exception:
                    # expire 失败（如连接中断）：回滚已 incr 的计数，
                    # 否则留下无 TTL 的永久名额，连接永不释放；
                    # 重新抛出后由外层统一退化为进程内计数
                    try:
                        self.backend.client.decr(key)
                    except Exception:
                        pass
                    raise
                return True
            except Exception:
                pass  # Redis 不可用时退化为进程内计数
        with self._ws_map_lock:
            n = self._ws_conn_count.get(student_id, 0) + 1
            if n > _MAX_WS_PER_STUDENT:
                return False
            self._ws_conn_count[student_id] = n
            return True

    def _release_ws_slot(self, student_id: str):
        """释放连接名额（handle_websocket 的 finally 中调用）。"""
        if self.is_redis_backend:
            try:
                key = "collab:conn:" + student_id
                n = self.backend.client.decr(key)
                if n <= 0:
                    self.backend.client.delete(key)
                return
            except Exception:
                pass
        with self._ws_map_lock:
            n = self._ws_conn_count.get(student_id, 0)
            if n <= 1:
                self._ws_conn_count.pop(student_id, None)
            else:
                self._ws_conn_count[student_id] = n - 1

    # ── 滥用防护：collab-start 频率限制 ──

    def _check_collab_start_rate(self, student_id: str) -> bool:
        """发起协作频率限制：每学生每分钟最多 _COLLAB_START_MAX_PER_MINUTE 次。

        复用 proxy_common._check_daily_token_limit 的固定 _id 计数模式（_id 含
        学生+分钟 保证唯一、upsert 原子），不携带 minute_key 字段——避免与沙箱
        执行/代理限流的 (student_id, minute_key) 唯一索引冲突，互不干扰。
        MongoDB 不可用时回退进程内滑动窗口（保底限流）。
        """
        try:
            db = get_db()
            now_dt = datetime.now()
            minute_key = now_dt.strftime("%Y%m%d%H%M")
            expires_at = utcnow() + timedelta(minutes=2)
            doc = db["rate_limits"].find_one_and_update(
                {"_id": f"collab_start:{student_id}:{minute_key}"},
                {"$inc": {"count": 1},
                 "$set": {"expires_at": expires_at},
                 "$setOnInsert": {"student_id": student_id, "created_at": now_dt}},
                upsert=True,
                return_document=True,
            )
            if doc and doc.get("count", 1) > _COLLAB_START_MAX_PER_MINUTE:
                # 超限回滚占位（与代理限流"预占+回滚"同构）
                db["rate_limits"].update_one(
                    {"_id": f"collab_start:{student_id}:{minute_key}"},
                    {"$inc": {"count": -1}},
                )
                return False
            return True
        except Exception:
            pass
        # ── 进程内滑动窗口（兜底）──
        now = time.time()
        with self._collab_start_lock:
            window = self._collab_start_times.setdefault(student_id, [])
            window[:] = [t for t in window if now - t < 60.0]
            if not window:
                # 终审修复（P2）：窗口清空后删除条目，惰性回收空闲键——
                # 原实现仅置空 list，Mongo 不可用的长运行期内存中每学生
                # 永久残留一个空列表（与 _student_sem 空闲回收同思路）
                self._collab_start_times.pop(student_id, None)
                window = self._collab_start_times.setdefault(student_id, [])
            if len(window) >= _COLLAB_START_MAX_PER_MINUTE:
                return False
            window.append(now)
            return True

    def _get_local_ws(self, student_id: str):
        """获取本进程内某学生的任一 WebSocket 连接（V4.4.4：连接集合取一）。

        修复：不再从 backend.get_online 取 ws（Redis 后端已剔除该字段）。
        ws 是进程内对象，只能保存在本地 _ws_map 中；其他 worker 上的学生
        返回 None（实时推送由 Pub/Sub + 上线补发 pending 邀请兜底）。
        多连接时返回任一存活连接（推送为提示性消息，任一端收到即可）。
        """
        with self._ws_map_lock:
            conns = self._ws_map.get(student_id)
            if conns:
                return next(iter(conns))
            return None

    async def _send_to_student_if_online(self, student_id: str, payload: dict) -> None:
        """向本进程内目标学生的任一协作 WS 发送消息（跨 worker 定向投递用）。

        终审修复（P2-3）：发送方 worker 无法定位目标学生所在 worker，经全局
        频道广播后由各 worker 调用本方法；仅本进程在线且有连接的 worker 实际
        发送（其他 worker 收到 to_id 无连接，静默跳过）。
        """
        with self._ws_map_lock:
            conns = self._ws_map.get(student_id)
            ws = next(iter(conns)) if conns else None
        if ws:
            try:
                await ws.send_text(json.dumps(payload, ensure_ascii=False))
            except Exception:
                pass

    def get_online_peers(self, class_id: str, exclude_id: str) -> list:
        collab_settings = _get_collab_settings()
        same_class_only = collab_settings.get("same_class_only", True) if collab_settings else True

        peers = []
        for sid, info in self.backend.get_all_online().items():
            if sid == exclude_id:
                continue
            if same_class_only and info.get("class_id") != class_id:
                continue
            if info.get("room_id"):  # 已在协作中
                continue
            peers.append({
                "student_id": sid,
                "name": info.get("name", ""),
            })
        return peers

    def get_student_room(self, student_id: str) -> Optional[CollabRoom]:
        info = self.backend.get_online(student_id)
        if info and info.get("room_id"):
            rid = info["room_id"]
            with self._rooms_lock:
                room = self._local_rooms.get(rid)
                if room:
                    return room
            # 修复：多 worker（Redis 后端）下房间可能由其他 worker 创建，
            # 本地无房间对象——从共享后端惰性加载元数据（轻量对象，无本地
            # WS 连接；WS 由持有它的 worker 管理）。用于"已在协作中"判定、
            # HTTP 状态查询的参与者列表（均走 backend 共享状态，跨 worker 有效）。
            raw = self.backend.get_room(rid)
            if raw:
                room = CollabRoom(
                    rid,
                    raw.get("initiator_id", "") or "",
                    raw.get("initiator_name", "") or "",
                    self.backend,
                )
                with self._rooms_lock:
                    self._local_rooms[rid] = room
                return room
        return None

    # ── 房间管理 ──

    async def create_room(self, initiator_id: str, initiator_name: str,
                          cells_data: list) -> CollabRoom:
        room_id = f"collab_{str(ObjectId())}"
        self.backend.create_room(room_id, initiator_id, initiator_name, cells_data)
        room = CollabRoom(room_id, initiator_id, initiator_name, self.backend)

        with self._rooms_lock:
            self._local_rooms[room_id] = room

        # Redis 后端：订阅该房间的 Pub/Sub 频道
        await self.backend.subscribe_room(room_id, self._on_pubsub_message)

        # 持久化到 MongoDB
        db = get_db()
        try:
            db["collab_sessions"].insert_one({
                "room_id": room_id,
                "initiator_id": initiator_id,
                "initiator_name": initiator_name,
                "participants": [{
                    "student_id": initiator_id,
                    "name": initiator_name,
                    "role": "initiator",
                    "joined_at": datetime.now(),
                }],
                "status": "active",
                "created_at": datetime.now(),
            })
        except Exception:
            # 终审修复（P2）：MongoDB 写入失败时回滚已创建的后端房间、订阅与
            # 本地引用——原实现留下"幽灵房间"（前端显示创建成功但无会话记录，
            # 房间无法正常结束/清理，参与者在线状态悬挂在房间上）
            logger.exception("协作房间持久化失败，回滚房间创建: room_id=%s", room_id)
            with self._rooms_lock:
                self._local_rooms.pop(room_id, None)
            try:
                await self.backend.unsubscribe_room(room_id)
            except Exception:
                pass
            try:
                self.backend.delete_room(room_id)
            except Exception:
                pass
            raise
        logger.info("[CollabHub] 房间 %s 由 %s 创建", room_id, initiator_name)
        return room

    async def _ensure_pubsub(self):
        """确保 PubSub 监听器已启动（Redis 后端需要）。"""
        if self.is_redis_backend and not self._pubsub_ready:
            self.backend.set_global_handler(self._on_global_message)
            await self.backend.start_pubsub_listener()
            self._pubsub_ready = True

    async def end_room(self, room_id: str, ended_by: str, reason: str = "initiator"):
        room_data = self.backend.get_room(room_id)
        if not room_data:
            return

        # 统一广播（本地后端直接 WS 发送；Redis 后端通过 Pub/Sub 跨 worker）
        await self._broadcast_room(room_id, {
            "type": "collab-end",
            "ended_by": ended_by,
            "reason": reason,
        })

        # 清除参与者的房间标记
        for sid in room_data.get("participant_names", {}):
            self.backend.update_online_room(sid, None)

        # 取消 Pub/Sub 订阅 + 清理
        await self.backend.unsubscribe_room(room_id)
        self.backend.delete_room(room_id)
        # 终审修复（P2）：房间结束后回收该房间的广播令牌桶（防桶表残留）
        with self._broadcast_buckets_lock:
            self._broadcast_buckets.pop(room_id, None)
        # 修复：多 worker 下 end_room 仅清理调用方 worker 的 _local_rooms，
        # 其他 worker 的 CollabRoom 对象（持有已关闭/失效的 WS 引用）永不弹出，
        # 形成房间泄漏。Redis 后端发布房间终止信号，各 worker 收到后自行从
        # _local_rooms 淘汰本地房间对象并退订频道；本地后端直接弹出。
        if self.is_redis_backend:
            await self.backend.publish_room(room_id, {"type": "collab-room-closed"})
        else:
            with self._rooms_lock:
                self._local_rooms.pop(room_id, None)

        # 更新 MongoDB
        db = get_db()
        db["collab_sessions"].update_one(
            {"room_id": room_id, "status": "active"},
            {"$set": {"status": "ended", "ended_at": utcnow(),
                      "ended_by": ended_by, "end_reason": reason}},
        )
        logger.info("[CollabHub] 房间 %s 已终止，原因: %s", room_id, reason)

    # ── 邀请管理 ──

    async def send_invitations(self, from_id: str, from_name: str,
                               room_id: str, target_ids: list):
        from_info = self.backend.get_online(from_id)
        from_class_id = from_info.get("class_id", "") if from_info else ""

        collab_settings = _get_collab_settings()
        same_class_only = collab_settings.get("same_class_only", True) if collab_settings else True

        invited = []
        for tid in target_ids:
            info = self.backend.get_online(tid)
            if not info:
                continue
            if info.get("room_id"):
                continue
            if same_class_only and info.get("class_id", "") != from_class_id:
                continue

            inv = {
                "from_id": from_id,
                "from_name": from_name,
                "room_id": room_id,
                "timestamp": time.time(),
            }
            self.backend.add_invitation(tid, inv)

            # 推送给目标学生（仅在本进程内有效时才发送；跨 worker 由 Pub/Sub 兜底）
            ws = self._get_local_ws(tid)
            if ws:
                try:
                    await ws.send_text(json.dumps({
                        "type": "collab-invited",
                        "from_id": from_id,
                        "from_name": from_name,
                        "room_id": room_id,
                    }, ensure_ascii=False))
                except Exception:
                    pass
            elif self.is_redis_backend:
                # 终审修复（P2-3）：目标学生在其他 worker——此前静默跳过，
                # 多 worker 部署下被邀请学生收不到实时提示（注释声称 Pub/Sub
                # 兜底但实现缺失）。经全局频道定向广播，各 worker 的
                # _on_global_message 对在线且匹配 to_id 的连接投递。
                await self.backend.publish_global({
                    "type": "collab-invited",
                    "to_id": tid,
                    "payload": {
                        "type": "collab-invited",
                        "from_id": from_id,
                        "from_name": from_name,
                        "room_id": room_id,
                    },
                })

            # 持久化到 MongoDB
            db = get_db()
            db["collab_invitations"].insert_one({
                "room_id": room_id,
                "from_id": from_id,
                "from_name": from_name,
                "to_id": tid,
                "status": "pending",
                "created_at": datetime.now(),
                # 修复：pending 邀请永不过期——原部分 TTL 索引只覆盖 accepted/rejected
                # 且要求 responded_at 存在，pending 不写 responded_at。expires_at
                # （UTC，创建后 _INVITATION_DB_TTL_MINUTES 分钟）由无条件 TTL 索引清理
                "expires_at": utcnow() + timedelta(minutes=_INVITATION_DB_TTL_MINUTES),
            })
            invited.append(tid)

        return invited

    def get_pending_invitations(self, student_id: str) -> list:
        return self.backend.get_pending_invitations(student_id)

    def _verify_invitation(self, student_id: str, room_id: str) -> bool:
        pending = self.backend.get_pending_invitations(student_id)
        return any(inv.get("room_id") == room_id for inv in pending)

    async def accept_invitation(self, student_id: str, student_name: str, room_id: str):
        existing = self.get_student_room(student_id)
        if existing and existing.room_id != room_id:
            logger.warning("[CollabHub] 学生 %s 已在房间 %s，拒绝加入 %s",
                           student_name, existing.room_id, room_id)
            return False

        room_data = self.backend.get_room(room_id)
        if not room_data:
            # 终审修复：房间不存在时不销毁邀请（原实现在查询前即
            # remove_invitation——房间不存在/已结束也应保留邀请数据一致性）
            return False

        # 终审修复（P2-07）：房间容量校验——原仅 collab-start 邀请时限制
        # target_ids 数量，接受路径不检查当前参与者数，异常状态/并发下可超过
        # 上限。语义与邀请检查一致：max_collaborators 为最多协作者数，
        # 房间总人数上限 = 1（发起人）+ max_collaborators，超限返回 "full"
        # 由调用方发送明确拒绝消息
        try:
            db = get_db()
            # 终审修复：WebSocket 异步路径同步 pymongo 调用移入线程池，不阻塞事件循环
            collab_settings = await asyncio.to_thread(db["system_config"].find_one, {"_id": "collab_settings"})
            max_collaborators = collab_settings.get("max_collaborators", 5) if collab_settings else 5
        except Exception:
            max_collaborators = 5
        current_participants = room_data.get("participant_names") or {}
        # P1 终审修复：容量语义统一为"总人数上限 = 1（发起人）+ max_collaborators
        # 协作者"——原代码 len(participant_names)（含发起人）直接与 max_collaborators
        # 比较，实际容量比注释宣称的少 1，且与 collab-start 邀请上限
        # （最多邀请 max_collaborators 人）口径不一致。
        # 终审九批（P3）：预检由 > 改为 >=，与 1697 行后验口径一致——恰好满员
        # （len == max+1）时预检直接拒绝，消除"加入→踢出"瞬时超员状态。
        if len(current_participants) >= max_collaborators + 1:
            # 终审修复：容量校验通过前不销毁邀请——原实现 remove_invitation 在
            # 容量校验之前执行，房间恰满时学生收到"人数已满"但邀请已被消费，
            # 之后有人退出也无法再接受，需教师重新邀请。
            logger.warning("[CollabHub] 房间 %s 人数超限（%s/%s），拒绝 %s 加入",
                           room_id, len(current_participants), max_collaborators + 1, student_name)
            return "full"

        # 获取本进程内的 WS（修复：Redis 模式下 backend.get_online 无 ws 字段，
        # 从本地 _ws_map 取，否则接受邀请在 Redis 模式下恒失败）
        ws = self._get_local_ws(student_id)
        if not ws:
            logger.warning("[CollabHub] 学生 %s 不在本进程内，无法接受邀请", student_id)
            return False

        # 更新后端状态
        self.backend.add_room_participant(room_id, student_id, student_name)
        self.backend.update_online_room(student_id, room_id)

        # P1 终审修复（后验回滚）：预检与 add_room_participant 在 Redis 多 worker
        # 下非原子——两个 worker 可同时通过预检再各自加入致超员。加入后二次
        # 校验，超限回滚本次加入（与提交记录声称的"上限后验回滚"实现对齐）。
        room_after = self.backend.get_room(room_id)
        if room_after and len(room_after.get("participant_names") or {}) > max_collaborators + 1:
            self.backend.remove_room_participant(room_id, student_id)
            self.backend.update_online_room(student_id, None)
            logger.warning("[CollabHub] 房间 %s 后验超员（%s），回滚 %s 的加入",
                           room_id, len(room_after.get("participant_names") or {}), student_name)
            return "full"

        # 终审修复：所有校验（房间存在/容量预检+后验/本进程 WS）通过后才销毁
        # 邀请——并发超员回滚后邀请保留，学生可在有人退出后再次接受。
        self.backend.remove_invitation(student_id, room_id)

        # 加入本地房间
        with self._rooms_lock:
            local_room = self._local_rooms.get(room_id)
        if not local_room:
            # 本进程首次接触此房间（房间由其他 worker 创建）
            local_room = CollabRoom(room_id,
                                    room_data.get("initiator_id", ""),
                                    room_data.get("initiator_name", ""),
                                    self.backend)
            with self._rooms_lock:
                self._local_rooms[room_id] = local_room
            await self.backend.subscribe_room(room_id, self._on_pubsub_message)

        local_room.add_local_ws(student_id, ws)

        # 统一广播（本地后端直接 WS 发送；Redis 后端通过 Pub/Sub 跨 worker）
        await self._broadcast_room(room_id, {
            "type": "collab-join",
            "student_id": student_id,
            "name": student_name,
        })

        # 终审修复（P2-1）：补发 collab-accepted 给发起人——此前前端有该消息
        # 分支但后端从不发送（发起人只看到 collab-started 的"已发送邀请"），
        # "XX 已接受你的协作邀请"的即时反馈永不显示（死代码）。发起人在其他
        # worker 时推送失败无害（提示性消息，Pub/Sub 不转发个人消息）。
        _initiator_id = room_data.get("initiator_id", "")
        if _initiator_id and _initiator_id != student_id:
            _init_ws = self._get_local_ws(_initiator_id)
            if _init_ws:
                try:
                    await _init_ws.send_text(json.dumps({
                        "type": "collab-accepted",
                        "name": student_name,
                    }, ensure_ascii=False))
                except Exception:
                    pass

        # 通知新加入者房间状态
        participant_names = self.backend.get_participant_names(room_id)
        try:
            await ws.send_text(json.dumps({
                "type": "collab-room-state",
                "room_id": room_id,
                "initiator_id": room_data.get("initiator_id", ""),
                "initiator_name": room_data.get("initiator_name", ""),
                "participants": [{"student_id": sid, "name": n}
                                 for sid, n in participant_names.items()],
                "cells": room_data.get("cells_data", []),
            }, ensure_ascii=False))
        except Exception:
            pass

        # 更新 MongoDB
        db = get_db()
        db["collab_invitations"].update_one(
            {"room_id": room_id, "to_id": student_id, "status": "pending"},
            {"$set": {"status": "accepted", "responded_at": utcnow()}},
        )
        db["collab_sessions"].update_one(
            {"room_id": room_id, "status": "active"},
            {"$push": {"participants": {
                "student_id": student_id,
                "name": student_name,
                "role": "collaborator",
                "joined_at": datetime.now(),
            }}},
        )
        return True

    def reject_invitation(self, student_id: str, room_id: str):
        self.backend.remove_invitation(student_id, room_id)
        db = get_db()
        db["collab_invitations"].update_one(
            {"room_id": room_id, "to_id": student_id, "status": "pending"},
            {"$set": {"status": "rejected", "responded_at": utcnow()}},
        )

    # ── WebSocket 消息处理 ──

    async def handle_websocket(self, ws, student_id: str, student_name: str,
                               class_id: str):
        await self._ensure_pubsub()
        # ── 滥用防护：每学生同时连接数上限（超出拒绝新连接）──
        if not self._acquire_ws_slot(student_id):
            logger.warning("[CollabHub] 协作 WS 连接数超限，拒绝: student=%s", student_id)
            try:
                await ws.close(code=4003, reason="同时打开的协作窗口过多，请关闭其他窗口后重试")
            except Exception:
                pass
            return
        # 令牌桶：每连接消息速率限制（超限断开，见下方消息循环）
        bucket = _TokenBucket(_WS_MSG_RATE_PER_SEC, _WS_MSG_BURST)
        _ws_gauge_delta(1)
        try:
            self.register_online(student_id, ws, student_name, class_id)
            self.backend.cleanup_expired_invitations(student_id)

            # 发送待处理邀请
            pending = self.backend.get_pending_invitations(student_id)
            for inv in pending:
                try:
                    await ws.send_text(json.dumps({
                        "type": "collab-invited",
                        "from_id": inv["from_id"],
                        "from_name": inv["from_name"],
                        "room_id": inv["room_id"],
                    }, ensure_ascii=False))
                except Exception:
                    pass

            try:
                while True:
                    try:
                        # 修复：接收超时检测——客户端异常断连（无 close 帧）时主动断开，
                        # 不再依赖 TCP/nginx 超时（原 nginx proxy_read_timeout 高达 3600s）
                        data = await asyncio.wait_for(ws.receive_text(), timeout=_WS_RECEIVE_TIMEOUT)
                    except asyncio.TimeoutError:
                        logger.info("协作 WS 心跳超时，断开连接: student=%s", student_id)
                        try:
                            await ws.close(code=4002, reason="心跳超时")
                        except Exception:
                            pass
                        return
                    # ── 滥用防护：每连接消息速率限制（令牌桶 30 条/秒，超限断开）──
                    if not bucket.consume():
                        logger.warning("协作 WS 消息速率超限，断开连接: student=%s", student_id)
                        try:
                            await ws.close(code=4003, reason="消息发送过于频繁")
                        except Exception:
                            pass
                        return
                    if len(data.encode("utf-8")) > _MAX_WS_MESSAGE_BYTES:
                        await ws.close(code=1009, reason="消息过大")
                        return
                    try:
                        msg = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict):
                        await self._send_error(ws, "消息格式错误")
                        continue
                    await self._process_message(ws, student_id, student_name, class_id, msg)
            except WebSocketDisconnect:
                pass
        finally:
            self._release_ws_slot(student_id)
            _ws_gauge_delta(-1)
            # 断线清理（V4.4.4：传当前 ws 做连接级引用计数——多标签页/双设备
            # 下任一连接断开不再清掉该生全部在线状态；仅当全部连接断开时才
            # 执行下方房间清理与下线广播。修复：不再依赖 online.room_id——它
            # 可能在 collab-leave / 房间终止时已被置 None，导致本地 WS 引用与
            # 参与者名单残留。改为从本进程房间对象中查找所属房间再清理）
            self.unregister_online(student_id, ws)
            # V4.4.4：该生仍有其他存活连接时，不清房间（CollabRoom 房间级
            # 仍为单值模型，此处防止断开一条连接把自己踢出房间）
            with self._ws_map_lock:
                still_connected = bool(self._ws_map.get(student_id))
            if still_connected:
                return
            with self._rooms_lock:
                local_rooms = list(self._local_rooms.values())
            for local_room in local_rooms:
                if not local_room.has_local_ws(student_id):
                    continue
                local_room.remove_local_ws(student_id)
                is_empty = self.backend.remove_room_participant(local_room.room_id, student_id)
                # 统一广播 leave（房间已终止时广播为空操作，安全）
                await self._broadcast_room(local_room.room_id, {
                    "type": "collab-leave",
                    "student_id": student_id,
                    "name": student_name,
                })
                if is_empty or student_id == local_room.initiator_id:
                    await self.end_room(local_room.room_id, student_id, "disconnect")

    async def _process_message(self, ws, student_id: str, student_name: str,
                               class_id: str, msg: dict):
        msg_type = msg.get("type", "")

        # ── 心跳 ──
        if msg_type == "heartbeat":
            info = self.backend.get_online(student_id)
            if info:
                info["last_heartbeat"] = time.time()
                self.backend.register_online(student_id, info)
            else:
                # V4.4.4（M-1）：online 记录丢失（多 worker 下 TTL 过期/并发
                # 清理）但本地连接仍存活——重建记录，避免该生成为"已连接但
                # 不可见"的僵尸状态（教师端看不到、收不到邀请）
                with self._ws_map_lock:
                    meta = self._ws_meta.get(student_id)
                    has_conn = bool(self._ws_map.get(student_id))
                if meta and has_conn:
                    name, class_id = meta
                    self.backend.register_online(student_id, {
                        "name": name,
                        "class_id": class_id,
                        "room_id": None,
                        "last_heartbeat": time.time(),
                    })
            return

        # ── 获取在线同学 ──
        if msg_type == "get-online-peers":
            peers = self.get_online_peers(class_id, student_id)
            try:
                await ws.send_text(json.dumps({
                    "type": "online-peers", "peers": peers,
                }, ensure_ascii=False))
            except Exception:
                pass
            return

        # ── 拉取待处理邀请（跨 worker 场景：邀请方与被邀请方不在同一进程）──
        if msg_type == "get-pending-invitations":
            self.backend.cleanup_expired_invitations(student_id)
            pending = self.backend.get_pending_invitations(student_id)
            for inv in pending:
                try:
                    await ws.send_text(json.dumps({
                        "type": "collab-invited",
                        "from_id": inv["from_id"],
                        "from_name": inv["from_name"],
                        "room_id": inv["room_id"],
                    }, ensure_ascii=False))
                except Exception:
                    pass
            return

        # ── 发起协作 ──
        if msg_type == "collab-start":
            if not self._check_collab_enabled(student_id):
                await self._send_error(ws, "教师未开启协作功能，无法发起协作")
                return
            if self.get_student_room(student_id):
                await self._send_error(ws, "你已在协作中，请先退出当前协作")
                return
            # ── 滥用防护：发起协作频率限制（每学生每分钟最多 3 次）──
            # 终审修复（P2）：频率检查含 MongoDB 原子计数往返（find_one_and_update），
            # WebSocket 异步路径同步调用会阻塞事件循环——移出到线程池
            if not await asyncio.to_thread(self._check_collab_start_rate, student_id):
                await self._send_error(ws, "发起协作过于频繁，请稍后再试（上限 3 次/分钟）")
                return

            try:
                cells_data = _validate_cells(msg.get("cells", []))
            except ValueError as e:
                await self._send_error(ws, str(e))
                return
            target_ids = msg.get("target_ids", [])
            if not isinstance(target_ids, list):
                await self._send_error(ws, "target_ids 必须为数组")
                return
            target_ids = list(dict.fromkeys(str(x) for x in target_ids if str(x) and str(x) != student_id))

            db = get_db()
            # 终审修复：WebSocket 异步路径同步 pymongo 调用移入线程池，不阻塞事件循环
            collab_settings = await asyncio.to_thread(db["system_config"].find_one, {"_id": "collab_settings"})
            max_collaborators = collab_settings.get("max_collaborators", 5) if collab_settings else 5
            if len(target_ids) > max_collaborators:
                await self._send_error(ws, f"最多邀请 {max_collaborators} 位同学协作")
                return

            try:
                room = await self.create_room(student_id, student_name, cells_data)
            except Exception:
                # 终审修复（P2）：create_room 中途失败（MongoDB 写入异常）——
                # 通知发起方失败并终止流程，避免前端收到 collab-started 后
                # 处于半初始化状态（房间已部分创建但无会话记录）
                await self._send_error(ws, "协作房间创建失败，请重试")
                return
            room.add_local_ws(student_id, ws)
            self.backend.add_room_participant(room.room_id, student_id, student_name)
            self.backend.update_online_room(student_id, room.room_id)

            invited = await self.send_invitations(student_id, student_name,
                                                  room.room_id, target_ids)
            try:
                await ws.send_text(json.dumps({
                    "type": "collab-started",
                    "room_id": room.room_id,
                    "invited": invited,
                }, ensure_ascii=False))
            except Exception:
                pass
            return

        # ── 接受邀请 ──
        if msg_type == "collab-accept":
            room_id = msg.get("room_id", "")
            if not self._check_collab_enabled(student_id):
                await self._send_error(ws, "教师未开启协作功能，无法加入协作")
                return
            if not self._verify_invitation(student_id, room_id):
                await self._send_error(ws, "无效的协作邀请")
                return
            result = await self.accept_invitation(student_id, student_name, room_id)
            if result == "full":
                await self._send_error(ws, "协作房间人数已满，无法加入")
            elif not result:
                await self._send_error(ws, "无法加入协作房间，请检查是否已在其他协作中")
            return

        # ── 拒绝邀请 ──
        if msg_type == "collab-reject":
            self.reject_invitation(student_id, msg.get("room_id", ""))
            return

        # ── 退出协作 ──
        if msg_type == "collab-leave":
            _online_info = self.backend.get_online(student_id) or {}
            room_id = _online_info.get("room_id", "")
            with self._rooms_lock:
                room = self._local_rooms.get(room_id)
            if room is None and room_id:
                # 审查 P1：多 worker 下房间可能位于其他 worker——原实现本地
                # 无 room 时静默 return，学生点"退出协作"无任何反馈且在线
                # 状态不清，阻止其重新发起/加入协作。与 collab-end 对齐：
                # 本地无对象时改查共享后端，执行参与者移除与在线房间清理
                # （end_room 的广播/清理同样走共享后端，跨 worker 安全）。
                raw = self.backend.get_room(room_id)
                if raw:
                    is_empty = self.backend.remove_room_participant(room_id, student_id)
                    self.backend.update_online_room(student_id, None)
                    try:
                        await ws.send_text(json.dumps({
                            "type": "collab-left", "room_id": room_id,
                        }, ensure_ascii=False))
                    except Exception:
                        pass
                    if is_empty:
                        await self.end_room(room_id, student_id, "all-left")
                return
            if room:
                # 终审修复（P2）：多标签页连接级判定——一页点"退出协作"时若该生
                # 在本进程还有其他存活连接（另一标签页/设备），仅当前连接退出，
                # 不把该生从房间移除（否则另一标签页被误踢、_local_ws 唯一引用
                # 被删后收不到任何房间消息，教师端却仍显示其在线）。与断线清理
                # 的 still_connected 逻辑对称。
                with self._ws_map_lock:
                    _conns = self._ws_map.get(student_id)
                    other_connected = bool(_conns) and len(_conns) > 1
                if other_connected:
                    try:
                        await ws.send_text(json.dumps({
                            "type": "collab-left", "room_id": room.room_id,
                        }, ensure_ascii=False))
                    except Exception:
                        pass
                    return
                room.remove_local_ws(student_id)
                is_empty = self.backend.remove_room_participant(room.room_id, student_id)
                self.backend.update_online_room(student_id, None)

                leave_msg = {
                    "type": "collab-notify",
                    "message": f"{student_name} 退出了协作",
                    "from_id": student_id,
                    "from_name": student_name,
                }
                await self._broadcast_room(room.room_id, leave_msg)

                if is_empty:
                    await self.end_room(room.room_id, student_id, "all-left")
                try:
                    await ws.send_text(json.dumps({
                        "type": "collab-left", "room_id": room.room_id,
                    }, ensure_ascii=False))
                except Exception:
                    pass
            return

        # ── 终止协作（发起人）──
        if msg_type == "collab-end":
            info = self.backend.get_online(student_id)
            room_id = info.get("room_id") if info else ""
            if room_id:
                with self._rooms_lock:
                    room = self._local_rooms.get(room_id)
                # 修复：多 worker 下房间可能在其他 worker——本地无对象时改查
                # 共享后端的房间数据（initiator 判定与 end_room 的广播清理
                # 均走 backend，跨 worker 安全）
                if room is None:
                    raw = self.backend.get_room(room_id)
                    if raw and raw.get("initiator_id") == student_id:
                        await self.end_room(room_id, student_id, "initiator")
                elif room.initiator_id == student_id:
                    await self.end_room(room_id, student_id, "initiator")
            return

        # ── Cell / 编辑消息 ──
        info = self.backend.get_online(student_id)
        room_id = info.get("room_id") if info else ""
        if not room_id:
            return

        with self._rooms_lock:
            room = self._local_rooms.get(room_id)
        if not room:
            # 终审修复（P2-06）：多 worker 下房间可能在其他 worker——原静默
            # return，学生编辑无任何反馈（前端误以为已保存）。改为明确报错，
            # 提示重连（重连后 WS 会绑定到持有该房间的 worker）
            await self._send_error(ws, "房间不在当前服务器实例，请刷新页面重连")
            return

        # 修复：编辑类消息校验协作开关——教师关闭协作后，已建立的旧房间
        # 在 Redis 多 worker 下仍可继续编辑，与"关闭即终止"语义不符。
        if not self._check_collab_enabled(student_id):
            await self._send_error(ws, "协作功能已关闭")
            try:
                await ws.close(code=4003, reason="协作功能已关闭")
            except Exception:
                pass
            return

        if msg_type == "cell-update":
            cell_id = str(msg.get("cell_id", ""))
            source = msg.get("source", "")
            if len(cell_id) > _MAX_CELL_ID_CHARS or not isinstance(source, str):
                await self._send_error(ws, "Cell 更新格式错误")
                return
            if len(source) > _MAX_CELL_SOURCE_CHARS:
                await self._send_error(ws, "单个 Cell 内容过长")
                return
            # 终审修复（P1-3）：cell-add 分支合并后有 _validate_cells 后验+回滚，
            # cell-update 分支缺失——update 为原地修改，房间已接近 _MAX_ROOM_STATE_BYTES
            # 时恶意/意外大源更新可使合并后总大小超限且无感知。与 cell-add 对齐：
            # 更新前备份受影响 cell 的旧 source 用于回滚（快照失败不阻断主流程，后验仍执行）。
            # 终审修复（P2）：只备份受影响 cell——原实现 deepcopy 整份 cells_data，
            # 大房间每次 cell-update 都要全量复制所有 cell（内存×2 瞬时尖峰 +
            # O(房间大小) 耗时）；update 仅改动目标 cell，回滚也只需其旧值。
            saved_source = None
            try:
                room_snapshot = self.backend.get_room(room_id)
                if room_snapshot:
                    for _c in (room_snapshot.get("cells_data") or []):
                        if isinstance(_c, dict) and str(_c.get("id", "")) == cell_id:
                            saved_source = _c.get("source")
                            break
            except Exception:
                saved_source = None  # 快照失败：后验仍执行，仅回滚降级（不再恢复）
            # 修复：改用原子读-改-写（Redis 后端 Lua 执行），避免跨 worker 并发编辑互相覆盖
            merged = self.backend.apply_cell_op(room_id, "update",
                                                cell_id=cell_id, source=source)
            if merged is None:
                await self._send_error(ws, "Cell 更新失败，请重试")
                return
            # 后验：与 cell-add 分支一致——合并结果超过数量/总大小上限时回滚
            # （写回受影响 cell 的旧 source）并向客户端返回明确错误
            # 终审修复（P2）增量校验：update 为原地替换，总量变化仅取决于新旧
            # source 字节差；source 未增长（且快照成功拿到旧值）时总量不可能
            # 超过此前已通过的 _validate_cells 校验值，跳过完整后验省去
            # O(房间大小) 全量检查；快照失败或 source 增长时仍执行全量后验。
            _src_bytes = len(source.encode("utf-8"))
            if saved_source is None or _src_bytes > len(str(saved_source).encode("utf-8")):
                try:
                    _validate_cells(merged)
                except ValueError as e:
                    if saved_source is not None:
                        try:
                            self.backend.apply_cell_op(room_id, "update",
                                                       cell_id=cell_id, source=saved_source)
                        except Exception:
                            logger.warning("cell-update 超限回滚失败（room=%s）", room_id)
                    await self._send_error(ws, str(e))
                    return
            broadcast_msg = {
                "type": "cell-update", "cell_id": cell_id,
                "source": source, "from_id": student_id, "from_name": student_name,
            }
            await self._broadcast_room(room_id, broadcast_msg)

        elif msg_type == "cell-add":
            cell = msg.get("cell", {})
            after_id = msg.get("after_id")
            try:
                cell = _validate_cells([cell])[0]
            except ValueError as e:
                await self._send_error(ws, str(e))
                return
            if not cell.get("id"):
                # 毫秒时间戳 + 学号后四位可能碰撞（同一学生快速连加），追加纳秒级后缀保证唯一
                cell["id"] = f"cell_{int(time.time()*1000)}_{student_id[-4:]}_{time.time_ns()}"
            merged = self.backend.apply_cell_op(room_id, "add",
                                                cell=cell, after_id=after_id)
            if merged is None:
                await self._send_error(ws, "Cell 添加失败，请重试")
                return
            # 后验：并发下合并结果可能超过数量/总大小上限，超限则回滚（写回旧数据）
            try:
                _validate_cells(merged)
            except ValueError as e:
                # 修复：apply_cell_op 为同步方法（本函数同文件的其它三处调用均未 await），
                # 此处多写 await 会抛 TypeError 导致 cell-add 后验失败路径崩溃。
                self.backend.apply_cell_op(room_id, "delete", cell_id=cell["id"])
                await self._send_error(ws, str(e))
                return
            broadcast_msg = {
                "type": "cell-add", "cell": cell, "after_id": after_id,
                "from_id": student_id,
            }
            await self._broadcast_room(room_id, broadcast_msg)

        elif msg_type == "cell-delete":
            cell_id = msg.get("cell_id", "")
            merged = self.backend.apply_cell_op(room_id, "delete", cell_id=cell_id)
            if merged is None:
                await self._send_error(ws, "Cell 删除失败，请重试")
                return
            broadcast_msg = {
                "type": "cell-delete", "cell_id": cell_id, "from_id": student_id,
            }
            await self._broadcast_room(room_id, broadcast_msg)

        elif msg_type == "cell-focus":
            broadcast_msg = {
                "type": "cell-focus", "cell_id": msg.get("cell_id", ""),
                "from_id": student_id, "from_name": student_name,
            }
            await self._broadcast_room(room_id, broadcast_msg)

        elif msg_type == "edit-claim":
            broadcast_msg = {
                "type": "collab-editing", "action": "claim",
                "cell_id": msg.get("cell_id", ""),
                "from_id": student_id, "from_name": student_name,
            }
            await self._broadcast_room(room_id, broadcast_msg)

        elif msg_type == "edit-release":
            broadcast_msg = {
                "type": "collab-editing", "action": "release",
                "cell_id": msg.get("cell_id", ""),
                "from_id": student_id, "from_name": student_name,
            }
            await self._broadcast_room(room_id, broadcast_msg)

    async def _send_error(self, ws, message: str):
        try:
            await ws.send_text(json.dumps({
                "type": "collab-error", "message": message,
            }, ensure_ascii=False))
        except Exception:
            pass

    # ── 协作开关缓存 ──

    def _check_collab_enabled(self, student_id: str) -> bool:
        now = time.time()
        global_enabled, global_ts = self._collab_enabled_global_cache
        if now - global_ts > self._COLLAB_CACHE_TTL:
            try:
                db = get_db()
                collab_settings = db["system_config"].find_one({"_id": "collab_settings"})
                global_enabled = collab_settings.get("enabled", False) if collab_settings else False
            except Exception:
                global_enabled = False
            self._collab_enabled_global_cache = (global_enabled, now)
        if not global_enabled:
            return False

        cached = self._collab_enabled_cache.get(student_id)
        if cached and now - cached[1] < self._COLLAB_CACHE_TTL:
            return cached[0]
        try:
            db = get_db()
            student_setting = db["workspace_student_settings"].find_one({"student_id": student_id})
            enabled = not (student_setting and student_setting.get("collab_enabled") is False)
        except Exception:
            enabled = True
        self._collab_enabled_cache[student_id] = (enabled, now)
        # 修复：缓存惰性清理——超过上限（1000 项）时清除 10 分钟未使用的旧项
        # （条目 TTL 仅 3 秒，超过 10 分钟未刷新的条目必然是死数据）；
        # 极端并发下全部新鲜则整体清空兜底，防止学生基数增长时无限膨胀
        if len(self._collab_enabled_cache) > _COLLAB_ENABLED_CACHE_MAX:
            _cutoff = now - _COLLAB_ENABLED_CACHE_STALE
            for _k in [k for k, (_v, _ts) in self._collab_enabled_cache.items() if _ts < _cutoff]:
                self._collab_enabled_cache.pop(_k, None)
            if len(self._collab_enabled_cache) > _COLLAB_ENABLED_CACHE_MAX:
                self._collab_enabled_cache.clear()
        return enabled

    # ── 管理接口 ──

    def get_active_sessions(self) -> list:
        rooms = self.backend.get_all_active_rooms()
        sessions = []
        for r in rooms:
            sessions.append({
                "room_id": r.get("room_id", ""),
                "initiator_id": r.get("initiator_id", ""),
                "initiator_name": r.get("initiator_name", ""),
                "participants": [
                    {"student_id": sid, "name": name}
                    for sid, name in r.get("participant_names", {}).items()
                ],
                "created_at": r.get("created_at", ""),
            })
        return sessions

    def get_online_count(self) -> int:
        return len(self.backend.get_all_online())

    async def admin_end_room(self, room_id: str):
        await self.end_room(room_id, "admin", "admin")

    async def notify_collab_disabled(self, skip_message_student_ids: Optional[Set[str]] = None):
        """协作功能被关闭：通知并断开所有在线协作连接。

        修复：原实现遍历 backend.get_all_online() 取 ws——Redis 后端无 ws 字段，
        只关闭了本 worker 的连接，其他 worker 的学生连接残留。
        现在通过全局广播（本地直接关闭 / Redis 走 Pub/Sub 跨 worker 关闭）。
        """
        await self._broadcast_global({
            "type": "collab-disabled",
            "message": "教师已关闭协作功能",
        }, skip_ids=skip_message_student_ids)


# 全局单例
hub = CollabHub()
