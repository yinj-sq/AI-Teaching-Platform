"""轮次考勤：登录、心跳和开始时在线计入；状态按服务器时间推导，无每日自动缺勤。"""
from datetime import datetime, timedelta
import ipaddress
import logging
import re

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from services.login_session import session_active
from services.mongo_guard import mongo_guard

logger = logging.getLogger("attendance")
SESSIONS = "attendance_sessions"
RECORDS = "attendance_records"
MAX_DURATION_MINUTES = 720
MAX_NOTE_LEN = 200
SOURCE_LOGIN, SOURCE_HEARTBEAT, SOURCE_INITIAL = "login", "heartbeat", "initial"
SOURCE_LABELS = {SOURCE_LOGIN: "考勤期间登录", SOURCE_HEARTBEAT: "考勤期间在线", SOURCE_INITIAL: "开始时已在线"}
STATUS_PRESENT, STATUS_PENDING, STATUS_ABSENT = "出勤", "未到", "缺勤"


def normalize_oid(value):
    try:
        return value if isinstance(value, ObjectId) else ObjectId(str(value))
    except (InvalidId, ValueError, TypeError):
        return None


def effective_end(session):
    end = session.get("ends_at")
    manual = session.get("ended_at")
    if isinstance(manual, datetime) and isinstance(end, datetime):
        return min(end, manual)
    return end


def active_window(session, now=None):
    if not session:
        return False
    start, end = session.get("started_at"), effective_end(session)
    return (isinstance(start, datetime) and isinstance(end, datetime)
            and start <= (now or datetime.now()) < end)


def get_active_session(database, class_id, now=None):
    sess = database[SESSIONS].find_one({"class_id": normalize_oid(class_id)},
                                     sort=[("started_at", DESCENDING), ("_id", DESCENDING)])
    return sess if active_window(sess, now) else None


def _mark(database, session, student, source, now, ip="", device_id="", hostname=""):
    # 调用方持有班级锁并重新读取轮次，防止清除/结束后旧心跳复活记录。
    sid = str(student.get("id") or student.get("_id"))
    query = {"session_id": str(session["_id"]), "student_oid": sid}
    fields = {"last_seen_at": now, "ip": ip or "", "device_id": device_id or "",
              "login_session_id": (student.get("session") or {}).get("session_id", "")}
    if hostname:
        fields["hostname"] = hostname[:64]
    else:
        prior = database[RECORDS].find_one(query, {"ip": 1, "device_id": 1})
        if not prior or prior.get("ip") != ip or prior.get("device_id") != device_id:
            fields["hostname"] = ""  # 换机后不能沿用旧机器名；同机保留已异步补齐的值。
    update = {
        "$setOnInsert": {**query, "class_id": session["class_id"], "date": session["date"],
                         "student_no": student.get("student_id", ""), "name": student.get("name", ""),
                         "first_seen_at": now, "source": source},
        "$set": fields,
    }
    try:
        result = database[RECORDS].update_one(query, update, upsert=True)
        return result.upserted_id is not None
    except DuplicateKeyError:
        database[RECORDS].update_one(query, {"$max": {"last_seen_at": now}})
        return False


def touch_attendance(database, student, class_id, ip="", device_id="", source=SOURCE_HEARTBEAT, hostname=""):
    try:
        cid = normalize_oid(class_id)
        # 无轮次只做索引点查；有轮次时锁内复核，不能依赖锁外的旧状态。
        if cid is None or not get_active_session(database, cid):
            return
        with mongo_guard(database, "attendance:" + str(cid)):
            now = datetime.now()
            sess = get_active_session(database, cid, now)
            if sess:
                _mark(database, sess, student, source, now, ip, device_id, hostname)
    except Exception:
        logger.warning("考勤计入失败（不影响登录/心跳）", exc_info=True)


def class_students(database, class_oid):
    return list(database["students"].find(
        {"class_id": class_oid, "is_placeholder": {"$ne": True}},
        {"student_id": 1, "name": 1, "class_id": 1, "session": 1, "is_active": 1},
    ).sort([("student_id", ASCENDING)]))


def start_session(database, class_obj, duration_minutes, note="", created_by=""):
    cid = class_obj["_id"]
    with mongo_guard(database, "attendance:" + str(cid)):
        now = datetime.now()
        # 串行化同班开始操作；“先插入再互相关闭”会让并发的两个轮次都被关闭。
        closed = database[SESSIONS].update_many(
            {"class_id": cid, "ended_at": None, "ends_at": {"$gt": now}},
            {"$set": {"ended_at": now, "ended_by": "auto:新轮次开始"}},
        ).modified_count
        doc = {"class_id": cid, "class_name": class_obj.get("class_name", ""),
               "date": now.strftime("%Y-%m-%d"), "started_at": now,
               "duration_minutes": duration_minutes, "ends_at": now + timedelta(minutes=duration_minutes),
               "ended_at": None, "ended_by": "", "created_by": created_by,
               "note": note, "created_at": now}
        doc["_id"] = database[SESSIONS].insert_one(doc).inserted_id
        seeded = 0
        for s in class_students(database, cid):
            live = s.get("session") or {}
            if s.get("is_active", True) and session_active(live):
                seeded += int(_mark(database, doc, s, SOURCE_INITIAL, now,
                                    live.get("ip", ""), live.get("device_id", ""), live.get("hostname", "")))
        return doc, closed, seeded


def end_session(database, session, ended_by=""):
    with mongo_guard(database, "attendance:" + str(session["class_id"])):
        current = database[SESSIONS].find_one({"_id": session["_id"]})
        if current and active_window(current):
            current["ended_at"] = datetime.now()
            current["ended_by"] = ended_by
            database[SESSIONS].update_one({"_id": current["_id"]},
                {"$set": {"ended_at": current["ended_at"], "ended_by": ended_by}})
        return current


def delete_sessions(database, query):
    # 精确按选中的轮次 ID 清理；不依据登录流水重建考勤。
    selected = list(database[SESSIONS].find(query, {"class_id": 1}))
    groups = {}
    for row in selected:
        groups.setdefault(row["class_id"], []).append(row["_id"])
    deleted_sessions = deleted_records = 0
    for cid, ids in groups.items():
        with mongo_guard(database, "attendance:" + str(cid)):
            deleted_sessions += database[SESSIONS].delete_many({"_id": {"$in": ids}}).deleted_count
            deleted_records += database[RECORDS].delete_many({"session_id": {"$in": [str(i) for i in ids]}}).deleted_count
    return {"deleted_sessions": deleted_sessions, "deleted_records": deleted_records}


def student_status(has_record, is_active):
    return STATUS_PRESENT if has_record else (STATUS_PENDING if is_active else STATUS_ABSENT)


def fmt_dt(value, fmt="%Y-%m-%d %H:%M:%S"):
    return value.strftime(fmt) if isinstance(value, datetime) else ""


def session_out(session, now=None):
    now = now or datetime.now()
    return {"id": str(session["_id"]), "class_id": str(session["class_id"]),
            "class_name": session.get("class_name", ""), "date": session["date"],
            "started_at": fmt_dt(session["started_at"]), "ends_at": fmt_dt(session["ends_at"]),
            "ended_at": fmt_dt(session.get("ended_at")), "effective_end": fmt_dt(effective_end(session)),
            "duration_minutes": session["duration_minutes"], "active": active_window(session, now),
            "remaining_seconds": max(0, int((effective_end(session) - now).total_seconds())),
            "note": session.get("note", ""), "created_by": session.get("created_by", "")}


def ip_sort_key(value):
    try:
        addr = ipaddress.ip_address((value or "").strip().split("%")[0])
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return addr.version, int(addr)
    except ValueError:
        return None


def hostname_sort_key(value):
    # 机器名自然排序：PC-2 在 PC-10 前；不区分英文大小写。
    return tuple((1, int(p)) if p.isdigit() else (0, p.casefold())
                 for p in re.split(r"(\d+)", (value or "").strip()))


def sort_rows(rows, sort_by="ip", order="asc"):
    if sort_by not in ("ip", "hostname", "student_id") or order not in ("asc", "desc"):
        raise ValueError("不支持的排序字段或方向")
    rows = sorted(rows, key=lambda r: (r.get("student_id", ""), r.get("student_oid", "")))
    key = ip_sort_key if sort_by == "ip" else (hostname_sort_key if sort_by == "hostname" else str)
    valued, empty = [], []
    for row in rows:
        value = row.get(sort_by, "")
        (valued if value and key(value) is not None else empty).append(row)
    return sorted(valued, key=lambda r: key(r[sort_by]), reverse=order == "desc") + empty


def session_details(database, session, sort_by="ip", order="asc", now=None):
    now = now or datetime.now()
    records = {r["student_oid"]: r for r in database[RECORDS].find({"session_id": str(session["_id"])})}
    active = active_window(session, now)
    rows = []
    for s in class_students(database, session["class_id"]):
        record = records.get(str(s["_id"]))
        r = record or {}
        rows.append({"student_oid": str(s["_id"]), "student_id": s.get("student_id", ""),
                     "name": s.get("name", ""), "class_name": session.get("class_name", ""),
                     "status": student_status(record is not None, active),
                     "first_seen_at": fmt_dt(r.get("first_seen_at")), "last_seen_at": fmt_dt(r.get("last_seen_at")),
                     "source": SOURCE_LABELS.get(r.get("source"), ""), "ip": r.get("ip", ""),
                     "hostname": r.get("hostname", ""), "device_id": r.get("device_id", ""),
                     "online": session_active(s.get("session"))})
    present = sum(r["status"] == STATUS_PRESENT for r in rows)
    missing = len(rows) - present
    return {"session": session_out(session, now), "items": sort_rows(rows, sort_by, order),
            "summary": {"total": len(rows), "present": present,
                        "absent": missing if not active else 0, "pending": missing if active else 0}}
