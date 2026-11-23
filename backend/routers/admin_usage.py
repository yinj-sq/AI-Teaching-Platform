"""管理员用量审计与对话记录管理。"""
import logging
import os
import re
import tempfile
from datetime import datetime, timedelta
from urllib.parse import quote
from fastapi import APIRouter, Body, Depends, Query, HTTPException
from fastapi.responses import Response, FileResponse
# 终审十一批（P0）：必须用 starlette 的单任务 BackgroundTask，不是 FastAPI 的
# BackgroundTasks 容器——后者构造签名为 (tasks: Sequence[BackgroundTask] | None)，
# 传 (func, arg) 抛 TypeError，使本模块「导出对话记录」端点必然 500 且临时
# xlsx 残留磁盘（与 admin_assignments_export.py 的写法对齐）。
from starlette.background import BackgroundTask
from bson import ObjectId
from bson.errors import InvalidId
from database import get_db
from models import to_dict
from auth import get_current_admin
from cache import TTLCache
from services.excel_handler import export_usage, export_conversations

router = APIRouter(prefix="/admin/usage", tags=["admin-usage"])
logger = logging.getLogger("admin_usage")


def _cleanup_conv_tmp(path: str) -> None:
    """删除对话导出临时文件（FileResponse BackgroundTask 与异常路径共用）。"""
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        logger.warning("对话导出临时文件清理失败: %s", path)

# 仪表盘聚合缓存（60s TTL）：overview 含十余次全集合聚合，所有管理员共享热点，
# 无缓存时 usage_logs 到数万条后每次打开统计页秒级延迟
_overview_cache = TTLCache(ttl=60, name="usage_overview")
# 用量明细页短 TTL 缓存（10s，按筛选参数键，maxsize 限制防无限增长）：
# 翻页/切换筛选时 count+find+aggregate 三连查在数万条日志后耗时明显，
# 管理员高频操作的共享热点做短缓存。
# 注意（审查 P2 记录）：overview 缓存写操作不主动失效，新数据最长滞后
# 60s——管理端展示可接受；如需实时准确可重启或等待 TTL 自然过期
_statistics_cache = TTLCache(ttl=10, name="usage_statistics", maxsize=200)


def _sandbox_isolation_status() -> str:
    """沙箱隔离状态（懒导入 utils_sandbox——模块初始化含 win32 API 探测，勿顶层导入）。"""
    try:
        from utils_sandbox import sandbox_isolation_status as _sis
        return _sis()
    except Exception:
        return "unknown"


def _parse_date(value, label: str) -> datetime:
    """解析 ISO 日期参数；非法输入返回 400（修复：原 fromisoformat 未捕获异常导致 500）。"""
    try:
        return datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        raise HTTPException(400, f"{label} 参数必须为 ISO 格式日期（如 2026-08-01 或 2026-08-01T10:00:00）")


@router.get("/overview")
def overview(database=Depends(get_db), _=Depends(get_current_admin)):
    # 60s TTL 缓存：仪表盘聚合开销大且实时性要求低，避免每次打开都全集合扫描
    cached = _overview_cache.get("overview")
    if cached is not None:
        return cached
    total_classes = database["classes"].count_documents({})
    total_students = database["students"].count_documents({})
    active_students = database["students"].count_documents({"is_active": True})
    
    usage_logs = database["usage_logs"]
    total_tokens = next(usage_logs.aggregate([{"$group": {"_id": None, "total": {"$sum": "$total_tokens"}}}]), None)
    total_tokens = total_tokens["total"] if total_tokens else 0
    
    total_cost_agg = next(usage_logs.aggregate([{"$group": {"_id": None, "total": {"$sum": "$cost"}}}]), None)
    total_cost = total_cost_agg["total"] if total_cost_agg else 0.0
    
    total_requests = usage_logs.count_documents({})
    
    today = datetime.now().date()
    days = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        d_next = d + timedelta(days=1)
        agg = usage_logs.aggregate([
            {"$match": {"created_at": {"$gte": datetime.combine(d, datetime.min.time()), "$lt": datetime.combine(d_next, datetime.min.time())}}},
            {"$group": {"_id": None, "total": {"$sum": "$total_tokens"}}}
        ])
        result = next(agg, None)
        days.append({"date": d.isoformat(), "tokens": int(result["total"]) if result else 0})
    
    top_students_agg = usage_logs.aggregate([
        {"$group": {"_id": "$student_id", "tokens": {"$sum": "$total_tokens"}}},
        {"$sort": {"tokens": -1}},
        {"$limit": 10}
    ])
    top_students = []
    for item in top_students_agg:
        sid = item["_id"]
        # 兼容 student_id 为字符串/ObjectId 两种情况
        if isinstance(sid, str) and len(sid) == 24:
            try:
                sid = ObjectId(sid)
            except Exception:
                pass
        student = database["students"].find_one({"_id": sid})
        top_students.append({
            "name": student.get("name", "") if student else "",
            "student_id": student.get("student_id", "") if student else "",
            "tokens": int(item["tokens"])
        })
    
    top_models_agg = usage_logs.aggregate([
        {"$group": {"_id": "$model_name", "tokens": {"$sum": "$total_tokens"}}},
        {"$sort": {"tokens": -1}},
        {"$limit": 10}
    ])
    top_models = [{"model": item["_id"] or "", "tokens": int(item["tokens"])} for item in top_models_agg]

    result = {
        "total_classes": total_classes,
        "total_students": total_students,
        "active_students": active_students,
        "total_tokens": int(total_tokens),
        "total_cost": round(total_cost, 4),
        "total_requests": total_requests,
        "trend_7d": days,
        "top_students": top_students,
        "top_models": top_models,
        # V5.0（P1-3）：沙箱 OS 级隔离状态暴露给管理端——进程内降级态（无 OS
        # 隔离，函数内省可绕过）此前仅日志，概览页显著告警（详见
        # utils_sandbox.sandbox_isolation_status 注释）
        "sandbox_isolation": _sandbox_isolation_status(),
    }
    _overview_cache.set("overview", result)
    return result


@router.get("/statistics")
def statistics(
    class_id: str | None = None,
    student_id: str | None = None,
    model: str | None = None,
    start: str | None = None,
    end: str | None = None,
    # MED-4 修复：page_size 加上限校验
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(50, ge=1, le=200, description="每页条数（最大 200）"),
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    match_filter = {}
    if class_id:
        match_filter["class_id"] = class_id
    if student_id:
        match_filter["student_id"] = student_id
    if model:
        match_filter["model_name"] = model
    if start:
        match_filter.setdefault("created_at", {})["$gte"] = _parse_date(start, "start")
    if end:
        match_filter.setdefault("created_at", {})["$lte"] = _parse_date(end, "end")

    # 终审修复（性能）：按筛选参数键做 10s 短缓存——翻页/切换筛选的重复查询
    # 直接命中（count+find+aggregate 三连查在大集合下耗时明显）
    _cache_key = f"{class_id}|{student_id}|{model}|{start}|{end}|{page}|{page_size}"
    _cached = _statistics_cache.get(_cache_key)
    if _cached is not None:
        return _cached

    total = database["usage_logs"].count_documents(match_filter)
    
    logs_cursor = database["usage_logs"].find(match_filter).sort("created_at", -1).skip((page - 1) * page_size).limit(page_size)
    items = []
    for log in logs_cursor:
        log_dict = to_dict(log)
        items.append({
            "id": log_dict.get("id", ""),
            "created_at": log_dict.get("created_at"),
            "model_name": log_dict.get("model_name", ""),
            "prompt_tokens": log_dict.get("prompt_tokens", 0),
            "completion_tokens": log_dict.get("completion_tokens", 0),
            "total_tokens": log_dict.get("total_tokens", 0),
            "cost": log_dict.get("cost", 0.0),
            "name": log_dict.get("student_name", ""),
            "student_id": log_dict.get("student_id", ""),
            "class_name": log_dict.get("class_name", ""),
            "client_ip": log_dict.get("client_ip", ""),
        })
    
    sums_agg = database["usage_logs"].aggregate([
        {"$match": match_filter},
        {"$group": {
            "_id": None,
            "sum_prompt": {"$sum": "$prompt_tokens"},
            "sum_completion": {"$sum": "$completion_tokens"},
            "sum_total": {"$sum": "$total_tokens"},
            "sum_cost": {"$sum": "$cost"}
        }}
    ])
    sums = next(sums_agg, None)

    _result = {
        "total": total,
        "items": items,
        "sum_prompt": int(sums["sum_prompt"]) if sums else 0,
        "sum_completion": int(sums["sum_completion"]) if sums else 0,
        "sum_total": int(sums["sum_total"]) if sums else 0,
        "sum_cost": float(sums["sum_cost"]) if sums else 0.0,
    }
    _statistics_cache.set(_cache_key, _result)
    return _result


@router.get("/by-class")
def by_class(database=Depends(get_db), _=Depends(get_current_admin)):
    pipeline = [
        {"$group": {
            "_id": "$class_id",
            "class_name": {"$first": "$class_name"},
            "total_tokens": {"$sum": "$total_tokens"},
            "total_cost": {"$sum": "$cost"},
            "request_count": {"$sum": 1}
        }},
        {"$sort": {"total_tokens": -1}}
    ]
    
    results = list(database["usage_logs"].aggregate(pipeline))
    return [{
        "class_id": item["_id"],
        "class_name": item.get("class_name", ""),
        "total_tokens": int(item["total_tokens"]),
        "total_cost": round(item["total_cost"], 4),
        "request_count": int(item["request_count"])
    } for item in results]


@router.get("/export")
def export_usage_data(
    class_id: str | None = None,
    student_id: str | None = None,
    model: str | None = None,
    start: str | None = None,
    end: str | None = None,
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """导出用量记录为 Excel。"""
    match_filter = {}
    if class_id:
        match_filter["class_id"] = class_id
    if student_id:
        match_filter["student_id"] = student_id
    if model:
        match_filter["model_name"] = model
    if start:
        match_filter.setdefault("created_at", {})["$gte"] = _parse_date(start, "start")
    if end:
        match_filter.setdefault("created_at", {})["$lte"] = _parse_date(end, "end")
    
    # 修复：导出行数上限（数据量大时 Excel 体积与内存失控，截断并提示）
    MAX_EXPORT_ROWS = 10000
    total_logs = database["usage_logs"].count_documents(match_filter)
    logs = list(database["usage_logs"].find(match_filter).sort("created_at", -1).limit(MAX_EXPORT_ROWS))
    # 批量加载学生和班级信息（消除 N+1）
    _raw_sids = {log.get("student_id") for log in logs if log.get("student_id") and not log.get("student_name")}
    _raw_cids = {log.get("class_id") for log in logs if log.get("class_id") and not log.get("class_name")}
    # 转换为 ObjectId（usage_logs 中存的是字符串）
    _obj_sids = []
    for sid in _raw_sids:
        try:
            if isinstance(sid, str) and len(sid) == 24:
                _obj_sids.append(ObjectId(sid))
            else:
                _obj_sids.append(sid)
        except Exception:
            _obj_sids.append(sid)
    _obj_cids = []
    for cid in _raw_cids:
        try:
            if isinstance(cid, str) and len(cid) == 24:
                _obj_cids.append(ObjectId(cid))
            else:
                _obj_cids.append(cid)
        except Exception:
            _obj_cids.append(cid)
    student_map, class_map = {}, {}
    if _obj_sids:
        for s in database["students"].find({"_id": {"$in": _obj_sids}}):
            student_map[str(s["_id"])] = s
    if _obj_cids:
        for c in database["classes"].find({"_id": {"$in": _obj_cids}}):
            class_map[str(c["_id"])] = c.get("class_name", "")
    rows = []
    for log in logs:
        log_dict = to_dict(log)
        sid = log_dict.get("student_id")
        cid = log_dict.get("class_id")
        student = student_map.get(sid)
        rows.append({
            "created_at": log_dict.get("created_at"),
            "class_name": log_dict.get("class_name", "") or class_map.get(cid, ""),
            "student_id": student.get("student_id", "") if student else log_dict.get("student_id", ""),
            "name": log_dict.get("student_name", "") or (student.get("name", "") if student else ""),
            "model_name": log_dict.get("model_name", ""),
            "prompt_tokens": log_dict.get("prompt_tokens", 0),
            "completion_tokens": log_dict.get("completion_tokens", 0),
            "total_tokens": log_dict.get("total_tokens", 0),
            "cost": log_dict.get("cost", 0.0),
        })
    # 截断提示行（放在"姓名"列，直观可见）
    if total_logs > len(rows):
        rows.append({"name": f"（数据超过导出上限，仅导出前 {len(rows)} 条，共 {total_logs} 条，请缩小筛选范围）"})

    excel_data, filename = export_usage(rows)
    return Response(
        excel_data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    )


@router.get("/conversations")
def get_conversations(
    class_id: str | None = None,
    student_id: str | None = None,
    student_name: str | None = None,
    client_ip: str | None = None,
    start: str | None = None,
    end: str | None = None,
    # MED-4 修复：page_size 加上限校验
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(50, ge=1, le=200, description="每页条数（最大 200）"),
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """获取对话记录列表。"""
    match_filter = {}
    if class_id:
        match_filter["class_id"] = class_id
    if student_id:
        match_filter["student_id"] = student_id
    if student_name:
        # MED-2 修复：正则元字符转义 + 限制长度
        match_filter["student_name"] = {"$regex": re.escape(student_name.strip()[:64]), "$options": "i"}
    if client_ip:
        match_filter["client_ip"] = client_ip
    if start:
        match_filter.setdefault("created_at", {})["$gte"] = _parse_date(start, "start")
    if end:
        match_filter.setdefault("created_at", {})["$lte"] = _parse_date(end, "end")
    
    total = database["conversation_logs"].count_documents(match_filter)

    # 修复：列表查询不再整段拉回 messages（单条对话内容可达 MB 级，拖慢分页与
    # 内存占用）——用聚合在服务端计算 message_count（$size）并投影排除 messages，
    # 传输到客户端的只有元数据。
    logs_cursor = database["conversation_logs"].aggregate([
        {"$match": match_filter},
        {"$sort": {"created_at": -1}},
        {"$skip": (page - 1) * page_size},
        {"$limit": page_size},
        {"$project": {
            "student_id": 1, "student_name": 1, "class_id": 1, "class_name": 1,
            "client_ip": 1, "model_name": 1, "created_at": 1,
            # 失败留痕记录（status=error，见 proxy_common._log_usage_and_conversation）
            "status": 1, "error_info": 1,
            "message_count": {"$size": {"$ifNull": ["$messages", []]}},
        }},
    ])
    items = []
    for log in logs_cursor:
        items.append({
            "id": str(log.get("_id", "")),
            "created_at": log.get("created_at"),
            "student_id": log.get("student_id", ""),
            "student_name": log.get("student_name", ""),
            "class_id": log.get("class_id", 0),
            "class_name": log.get("class_name", ""),
            "client_ip": log.get("client_ip", ""),
            "model_name": log.get("model_name", ""),
            "message_count": log.get("message_count", 0),
            "status": log.get("status", "ok"),
            "error_info": log.get("error_info", ""),
        })

    return {"total": total, "items": items}


@router.get("/conversations/export")
def export_conversation_data(
    class_id: str | None = None,
    student_id: str | None = None,
    student_name: str | None = None,
    client_ip: str | None = None,
    start: str | None = None,
    end: str | None = None,
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """导出对话记录为 Excel。"""
    match_filter = {}
    if class_id:
        match_filter["class_id"] = class_id
    if student_id:
        match_filter["student_id"] = student_id
    if student_name:
        # MED-2 修复：正则元字符转义 + 限制长度
        match_filter["student_name"] = {"$regex": re.escape(student_name.strip()[:64]), "$options": "i"}
    if client_ip:
        match_filter["client_ip"] = client_ip
    if start:
        match_filter.setdefault("created_at", {})["$gte"] = _parse_date(start, "start")
    if end:
        match_filter.setdefault("created_at", {})["$lte"] = _parse_date(end, "end")
    
    # 修复：导出行数上限——对话消息单条可达 MB 级，全量导出无行数上限时
    # 内存与 Excel 体积失控；截断并附提示行。
    MAX_EXPORT_ROWS = 10000
    total_convs = database["conversation_logs"].count_documents(match_filter)
    # 终审修复（P1-8）：不再 find 全量文档入内存——改为聚合管道，在数据库侧
    # 投影出所需字段并把 messages / response_content 截断到 _MAX_MSG_CHARS，
    # 网络传输与 Python 内存占用从 MB 级/条降到 ≤20KB/条（截断前 10 倍）。
    _MAX_MSG_CHARS = 20000
    # 终审修复：$substrBytes 按字节截断——中文等 3 字节字符落在边界会被切半，
    # 导出 Excel 出现 U+FFFD 替换字符且 Python 解码层无法恢复。$substrCP 按
    # Unicode 码点截断（MongoDB 4.0+），语义与"截断到 N 字符"一致。
    _trunc = lambda s: {"$concat": [{"$substrCP": [s, 0, _MAX_MSG_CHARS]}, "…（内容过长已截断）"]}
    # 终审十一批（P0）：MongoDB **没有 $isString 操作符**（只有 $isNumber / $isArray）——
    # 原写法使整条聚合被服务端拒绝（OperationFailure: Unrecognized expression
    # '$isString'，code 168），「导出对话记录」端点必然 500。改用官方的
    # {"$eq": [{"$type": <expr>}, "string"]} 做类型判定（语义等价，MongoDB 3.4+）。
    # 注：$strLenBytes 只在 $cond 命中的分支求值（$cond 短路），非字符串 content
    # （多模态消息为数组）走 "" 分支不会触发类型错误。
    _is_str = lambda s: {"$eq": [{"$type": s}, "string"]}
    logs = list(database["conversation_logs"].aggregate([
        {"$match": match_filter},
        {"$sort": {"created_at": -1}},
        {"$limit": MAX_EXPORT_ROWS},
        {"$project": {
            "created_at": 1, "class_name": 1, "student_id": 1, "student_name": 1,
            "client_ip": 1, "model_name": 1,
            # 仅保留 role + 截断后的 content（类型判定保护非字符串字段）
            "messages": {"$map": {"input": {"$ifNull": ["$messages", []]}, "as": "m", "in": {
                "role": "$$m.role",
                "content": {"$cond": [
                    _is_str("$$m.content"),
                    {"$cond": [{"$gt": [{"$strLenBytes": "$$m.content"}, _MAX_MSG_CHARS]},
                               _trunc("$$m.content"), "$$m.content"]},
                    ""]}}}},
            "response_content": {"$cond": [
                _is_str("$response_content"),
                {"$cond": [{"$gt": [{"$strLenBytes": "$response_content"}, _MAX_MSG_CHARS]},
                           _trunc("$response_content"), "$response_content"]},
                ""]},
        }},
    ]))
    rows = []
    for log in logs:
        messages = log.get("messages", [])
        parts = []
        for m in messages:
            _c = m.get('content', '') if isinstance(m, dict) else ''
            parts.append(f"{m.get('role', '') if isinstance(m, dict) else ''}: {_c}")
        rows.append({
            "created_at": log.get("created_at"),
            "class_name": log.get("class_name", ""),
            "student_id": log.get("student_id", ""),
            "student_name": log.get("student_name", ""),
            "client_ip": log.get("client_ip", ""),
            "model_name": log.get("model_name", ""),
            "messages": "\n".join(parts),
            "response_content": log.get("response_content", ""),
        })
    # 截断提示行（放在"对话内容"列，直观可见）
    if total_convs > len(rows):
        rows.append({"messages": f"（数据超过导出上限，仅导出前 {len(rows)} 条，共 {total_convs} 条，请缩小筛选范围）"})

    # 终审修复（P1-8）：Excel 写入磁盘临时文件 + FileResponse 流式回传，
    # 不再整份驻留内存；响应结束后由 BackgroundTask 清理临时文件。
    tmp = tempfile.NamedTemporaryFile(prefix="aitp_conv_", suffix=".xlsx", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        _excel_data, filename = export_conversations(rows, file_path=tmp_path)
        if _excel_data is None and not os.path.exists(tmp_path):
            raise HTTPException(500, "导出失败：临时文件未生成")
    except HTTPException:
        _cleanup_conv_tmp(tmp_path)
        raise
    except Exception:
        _cleanup_conv_tmp(tmp_path)
        raise

    return FileResponse(
        tmp_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        background=BackgroundTask(_cleanup_conv_tmp, tmp_path),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    )


@router.delete("/conversations")
def delete_conversations(
    class_id: str | None = None,
    student_id: str | None = None,
    student_name: str | None = None,
    client_ip: str | None = None,
    start: str | None = None,
    end: str | None = None,
    body: dict | None = Body(None),
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """按条件或 ID 列表删除对话记录。"""
    # 优先按 ID 列表删除
    if body and body.get("ids"):
        # V5.0（P2-5）：IDs 数量上限——非受限列表在同步处理器内逐条转换/删除，
        # 数十万 id 的请求体可由误操作/脚本构造，造成长时间线程池占位
        ids = body["ids"]
        if not isinstance(ids, list) or len(ids) > 1000:
            raise HTTPException(400, "单次最多删除 1000 条记录")
        oids = []
        for i in ids:
            try:
                oids.append(ObjectId(i))
            except Exception:
                continue
        if oids:
            result = database["conversation_logs"].delete_many({"_id": {"$in": oids}})
            # 修复（P2）：统计 TTL 缓存写后主动失效（删除对话影响概览统计）
            _overview_cache.invalidate(None)
            _statistics_cache.invalidate(None)
            return {"deleted_count": result.deleted_count}

    match_filter = {}
    if class_id:
        match_filter["class_id"] = class_id
    if student_id:
        match_filter["student_id"] = student_id
    if student_name:
        # MED-2 修复：正则元字符转义 + 限制长度
        match_filter["student_name"] = {"$regex": re.escape(student_name.strip()[:64]), "$options": "i"}
    if client_ip:
        match_filter["client_ip"] = client_ip
    if start:
        match_filter.setdefault("created_at", {})["$gte"] = _parse_date(start, "start")
    if end:
        match_filter.setdefault("created_at", {})["$lte"] = _parse_date(end, "end")

    if not match_filter:
        raise HTTPException(status_code=400, detail="必须提供至少一个筛选条件或 ID 列表")

    result = database["conversation_logs"].delete_many(match_filter)
    # 修复（P2）：统计 TTL 缓存写后主动失效（按条件删除对话同理）
    _overview_cache.invalidate(None)
    _statistics_cache.invalidate(None)
    return {"deleted_count": result.deleted_count}


@router.delete("/logs")
def delete_usage_logs(
    class_id: str | None = None,
    student_id: str | None = None,
    model: str | None = None,
    start: str | None = None,
    end: str | None = None,
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """按条件删除用量记录。"""
    match_filter = {}
    if class_id:
        match_filter["class_id"] = class_id
    if student_id:
        match_filter["student_id"] = student_id
    if model:
        match_filter["model_name"] = model
    if start:
        match_filter.setdefault("created_at", {})["$gte"] = _parse_date(start, "start")
    if end:
        match_filter.setdefault("created_at", {})["$lte"] = _parse_date(end, "end")

    if not match_filter:
        raise HTTPException(status_code=400, detail="必须提供至少一个筛选条件")

    result = database["usage_logs"].delete_many(match_filter)
    # 修复（P2）：统计 TTL 缓存写后主动失效（删除用量同理）
    _overview_cache.invalidate(None)
    _statistics_cache.invalidate(None)
    return {"deleted_count": result.deleted_count}


@router.post("/clear")
def clear_all_usage(database=Depends(get_db), _=Depends(get_current_admin)):
    """清除全部用量日志和对话记录。"""
    u = database["usage_logs"].delete_many({})
    c = database["conversation_logs"].delete_many({})
    # 修复（P2）：统计 TTL 缓存写后主动失效（清库后概览/统计必须立即为空，
    # 否则教师仍看到最长 60s 的旧用量）
    _overview_cache.invalidate(None)
    _statistics_cache.invalidate(None)
    return {"deleted_usage_logs": u.deleted_count, "deleted_conversation_logs": c.deleted_count}


@router.get("/conversations/{conv_id}")
def get_conversation_detail(conv_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    try:
        obj_id = ObjectId(conv_id)
    except Exception:
        raise HTTPException(400, "无效的对话 ID")
    conv = database["conversation_logs"].find_one({"_id": obj_id})
    if not conv:
        raise HTTPException(404, "对话不存在")
    return to_dict(conv)


@router.post("/backfill")
def backfill_class_names(database=Depends(get_db), _=Depends(get_current_admin)):
    """修复历史数据：回填用量日志和对话日志中缺失的 class_name。

    注意：为防止海量文档撑爆内存，单次最多处理 50000 条，并使用 batch_size 分批。
    """
    MAX_BATCH = 50000
    updated_usage = updated_conv = skipped = 0

    def _to_sid_oid(sid):
        """脏数据兼容：str 仅 24 位 hex 才转 ObjectId，其余原样透传。"""
        if isinstance(sid, str) and len(sid) == 24:
            try:
                return ObjectId(sid)
            except InvalidId:
                return None  # 24 位但非法 hex
        return sid

    # 用量日志回填（限制上限 + 批量游标）
    usage_cursor = database["usage_logs"].find({"$or": [
        {"class_name": None}, {"class_name": ""}, {"class_name": {"$exists": False}}
    ]}).batch_size(500).limit(MAX_BATCH)
    for log in usage_cursor:
        sid = log.get("student_id")
        if not sid:
            continue
        # 终审修复（P2-13）：脏数据 student_id 为 24 位但非合法 hex 时
        # ObjectId() 抛 InvalidId → 500 中断整个回填；跳过该条并计数
        sid_oid = _to_sid_oid(sid)
        if sid_oid is None:
            skipped += 1
            logger.warning("回填跳过非法 student_id: %r", sid)
            continue
        student = database["students"].find_one({"_id": sid_oid})
        if not student:
            continue
        cls = database["classes"].find_one({"_id": student.get("class_id")})
        class_name = cls.get("class_name", "") if cls else ""
        if class_name:
            database["usage_logs"].update_one(
                {"_id": log["_id"]},
                {"$set": {"class_name": class_name, "student_name": student.get("name", log.get("student_name", ""))}}
            )
            updated_usage += 1

    # 对话日志回填（限制上限 + 批量游标）
    conv_cursor = database["conversation_logs"].find({"$or": [
        {"class_name": None}, {"class_name": ""}, {"class_name": {"$exists": False}}
    ]}).batch_size(500).limit(MAX_BATCH)
    for log in conv_cursor:
        sid = log.get("student_id")
        if not sid:
            continue
        # 终审修复（P2-13）：同 usage_logs 回填，跳过非法 student_id 并计数
        sid_oid = _to_sid_oid(sid)
        if sid_oid is None:
            skipped += 1
            logger.warning("回填跳过非法 student_id: %r", sid)
            continue
        student = database["students"].find_one({"_id": sid_oid})
        if not student:
            continue
        cls = database["classes"].find_one({"_id": student.get("class_id")})
        class_name = cls.get("class_name", "") if cls else ""
        if class_name:
            database["conversation_logs"].update_one(
                {"_id": log["_id"]},
                {"$set": {"class_name": class_name, "student_name": student.get("name", log.get("student_name", ""))}}
            )
            updated_conv += 1

    return {"updated_usage_logs": updated_usage, "updated_conversation_logs": updated_conv, "skipped_invalid": skipped}
