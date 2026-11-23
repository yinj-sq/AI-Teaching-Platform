"""手动轮次考勤：同日多节课、时间区间导出、排序与显式清理。登录流水独立保留。"""
import io
from datetime import datetime, timedelta
from urllib.parse import quote

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from auth import get_current_admin
from database import get_db
from services import attendance as att
from services.excel_handler import _safe_cell_value

router = APIRouter(prefix="/admin/attendance", tags=["admin-attendance"])
_MAX_EXPORT_DAYS = 93
_MAX_EXPORT_ROWS = 200_000
_MAX_EXPORT_SESSIONS = 5000


def _parse_date(value, default=None):
    if not value:
        if default is not None:
            return default
        raise HTTPException(400, "缺少日期")
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d")
    except (ValueError, AttributeError):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")


def _parse_cid(value):
    if value in (None, ""):
        return None
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(400, "非法的班级或轮次 ID")


def _get_session(database, sid):
    oid = _parse_cid(sid)
    if oid is None:
        raise HTTPException(400, "缺少轮次 ID")
    doc = database[att.SESSIONS].find_one({"_id": oid})
    if not doc:
        raise HTTPException(404, "考勤轮次不存在或已清除")
    return doc


def _sort_args(sort_by, order):
    if sort_by not in ("ip", "hostname", "student_id") or order not in ("asc", "desc"):
        raise HTTPException(400, "排序字段应为 ip/hostname/student_id，方向应为 asc/desc")


def _time_range(start=None, end=None, date=None):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if date and (start or end):
        raise HTTPException(400, "date 与 start/end 不可同时使用")
    if date:
        start = end = date
    def parse(value, default, upper=False):
        if not value:
            return default
        try:
            dt = datetime.fromisoformat(value.strip())
            if dt.tzinfo is not None:
                raise ValueError
            return dt + timedelta(days=1) if upper and len(value.strip()) == 10 else dt
        except (ValueError, AttributeError):
            raise HTTPException(400, "时间格式应为 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM（服务器本地时间）")
    lo = parse(start, today)
    hi = parse(end, lo.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1), True)
    if hi <= lo:
        raise HTTPException(400, "结束时间必须晚于开始时间")
    if hi - lo > timedelta(days=_MAX_EXPORT_DAYS):
        raise HTTPException(400, f"查询/导出区间最长 {_MAX_EXPORT_DAYS} 天")
    return lo, hi


def _sessions_filter(class_id=None, start=None, end=None, date=None):
    lo, hi = _time_range(start, end, date)
    f = {"started_at": {"$gte": lo, "$lt": hi}}
    cid = _parse_cid(class_id)
    if cid:
        f["class_id"] = cid
    return f


@router.post("/sessions")
def start_attendance(body: dict, database=Depends(get_db), admin=Depends(get_current_admin)):
    cid = _parse_cid(body.get("class_id"))
    if cid is None:
        raise HTTPException(400, "请选择班级")
    duration = body.get("duration_minutes")
    if type(duration) is not int or not 1 <= duration <= att.MAX_DURATION_MINUTES:
        raise HTTPException(400, "考勤时长必须为 1–720 分钟的整数")
    note = body.get("note", "")
    if not isinstance(note, str) or len(note) > att.MAX_NOTE_LEN:
        raise HTTPException(400, "备注最多200字符")
    cls = database["classes"].find_one({"_id": cid})
    if not cls:
        raise HTTPException(404, "班级不存在")
    if not cls.get("is_active", True):
        raise HTTPException(403, "班级已停用")
    sess, closed, seeded = att.start_session(database, cls, duration, note.strip(), admin.get("username", ""))
    return {"session": att.session_out(sess), "closed_previous": closed, "seeded": seeded}


@router.get("/sessions")
def list_sessions(class_id: str | None = None, start: str | None = None, end: str | None = None,
                  date: str | None = None, active_only: bool = False,
                  page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                  database=Depends(get_db), _=Depends(get_current_admin)):
    if active_only:
        now = datetime.now()
        f = {"started_at": {"$lte": now}, "ends_at": {"$gt": now}, "ended_at": None}
        cid = _parse_cid(class_id)
        if cid:
            f["class_id"] = cid
    else:
        f = _sessions_filter(class_id, start, end, date)
    total = database[att.SESSIONS].count_documents(f)
    docs = list(database[att.SESSIONS].find(f).sort([("started_at", -1), ("_id", -1)])
                .skip((page - 1) * page_size).limit(page_size))
    students = {}
    for cid in {d["class_id"] for d in docs}:
        students[cid] = {str(s["_id"]) for s in att.class_students(database, cid)}
    records = {}
    for r in database[att.RECORDS].find({"session_id": {"$in": [str(d["_id"]) for d in docs]}},
                                      {"session_id": 1, "student_oid": 1}):
        records.setdefault(r["session_id"], set()).add(r["student_oid"])
    items = []
    for d in docs:
        out = att.session_out(d)
        roster = students[d["class_id"]]
        present = len(records.get(out["id"], set()) & roster)
        missing = len(roster) - present
        out.update(total_students=len(roster), present=present,
                   absent=0 if out["active"] else missing, pending=missing if out["active"] else 0)
        items.append(out)
    return {"total": total, "page": page, "page_size": page_size, "items": items}


# export 必须在动态 /sessions/{sid} 之前注册。
@router.get("/sessions/export")
def export_attendance(session_id: str | None = None, class_id: str | None = None,
                      start: str | None = None, end: str | None = None,
                      sort_by: str = "ip", order: str = "asc",
                      database=Depends(get_db), _=Depends(get_current_admin)):
    _sort_args(sort_by, order)
    if session_id:
        if class_id or start or end:
            raise HTTPException(400, "单轮次导出不能同时指定班级/时间范围")
        sessions = [_get_session(database, session_id)]
    else:
        if not class_id or not start or not end:
            raise HTTPException(400, "请选择班级和起止时间，或指定单个轮次")
        f = _sessions_filter(class_id, start, end)
        n = database[att.SESSIONS].count_documents(f)
        roster_size = database["students"].count_documents(
            {"class_id": _parse_cid(class_id), "is_placeholder": {"$ne": True}})
        if n > _MAX_EXPORT_SESSIONS or n * roster_size > _MAX_EXPORT_ROWS:
            raise HTTPException(400, "导出规模过大，请缩小班级或时间范围")
        sessions = list(database[att.SESSIONS].find(f).sort([("started_at", 1), ("_id", 1)]))
    if sum(database["students"].count_documents({"class_id": s["class_id"], "is_placeholder": {"$ne": True}})
           for s in sessions) > _MAX_EXPORT_ROWS:
        raise HTTPException(400, "导出规模过大，请缩小范围")
    wb = Workbook()
    ws = wb.active
    ws.title = "考勤明细"
    ws.append(["日期", "班级", "轮次开始", "时长(分钟)", "实际结束", "备注", "学号", "姓名", "状态",
               "首次到课", "最后在线", "到课来源", "IP", "机器名", "设备标识"])
    rounds = wb.create_sheet("轮次汇总")
    rounds.append(["日期", "班级", "轮次开始", "实际结束", "状态", "备注", "应到", "出勤", "未到", "缺勤"])
    summary = wb.create_sheet("学生汇总")
    summary.append(["班级", "学号", "姓名", "应到轮次(已结束)", "出勤轮次", "缺勤轮次", "缺勤轮次明细"])
    totals = {}
    now = datetime.now()
    red = PatternFill("solid", fgColor="FEE2E2")
    for sess in sessions:
        detail = att.session_details(database, sess, sort_by, order, now)
        so, counts = detail["session"], detail["summary"]
        rounds.append([_safe_cell_value(v) for v in (so["date"], so["class_name"], so["started_at"],
            so["effective_end"], "进行中" if so["active"] else "已结束", so["note"], counts["total"],
            counts["present"], counts["pending"], counts["absent"])])
        for r in detail["items"]:
            ws.append([_safe_cell_value(v) for v in (so["date"], so["class_name"], so["started_at"],
                so["duration_minutes"], so["effective_end"], so["note"], r["student_id"], r["name"], r["status"],
                r["first_seen_at"], r["last_seen_at"], r["source"], r["ip"], r["hostname"], r["device_id"])])
            if r["status"] == att.STATUS_ABSENT:
                for cell in ws[ws.max_row]:
                    cell.fill = red
            if not so["active"]:
                key = (so["class_id"], r["student_oid"])
                t = totals.setdefault(key, {"row": r, "total": 0, "present": 0, "missing": []})
                t["total"] += 1
                t["present"] += int(r["status"] == att.STATUS_PRESENT)
                if r["status"] == att.STATUS_ABSENT:
                    t["missing"].append(so["started_at"])
    for t in totals.values():
        r = t["row"]
        summary.append([_safe_cell_value(v) for v in (r["class_name"], r["student_id"], r["name"],
            t["total"], t["present"], t["total"] - t["present"], "、".join(t["missing"]))])
    for sheet in wb:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="4F46E5")
            cell.alignment = Alignment(horizontal="center")
        for i in range(1, sheet.max_column + 1):
            sheet.column_dimensions[get_column_letter(i)].width = 22
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote("轮次考勤.xlsx")})


@router.get("/sessions/{sid}")
def session_detail(sid: str, sort_by: str = "ip", order: str = "asc",
                   database=Depends(get_db), _=Depends(get_current_admin)):
    _sort_args(sort_by, order)
    return att.session_details(database, _get_session(database, sid), sort_by, order)


@router.post("/sessions/{sid}/end")
def end_attendance(sid: str, database=Depends(get_db), admin=Depends(get_current_admin)):
    doc = att.end_session(database, _get_session(database, sid), admin.get("username", ""))
    if not doc:
        raise HTTPException(404, "考勤轮次已清除")
    return {"ok": True, "session": att.session_out(doc)}


@router.delete("/sessions/{sid}")
def delete_attendance(sid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    doc = _get_session(database, sid)
    return att.delete_sessions(database, {"_id": doc["_id"]})


@router.post("/clear")
def clear_attendance(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    f = {}
    if body.get("before"):
        f["date"] = {"$lt": _parse_date(body["before"]).strftime("%Y-%m-%d")}
    cid = _parse_cid(body.get("class_id"))
    if cid:
        f["class_id"] = cid
    if not f and body.get("all") is not True:
        raise HTTPException(400, "请选择清除范围；清除全部须显式 all=true")
    if "logins" in body and type(body["logins"]) is not bool:
        raise HTTPException(400, "logins 必须为布尔值")
    result = att.delete_sessions(database, f)
    result["deleted_logins"] = database["login_records"].delete_many(f).deleted_count if body.get("logins") else 0
    return result


@router.get("/logins")
def login_records(date: str | None = None, class_id: str | None = None, keyword: str | None = None,
                  page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
                  database=Depends(get_db), _=Depends(get_current_admin)):
    f = {}
    if date:
        f["date"] = _parse_date(date).strftime("%Y-%m-%d")
    cid = _parse_cid(class_id)
    if cid:
        f["class_id"] = cid
    if keyword:
        import re
        kw = re.escape(keyword.strip()[:64])
        f["$or"] = [{k: {"$regex": kw, "$options": "i"}} for k in ("student_no", "name", "ip", "hostname")]
    total = database["login_records"].count_documents(f)
    cur = database["login_records"].find(f).sort("login_at", -1).skip((page - 1) * page_size).limit(page_size)
    items = [{"student_id": r.get("student_no", ""), "name": r.get("name", ""), "class_name": r.get("class_name", ""),
              "login_at": att.fmt_dt(r.get("login_at")), "ip": r.get("ip", ""), "hostname": r.get("hostname", ""),
              "user_agent": r.get("user_agent", "")} for r in cur]
    return {"total": total, "page": page, "page_size": page_size, "items": items}
