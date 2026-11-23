"""教师协作管理：全局开关、协作设置、Redis 缓存、活跃会话监控、强制终止。"""
import asyncio
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pymongo import ReturnDocument
from auth import get_current_admin
from database import get_db
from collab_hub import hub

logger = logging.getLogger(__name__)

# 修复：GET /redis-settings 曾返回 password 明文，前端直接回显到 DOM
# （凭据泄露/XSS 面）。约定：非空密码以掩码标记 "__set__" 返回；保存端识别
# 该标记时不覆盖原值（保持旧密码）。空密码原样返回（前端显示为空、可正常写入）。
_PASSWORD_MASK = "__set__"

router = APIRouter(prefix="/admin/collab", tags=["admin-collab"])

DEFAULT_COLLAB_SETTINGS = {
    "enabled": False,           # 默认关闭协作（本地部署常用）
    "max_collaborators": 5,
    "same_class_only": True,
}

DEFAULT_REDIS_SETTINGS = {
    "enabled": False,
    "host": "127.0.0.1",
    "port": 6379,
    "password": "",
    "db": 0,
}


def _get_collab_settings(database) -> dict:
    """获取协作设置，无则创建默认，并补齐历史缺失字段。"""
    doc = database["system_config"].find_one_and_update(
        {"_id": "collab_settings"},
        {"$setOnInsert": DEFAULT_COLLAB_SETTINGS},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    missing = {k: v for k, v in DEFAULT_COLLAB_SETTINGS.items() if k not in doc}
    if missing:
        database["system_config"].update_one(
            {"_id": "collab_settings"},
            {"$set": missing},
        )
        doc.update(missing)
    return doc


@router.get("/settings")
def get_settings(database=Depends(get_db), _=Depends(get_current_admin)):
    """获取协作功能设置。"""
    return _get_collab_settings(database)


@router.put("/settings")
async def update_settings(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """更新协作功能设置。"""
    allowed_keys = ("enabled", "max_collaborators", "same_class_only")
    upd = {k: body[k] for k in allowed_keys if k in body}
    if "enabled" in upd and not isinstance(upd["enabled"], bool):
        raise HTTPException(400, "enabled 必须为布尔值")
    if "same_class_only" in upd and not isinstance(upd["same_class_only"], bool):
        raise HTTPException(400, "same_class_only 必须为布尔值")
    if "max_collaborators" in upd:
        try:
            upd["max_collaborators"] = int(upd["max_collaborators"])
        except (TypeError, ValueError):
            raise HTTPException(400, "max_collaborators 必须为整数")
        if not 1 <= upd["max_collaborators"] <= 20:
            raise HTTPException(400, "max_collaborators 必须在 1 到 20 之间")

    terminated = 0
    if upd:
        # 先检查文档是否存在，避免 $set / $setOnInsert 路径冲突
        existing = database["system_config"].find_one({"_id": "collab_settings"})
        if existing:
            # 文档已存在：仅 $set 提供的字段
            database["system_config"].update_one(
                {"_id": "collab_settings"},
                {"$set": upd},
            )
        else:
            # 文档不存在：合并默认值后插入
            merged = {**DEFAULT_COLLAB_SETTINGS, **upd}
            database["system_config"].update_one(
                {"_id": "collab_settings"},
                {"$set": merged},
                upsert=True,
            )
        hub.invalidate_settings_cache()

    if upd.get("enabled") is False:
        sessions = hub.get_active_sessions()
        room_student_ids = {
            str(p.get("student_id", ""))
            for s in sessions
            for p in (s.get("participants") or [])
            if p.get("student_id")
        }
        for s in sessions:
            await hub.end_room(s["room_id"], "admin", "disabled")
        terminated = len(sessions)
        await hub.notify_collab_disabled(skip_message_student_ids=room_student_ids)

    return {"ok": True, "terminated": terminated}


@router.get("/sessions")
def get_active_sessions(database=Depends(get_db), _=Depends(get_current_admin)):
    """获取所有活跃协作会话。"""
    # 内存中的活跃会话
    active = hub.get_active_sessions()
    # MongoDB 中最近结束的会话（最近 50 条）
    recent = list(database["collab_sessions"].find(
        {"status": "ended"},
    ).sort("ended_at", -1).limit(50))
    for s in recent:
        s["id"] = str(s.pop("_id", ""))
        for k, v in s.items():
            if isinstance(v, datetime):
                # 终审修复（时区审查 P1）：ended_at 以 naive UTC（utcnow）存储
                # （collab_sessions 的 30 天 TTL 索引依赖），但接口输出约定为
                # "服务器本地时间"（与 created_at 等展示字段一致）——此前原样
                # 输出导致前端按浏览器本地解析时恒早 8 小时。先标记为 UTC 再转
                # 服务器本地时区、去 tzinfo 输出。
                if k == "ended_at":
                    v = v.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
                s[k] = v.isoformat()
    return {"active": active, "recent": recent}


@router.post("/terminate")
async def terminate_session(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """强制终止指定协作会话。"""
    room_id = body.get("room_id", "")
    if not room_id:
        raise HTTPException(400, "请提供 room_id")
    # 检查房间是否存在
    if room_id not in [s["room_id"] for s in hub.get_active_sessions()]:
        raise HTTPException(404, "协作会话不存在或已结束")
    await hub.admin_end_room(room_id)
    return {"ok": True}


@router.post("/terminate-all")
async def terminate_all_sessions(database=Depends(get_db), _=Depends(get_current_admin)):
    """强制终止所有活跃协作会话。"""
    sessions = hub.get_active_sessions()
    for s in sessions:
        await hub.admin_end_room(s["room_id"])
    return {"terminated": len(sessions)}


@router.post("/clear-history")
def clear_history(body: dict | None = None, database=Depends(get_db), _=Depends(get_current_admin)):
    """清除已结束的协作历史记录。可指定 before（ISO 日期字符串）只清除更早的记录。"""
    body = body or {}
    query = {"status": "ended"}
    before = body.get("before")
    if before:
        # 修复：日期解析失败时返回 400，绝不降级为"无过滤条件"（否则会误删全部已结束会话）
        try:
            before_dt = datetime.fromisoformat(str(before))
        except (ValueError, TypeError):
            raise HTTPException(400, "before 参数必须为 ISO 格式日期（如 2026-08-01 或 2026-08-01T10:00:00）")
        # 修复：collab_sessions.ended_at 以 naive UTC（utcnow）存储，fromisoformat
        # 解析出的时间可能是带时区的（+08:00 等）或按服务器本地时间解释的 naive
        # 值——直接与 UTC 存储比较会因 UTC+8 偏差少删/误删 8 小时。
        # 统一转换为与存储一致的 naive UTC：
        # 带时区 → 转 UTC 后去时区；naive → 按服务器本地时区解释（与前端"按服务器
        # 时间显示"约定一致）再转 UTC
        if before_dt.tzinfo is not None:
            before_dt = before_dt.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            before_dt = datetime.fromtimestamp(before_dt.timestamp(), tz=timezone.utc).replace(tzinfo=None)
        query["ended_at"] = {"$lt": before_dt}
    result = database["collab_sessions"].delete_many(query)
    return {"ok": True, "deleted": result.deleted_count}


@router.get("/online")
def get_online_status(database=Depends(get_db), _=Depends(get_current_admin)):
    """获取当前在线学生数。"""
    return {"online_count": hub.get_online_count()}


# ── Redis 缓存配置 ──

def _get_redis_settings(database) -> dict:
    """获取 Redis 设置，无则创建默认。"""
    doc = database["system_config"].find_one_and_update(
        {"_id": "redis_settings"},
        {"$setOnInsert": DEFAULT_REDIS_SETTINGS},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    missing = {k: v for k, v in DEFAULT_REDIS_SETTINGS.items() if k not in doc}
    if missing:
        database["system_config"].update_one(
            {"_id": "redis_settings"},
            {"$set": missing},
        )
        doc.update(missing)
    return doc


def _mask_redis_password(doc: dict) -> dict:
    """脱敏 Redis 设置：非空密码替换为掩码标记（不回传明文）。"""
    out = dict(doc)
    if out.get("password"):
        out["password"] = _PASSWORD_MASK
    return out


@router.get("/redis-settings")
def get_redis_settings(database=Depends(get_db), _=Depends(get_current_admin)):
    """获取 Redis 缓存配置（密码以掩码标记返回，不回传明文；附带当前生效后端类型）。"""
    doc = _mask_redis_password(_get_redis_settings(database))
    doc["backend"] = hub.current_backend_type()
    return doc


@router.put("/redis-settings")
async def update_redis_settings(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """更新 Redis 缓存配置并即时生效。"""
    # 修复：密码掩码约定——前端未修改密码时回传 "__set__"，保存时不得覆盖原值
    if body.get("password") == _PASSWORD_MASK:
        body = {k: v for k, v in body.items() if k != "password"}
    allowed_keys = ("enabled", "host", "port", "password", "db")
    upd = {}
    for k in allowed_keys:
        if k in body:
            v = body[k]
            if k == "enabled" and not isinstance(v, bool):
                raise HTTPException(400, f"{k} 必须为布尔值")
            if k == "port":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise HTTPException(400, "port 必须为整数")
                if not 1 <= v <= 65535:
                    raise HTTPException(400, "port 必须在 1 到 65535 之间")
            if k == "db":
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise HTTPException(400, "db 必须为整数")
                if not 0 <= v <= 15:
                    raise HTTPException(400, "db 必须在 0 到 15 之间")
            if k in ("host", "password") and not isinstance(v, str):
                raise HTTPException(400, f"{k} 必须为字符串")
            upd[k] = v

    env_persisted = True
    if upd:
        # 终审修复：async 端点内同步 pymongo 调用移入线程池，不阻塞事件循环
        await asyncio.to_thread(
            database["system_config"].update_one,
            {"_id": "redis_settings"},
            {"$set": upd},
            upsert=True,
        )
        # 同步更新环境变量和全局缓存实例
        from config import settings, update_env
        env_updates = {}
        if "enabled" in upd:
            settings.REDIS_ENABLED = 1 if upd["enabled"] else 0
            env_updates["REDIS_ENABLED"] = str(1 if upd["enabled"] else 0)
        if "host" in upd:
            settings.REDIS_HOST = upd["host"]
            env_updates["REDIS_HOST"] = upd["host"]
        if "port" in upd:
            settings.REDIS_PORT = upd["port"]
            env_updates["REDIS_PORT"] = str(upd["port"])
        if "password" in upd:
            settings.REDIS_PASSWORD = upd["password"]
            env_updates["REDIS_PASSWORD"] = upd["password"]
        if "db" in upd:
            settings.REDIS_DB = upd["db"]
            env_updates["REDIS_DB"] = str(upd["db"])
        env_persisted = True
        if env_updates:
            try:
                # 终审修复：.env 写盘（同步文件 IO）移入线程池
                await asyncio.to_thread(update_env, env_updates)
            except Exception as e:
                # 终审九批（P3）：.env 持久化失败不再静默吞掉——此时 DB 与内存
                # settings 已改，重启后回退到 .env 旧值且无任何告警
                logger.exception("Redis 配置写回 .env 失败: %s", e)
                env_persisted = False
        # 重建全局缓存（本地 → Redis 或 Redis → 本地）
        from cache import reload_caches
        # 终审修复：同步缓存重建移入线程池，不阻塞事件循环
        await asyncio.to_thread(reload_caches)

    # 修复：原实现只 reload_caches()，不重建 hub._backend——协作后端在首次
    # 访问时按旧配置构建且之后不再重建，启动后 Redis 开关改动不生效且无提示。
    # 现在重建协作状态后端（仅影响实际改动到后端的场景，详见 hub.reload_backend），
    # 并在响应中返回当前生效的后端类型供前端展示。
    if upd:
        backend_type = await hub.reload_backend(set(upd))
    else:
        backend_type = hub.current_backend_type()
    return {
        "ok": True,
        # 终审修复：同步 DB 读取移入线程池
        "settings": _mask_redis_password(await asyncio.to_thread(_get_redis_settings, database)),
        "backend": backend_type,
        # 终审九批（P3）：.env 持久化失败时置 False（DB/内存已生效但重启会回退），
        # 供前端提示"配置已保存，但 .env 写入失败，重启后将恢复旧值"
        "env_persisted": env_persisted,
    }


@router.post("/redis-test")
def test_redis_connection(body: dict, _=Depends(get_current_admin)):
    """测试 Redis 连接（不保存配置）。"""
    host = str(body.get("host", "127.0.0.1"))
    # 终审五批（P3）：host 长度/非空校验（admin-only 端点，低危，防御性补齐）
    if not host.strip() or len(host) > 255:
        raise HTTPException(400, "host 不能为空且长度不能超过 255")
    # 修复：非数字输入曾抛 ValueError 500（本应 400）
    try:
        port = int(body.get("port", 6379))
    except (TypeError, ValueError):
        raise HTTPException(400, "port 必须是数字")
    password = str(body.get("password", ""))
    try:
        db = int(body.get("db", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "db 必须是数字")

    if not 1 <= port <= 65535:
        raise HTTPException(400, "port 必须在 1 到 65535 之间")
    if not 0 <= db <= 15:
        raise HTTPException(400, "db 必须在 0 到 15 之间")

    try:
        import redis as _redis
        kwargs = dict(
            host=host, port=port, db=db,
            socket_connect_timeout=5, decode_responses=True,
        )
        if password:
            kwargs["password"] = password
        r = _redis.Redis(**kwargs)
        r.ping()
        info = r.info("server")
        return {
            "ok": True,
            "redis_version": info.get("redis_version", "unknown"),
            "uptime_days": info.get("uptime_in_days", 0),
            "used_memory_human": info.get("used_memory_human", "0"),
        }
    except Exception as e:
        # 终审修复（P2）：错误信息脱敏——异常文本常含 host/port/password 等
        # 连接细节（如 redis 的 AuthenticationError 提示、DNS 异常拼接），
        # 直接回显到前端为信息泄露面。细节仅写服务端日志，客户端返回通用提示。
        logger.warning("Redis 连接测试失败: host=%s port=%s db=%s error=%s",
                       host, port, db, e)
        raise HTTPException(400, "Redis 连接失败，请检查主机地址、端口、密码与网络连通性")
