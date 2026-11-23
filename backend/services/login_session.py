"""学生登录会话与考勤记录（V5.1）。

- 单机登录：students.session 记录当前会话（session_id / 设备 / IP / 心跳），
  另一台机器在会话活跃期内登录会被拒绝；会话 SESSION_IDLE_MINUTES 分钟无心跳
  视为离线（学生直接关机不退出也不会被长期锁死）。JWT 携带 sid，会话被替换或
  被老师重置后旧令牌立即失效。
- 登录记录：login_records 集合常态保存每次登录（日期/时间/IP/机器名/设备），
  不设 TTL，由管理端「考勤记录 → 清除」按需删除。
- 机器名：浏览器无法直接读取计算机名，服务端对客户端 IP 做反向解析
  （局域网 DNS / NetBIOS / hosts）。解析在后台线程执行、带超时，不拖慢登录。
"""
import logging
import re
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from config import settings

logger = logging.getLogger("login_session")

_HOSTNAME_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hostname")
_HOSTNAME_CACHE: dict[str, tuple[float, str]] = {}
_HOSTNAME_TTL = 600.0


def idle_seconds() -> int:
    try:
        return max(1, int(getattr(settings, "SESSION_IDLE_MINUTES", 10) or 10)) * 60
    except (TypeError, ValueError):
        return 600


def single_device_enabled() -> bool:
    return str(getattr(settings, "SINGLE_DEVICE_LOGIN", 1)).strip() not in ("0", "false", "False", "")


def one_student_per_device_enabled(database=None) -> bool:
    """后台配置读共享数据库，避免只更新某个 worker 的 settings。"""
    value = getattr(settings, "ONE_STUDENT_PER_DEVICE", 1)
    if database is not None:
        doc = database["system_config"].find_one({"_id": "login_policy"}) or {}
        value = doc.get("one_student_per_device", value)
    return str(value).strip().lower() not in ("0", "false", "")


def find_other_account_on_device(database, device_id: str, exclude_oid) -> dict | None:
    """该设备上是否有**其他**学生的活跃会话；有则返回那名学生（否则 None）。

    只认 device_id，不看 IP：教室 WiFi / NAT 下整班共用一个出口 IP，按 IP 判定
    会把同班同学全部误判成"同一台机器"。device_id 缺失时调用方应跳过检查
    （宁可漏拦，不可误伤）。

    依赖 students 的 session.device_id 稀疏索引点查；活跃性仍用 session_active
    在 Python 侧判断，所以学生退出、老师重置、心跳超时后占用都会自动释放。
    """
    if not device_id:
        return None
    return database["students"].find_one(
        {"session.device_id": device_id, "_id": {"$ne": exclude_oid},
         "session.last_seen_ts": {"$gt": time.time() - idle_seconds()},
         "session.session_id": {"$exists": True}, "is_active": {"$ne": False}},
        {"name": 1, "student_id": 1, "session": 1},
    )


def sanitize_device_id(raw) -> str:
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    return raw if re.fullmatch(r"[A-Za-z0-9\-_]{8,64}", raw) else ""


def session_active(sess: dict | None, now: float | None = None) -> bool:
    if not sess or not sess.get("session_id"):
        return False
    now = now or time.time()
    try:
        return now - float(sess.get("last_seen_ts") or 0) < idle_seconds()
    except (TypeError, ValueError):
        return False


def same_machine(sess: dict, device_id: str, ip: str) -> bool:
    """同一台机器判定：双方都有设备标识时按设备标识，否则按 IP。"""
    if device_id and sess.get("device_id"):
        return device_id == sess.get("device_id")
    return bool(ip) and ip == sess.get("ip")


def _lookup_hostname(ip: str) -> str:
    if not ip or ip in ("unknown", "testclient"):
        return ""
    cached = _HOSTNAME_CACHE.get(ip)
    if cached and time.time() - cached[0] < _HOSTNAME_TTL:
        return cached[1]
    name = ""
    try:
        import ipaddress
        addr = ipaddress.ip_address(ip.split("%")[0])
        if addr.is_loopback:
            name = socket.gethostname()
        else:
            name = socket.gethostbyaddr(ip)[0]
    except Exception:
        name = ""
    if name:
        name = name.split(".")[0] if not re.fullmatch(r"[\d.]+", name) else name
        name = name[:64]
    if len(_HOSTNAME_CACHE) > 4096:
        _HOSTNAME_CACHE.clear()
    _HOSTNAME_CACHE[ip] = (time.time(), name)
    return name


def _fill_hostname_async(database, record_id, student_oid, session_id: str, ip: str) -> None:
    def _job():
        name = _lookup_hostname(ip)
        if not name:
            return
        try:
            database["login_records"].update_one({"_id": record_id}, {"$set": {"hostname": name}})
            database["students"].update_one(
                {"_id": student_oid, "session.session_id": session_id},
                {"$set": {"session.hostname": name}})
            # 只补已有考勤记录的空机器名，不 upsert，清除后不会重建记录。
            database["attendance_records"].update_many(
                {"student_oid": str(student_oid), "ip": ip, "login_session_id": session_id,
                 "hostname": {"$in": ["", None]}},
                {"$set": {"hostname": name}})
        except Exception:
            logger.debug("机器名回填失败", exc_info=True)

    if str(getattr(settings, "LOGIN_HOSTNAME_LOOKUP", 1)).strip() in ("0", "false", "False"):
        return
    cached = _HOSTNAME_CACHE.get(ip)
    if cached and time.time() - cached[0] < _HOSTNAME_TTL:
        _job()
        return
    try:
        _HOSTNAME_EXECUTOR.submit(_job)
    except RuntimeError:
        pass  # 解释器关闭期间


def open_session(database, student: dict, class_obj: dict | None, ip: str,
                 device_id: str, user_agent: str) -> str:
    """登录成功：写入新会话与登录记录，返回 session_id。"""
    now_local = datetime.now()
    now_ts = time.time()
    session_id = uuid.uuid4().hex
    cached = _HOSTNAME_CACHE.get(ip)
    hostname = cached[1] if cached and now_ts - cached[0] < _HOSTNAME_TTL else ""
    session = {
        "session_id": session_id,
        "device_id": device_id,
        "ip": ip,
        "hostname": hostname,
        "user_agent": (user_agent or "")[:200],
        "login_at": now_local,
        "last_seen_ts": now_ts,
    }
    database["students"].update_one({"_id": student["_id"]}, {"$set": {"session": session}})
    rec = {
        "student_oid": str(student["_id"]),
        "student_no": student.get("student_id", ""),
        "name": student.get("name", ""),
        "class_id": student.get("class_id"),
        "class_name": (class_obj or {}).get("class_name", ""),
        "ip": ip,
        "hostname": hostname,
        "device_id": device_id,
        "user_agent": (user_agent or "")[:200],
        "login_at": now_local,
        "date": now_local.strftime("%Y-%m-%d"),
    }
    try:
        res = database["login_records"].insert_one(rec)
        if not hostname:
            _fill_hostname_async(database, res.inserted_id, student["_id"], session_id, ip)
    except Exception:
        logger.exception("登录记录写入失败: student=%s", student.get("student_id"))
    return session_id


def conflict_message(sess: dict) -> str:
    where = sess.get("ip") or "未知 IP"
    if sess.get("hostname"):
        where += f"，机器名 {sess['hostname']}"
    at = sess.get("login_at")
    at_s = at.strftime("%H:%M") if isinstance(at, datetime) else ""
    return (f"该账号已在其他机器登录（{where}{'，' + at_s + ' 登录' if at_s else ''}）。"
            f"请先在原机器点击「退出」，或请老师在「学生与邀请码」中重置登录状态后再登录。")
