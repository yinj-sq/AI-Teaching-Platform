"""学生协作编程：协作状态查询。

说明：在线同学列表、邀请响应、退出/终止等交互已全部由 /ws/collab
WebSocket 消息承载（collab-start / collab-accept / collab-leave 等），
原 HTTP 端点（online-peers / invitations / respond / leave / end）为
早期实现的遗留死代码，前端从未调用，已于本次审计中清理。
"""
import threading
import time
from typing import Dict

from fastapi import APIRouter, Depends, HTTPException
from auth import get_current_student
from collab_hub import hub
from utils import make_signed_token

router = APIRouter(prefix="/student/collab", tags=["student-collab"])

# ── 滥用防护：WS 握手票签发限流（原端点无限流，脚本可循环取票轰炸）──
_WS_TICKET_MAX_PER_MINUTE = 10
_ws_ticket_times: Dict[str, list] = {}
_ws_ticket_lock = threading.Lock()


def _check_ws_ticket_rate(student_id: str) -> None:
    """WS 握手票签发限流：每学生每分钟最多 _WS_TICKET_MAX_PER_MINUTE 次。

    复用 proxy_common._check_daily_token_limit 的固定 _id 计数模式（_id 含
    学生+分钟 保证唯一、upsert 原子），不携带 minute_key 字段——避免与沙箱
    执行/代理限流的 (student_id, minute_key) 唯一索引冲突，互不干扰。
    超限抛 429；MongoDB 不可用时回退进程内滑动窗口（保底限流）。
    """
    try:
        from datetime import datetime, timedelta
        from database import get_db
        from utils import utcnow
        db = get_db()
        now_dt = datetime.now()
        minute_key = now_dt.strftime("%Y%m%d%H%M")
        expires_at = utcnow() + timedelta(minutes=2)
        doc = db["rate_limits"].find_one_and_update(
            {"_id": f"ws_ticket:{student_id}:{minute_key}"},
            {"$inc": {"count": 1},
             "$set": {"expires_at": expires_at},
             "$setOnInsert": {"student_id": student_id, "created_at": now_dt}},
            upsert=True,
            return_document=True,
        )
        if doc and doc.get("count", 1) > _WS_TICKET_MAX_PER_MINUTE:
            # 超限回滚占位（与代理限流"预占+回滚"同构）
            db["rate_limits"].update_one(
                {"_id": f"ws_ticket:{student_id}:{minute_key}"},
                {"$inc": {"count": -1}},
            )
            raise HTTPException(429, "操作过于频繁，请稍后再试")
        return
    except HTTPException:
        raise
    except Exception:
        pass  # MongoDB 不可用 → 回退进程内窗口保底
    # ── 进程内滑动窗口（兜底）──
    now = time.time()
    with _ws_ticket_lock:
        window = _ws_ticket_times.setdefault(student_id, [])
        window[:] = [ts for ts in window if now - ts < 60.0]
        if not window:
            # 终审修复（P2）：窗口清空后删除条目，惰性回收空闲键——
            # 原实现仅置空 list，Mongo 不可用的长运行期内存中每学生
            # 永久残留一个空列表（与 _student_sem 空闲回收同思路）
            _ws_ticket_times.pop(student_id, None)
            window = _ws_ticket_times.setdefault(student_id, [])
        if len(window) >= _WS_TICKET_MAX_PER_MINUTE:
            raise HTTPException(429, "操作过于频繁，请稍后再试")
        window.append(now)


def _check_collab_enabled(student_id: str) -> bool:
    """检查协作功能是否启用（委托给 hub 的缓存版本）。"""
    return hub._check_collab_enabled(student_id)


@router.get("/status")
def get_collab_status(s: dict = Depends(get_current_student)):
    """查询当前协作状态。"""
    if not _check_collab_enabled(s["id"]):
        return {"enabled": False, "in_collab": False, "room": None}
    room = hub.get_student_room(s["id"])
    if room:
        # 从后端获取参与者列表（而非 room.participant_names，CollabRoom 无此属性）
        participant_names = hub.backend.get_participant_names(room.room_id)
        return {
            "enabled": True,
            "in_collab": True,
            "room": {
                "room_id": room.room_id,
                "initiator_id": room.initiator_id,
                "initiator_name": room.initiator_name,
                "is_initiator": room.initiator_id == s["id"],
                "participants": [
                    {"student_id": sid, "name": name}
                    for sid, name in participant_names.items()
                ],
            },
        }
    return {"enabled": True, "in_collab": False, "room": None}


@router.post("/ws-ticket")
def get_ws_ticket(s: dict = Depends(get_current_student)):
    """签发 WebSocket 握手短效令牌（HMAC，60 秒，带 token_version）。

    修复 H4：登录 JWT 不再放入 /ws/collab 的 URL query（避免进入访问日志/
    浏览器历史/Referer）。前端先经此端点换取短效票，WebSocket 端点校验时
    与 JWT 走同一套 token_version 吊销检查。
    """
    if not _check_collab_enabled(s["id"]):
        raise HTTPException(403, "协作功能已关闭")
    # 修复：签发限流——防止脚本化循环取票轰炸（每学生每分钟最多 10 次）
    _check_ws_ticket_rate(s["id"])
    return {
        "token": make_signed_token("ws", {
            "sub": s["id"],
            "ver": int(s.get("token_version", 0) or 0),
            # V5.1 审查修复（P3）：票内携带当前会话 sid——/ws/collab 握手时与
            # 账号最新会话比对，堵住"他机登录挤下线后，60 秒内签发的旧票仍可
            # 建立 WS 长连（此后不再复查）"的单机登录缺口
            "sid": (s.get("session") or {}).get("session_id") or "",
            "e": int(time.time()) + 60,  # 60 秒过期
        }),
        "expires_in": 60,
    }


