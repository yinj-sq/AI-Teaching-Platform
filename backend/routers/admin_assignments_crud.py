"""作业管理 - 基础 CRUD / 附件 / 发布 / 删除 / 统计 / 数据导出（原 admin_assignments.py 拆分）。"""
import asyncio
import base64
import io
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query, Request
from fastapi.responses import Response, FileResponse

from utils_sandbox import run_code_isolated
from database import get_db
from auth import get_current_admin
from cache import assignment_cache, TTLCache
from utils import safe_filename, safe_preview_media_type, preview_security_headers
from .admin_assignments_export import _truncate_cell  # 终审五批（P3）：评语单元格截断口径与 export-gradings 统一
from .admin_assignments_common import (
    logger, BASE, ATTACH_DIR,
    _safe_attachment_path, _make_attachment_token,
    _parse_object_id, _parse_class_id, _parse_object_id_list,
    _to_oid, _resolve_students, _out, _coerce_safe_filename,
    _score_ge, _calc_max_score, _calc_excellent_threshold,
)
from utils import (
    safe_name as _safe_name,
    mime_type as _mime_type,
    parse_signed_token,
    rmtree_force as _rmtree_force,
    unlink_force as _unlink_force,
)
# 修复（P2）：附件上传 MIME 校验白名单（见 upload_attachment）
from utils import MIME_MAP as _MIME_MAP

router = APIRouter(prefix="/admin/assignments", tags=["admin-assignments"])

MAX_PAGE_SIZE = 200  # 防止单次返回过多数据


def _normalize_assignment_payload(body: dict, *, partial: bool = False) -> dict:
    """规范化作业字段，避免 create/update 存储格式不一致。"""
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须为对象")
    allowed = {
        "title", "description", "due_date", "target_class_ids", "target_student_ids",
        "template_files", "attachments", "reference_solution", "excellent_threshold",
        "excellent_threshold_mode", "assignment_type", "fill_blank_items", "max_score",
    }
    data = {k: body[k] for k in allowed if k in body}

    if not partial or "title" in data:
        title = str(data.get("title", "")).strip()
        if not title:
            raise HTTPException(400, "标题不能为空")
        if len(title) > 120:
            raise HTTPException(400, "标题不能超过 120 个字符")
        data["title"] = title

    if "target_class_ids" in data:
        data["target_class_ids"] = _parse_object_id_list(data.get("target_class_ids"), "class_id")
    elif not partial:
        data["target_class_ids"] = []

    if "target_student_ids" in data:
        data["target_student_ids"] = _parse_object_id_list(data.get("target_student_ids"), "student_id")
    elif not partial:
        data["target_student_ids"] = []

    for list_field in ("template_files", "attachments", "fill_blank_items"):
        if list_field in data and not isinstance(data[list_field], list):
            raise HTTPException(400, f"{list_field} 必须为列表")

    # V4.4.7（P2）：填空题条目数量上限——原实现无上限，单作业塞入数万空可
    # 拖垮学生端解析与批改循环（与 target_class_ids 等字段的防滥用口径一致）
    if "fill_blank_items" in data and len(data["fill_blank_items"]) > 200:
        raise HTTPException(400, "填空题数量不能超过 200 个")

    if "excellent_threshold" in data:
        try:
            threshold = float(data["excellent_threshold"])
        except (TypeError, ValueError):
            raise HTTPException(400, "excellent_threshold 必须为数字")
        if threshold < 0 or threshold > 1000:
            raise HTTPException(400, "excellent_threshold 必须在 0 到 1000 之间")
        data["excellent_threshold"] = int(threshold) if threshold.is_integer() else threshold
    elif not partial:
        data["excellent_threshold"] = 80

    # 优秀分数线模式：percent（百分制比例，按满分缩放，默认）/ score（指定分数）
    if "excellent_threshold_mode" in data:
        mode = str(data["excellent_threshold_mode"] or "percent").strip()
        if mode not in {"percent", "score"}:
            raise HTTPException(400, "excellent_threshold_mode 只支持 percent 或 score")
        data["excellent_threshold_mode"] = mode
    elif not partial:
        data["excellent_threshold_mode"] = "percent"

    if "assignment_type" in data:
        atype = str(data["assignment_type"] or "programming").strip()
        if atype not in {"programming", "fill_blank"}:
            raise HTTPException(400, "assignment_type 不支持")
        data["assignment_type"] = atype
    elif not partial:
        data["assignment_type"] = "programming"

    # 预设满分（主观题）：1~1000 的数字，填空题忽略（以各空分值合计为准）
    if "max_score" in data:
        ms = data["max_score"]
        if ms in (None, ""):
            data["max_score"] = None
        else:
            try:
                ms_f = float(ms)
            except (TypeError, ValueError):
                raise HTTPException(400, "满分必须是数字")
            if not (1 <= ms_f <= 1000):
                raise HTTPException(400, "满分必须在 1 到 1000 之间")
            data["max_score"] = ms_f
    elif not partial:
        data["max_score"] = None

    for text_field in ("description", "due_date", "reference_solution"):
        if text_field in data:
            data[text_field] = str(data[text_field] or "")
    # 修复：截止日期写入端格式校验——原 _parse_due_date 解析失败返回 None 时
    # 提交端不强制截止，教师输入"2024年12月31日"等不规范格式会导致
    # 学生可无限期逾期提交。此处入口把关：非空截止日期必须可解析。
    if data.get("due_date"):
        from routers.student_assignments import _parse_due_date
        if _parse_due_date(data["due_date"]) is None:
            raise HTTPException(
                400,
                "截止日期格式无效（支持：YYYY-MM-DD、YYYY-MM-DD HH:MM、YYYY-MM-DDTHH:MM），"
                "留空表示不设截止",
            )
    return data


@router.post("")
async def create_assignment(request: Request, database=Depends(get_db), _=Depends(get_current_admin)):
    """创建作业。"""
    # V4.4.7（P2）：与 run_code 同款请求体限流——原 body: dict 直读无大小
    # 上限（超大 JSON 即可打挂 worker），改为流式读取 ≤2MB
    from .proxy_common import _read_body_limited
    body = await _read_body_limited(request)
    payload = _normalize_assignment_payload(body)
    doc = {
        "title": payload["title"],
        "description": payload.get("description", ""),
        "due_date": payload.get("due_date", ""),
        "target_class_ids": payload.get("target_class_ids", []),
        "target_student_ids": payload.get("target_student_ids", []),
        "template_files": payload.get("template_files", []),
        "attachments": payload.get("attachments", []),
        "reference_solution": payload.get("reference_solution", ""),
        "excellent_threshold": payload.get("excellent_threshold", 80),
        "excellent_threshold_mode": payload.get("excellent_threshold_mode", "percent"),
        "assignment_type": payload.get("assignment_type", "programming"),
        "fill_blank_items": payload.get("fill_blank_items", []),
        # 预设满分（主观题）：约束人工批改/AI 批改/AI 批量批改的分值上限
        "max_score": payload.get("max_score"),
        "created_by": "admin",
        "created_at": datetime.now(),
        "status": "draft",
    }
    result = database["assignments"].insert_one(doc)
    doc["_id"] = result.inserted_id
    assignment_cache.invalidate_prefix("assignment:list:")
    return _out(doc)


@router.get("")
def list_assignments(
    class_id: str = "",
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(0, ge=0, le=MAX_PAGE_SIZE, description="每页条数；0=不分页（兼容旧调用）"),
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    """作业列表（支持班级筛选 + 可选分页）。命中 assignment_cache。"""
    q = {}
    if class_id:
        # 兼容历史：target_class_ids 既存 ObjectId 也存字符串，统一为 ObjectId 过滤
        try:
            cid = ObjectId(class_id)
            q["$or"] = [
                {"target_class_ids": cid},
                {"target_class_ids": class_id},
            ]
        except (InvalidId, TypeError):
            q["target_class_ids"] = class_id

    if page_size <= 0:
        # 兼容旧调用：不分页，走缓存（轻量）
        cache_key = f"assignment:list:{class_id or 'all'}"
        return assignment_cache.get_or_set(
            cache_key, lambda: _list_assignments_raw(database, q), ttl=60
        )
    # 分页模式不缓存（避免大缓存+组合爆炸）
    total = database["assignments"].count_documents(q)
    docs = list(
        database["assignments"]
        .find(q)
        .sort("created_at", -1)
        .skip((page - 1) * page_size)
        .limit(page_size)
    )
    items = _build_assignment_items(docs, database)
    return {"total": total, "page": page, "page_size": page_size, "items": items}


def _list_assignments_raw(database, q: dict) -> list:
    docs = list(database["assignments"].find(q).sort("created_at", -1))
    return _build_assignment_items(docs, database)


def _resolve_students_batch(docs: list, database) -> dict:
    """批量解析多份作业的接收学生（消除每作业 2 次查询的 N+1：100+ 次往返 → 2 次）。

    返回 {作业id字符串: set(学生 _id 字符串)}；学生来自 target_student_ids 直接指定
    或 target_class_ids 班级内。与 _resolve_students 语义一致。
    """
    if not docs:
        return {}
    per_doc = {}
    all_sids: set = set()
    all_cids: set = set()
    for d in docs:
        sid_set = {str(s) for s in (d.get("target_student_ids") or []) if s}
        cid_set = {str(c) for c in (d.get("target_class_ids") or []) if c}
        per_doc[str(d["_id"])] = {"sids": sid_set, "cids": cid_set}
        for s in sid_set:
            oid = _to_oid(s)
            if oid is not None:
                all_sids.add(oid)
        for c in cid_set:
            oid = _to_oid(c)
            if oid is not None:
                all_cids.add(oid)

    students = []
    if all_sids:
        students.extend(database["students"].find({"_id": {"$in": list(all_sids)}}))
    if all_cids:
        students.extend(database["students"].find({"class_id": {"$in": list(all_cids)}}))

    result = {aid: set() for aid in per_doc}
    for st in students:
        st_id = str(st["_id"])
        st_class = str(st.get("class_id") or "")
        for aid, tgt in per_doc.items():
            if st_id in tgt["sids"] or st_class in tgt["cids"]:
                result[aid].add(st_id)
    return result


def _build_assignment_items(docs: list, database) -> list:
    """根据作业列表附加统计信息（消除 N+1：批量预加载）。"""
    if not docs:
        return []
    aids = [str(d["_id"]) for d in docs]
    # 批量聚合统计每个作业的提交数、已批改数
    pipeline = [
        {"$match": {"assignment_id": {"$in": aids}}},
        {"$group": {
            "_id": "$assignment_id",
            "total": {"$sum": 1},
            "graded": {"$sum": {"$cond": [{"$eq": ["$status", "graded"]}, 1, 0]}},
        }},
    ]
    sub_map = {r["_id"]: {"total": r["total"], "graded": r["graded"]} for r in database["submissions"].aggregate(pipeline, allowDiskUse=True)}
    # 批量解析接收学生（修复：原每作业调 _resolve_students 各 2 次查询，50 个作业 = 100+ 次往返）
    resolved = _resolve_students_batch(docs, database)
    out = []
    for d in docs:
        aid = str(d["_id"])
        sub_info = sub_map.get(aid, {"total": 0, "graded": 0})
        out.append({
            **_out(d),
            "stats": {
                "total_students": len(resolved.get(aid, set())),
                "submitted": sub_info["total"],
                "graded": sub_info["graded"],
                "ungraded": sub_info["total"] - sub_info["graded"],
            },
        })
    return out


# 作业统计缓存：统计页为低频管理入口且做全量聚合（classes + assignments + submissions $lookup），
# 数据量大时可能耗时数秒。结果缓存 30 秒，避免每次点击重复全量聚合；
# 统计页对实时性要求低，新提交/批改最多滞后 30 秒反映。
_stats_cache = TTLCache(ttl=30, name="assignment_stats")


@router.get("/stats")
def assignment_stats(database=Depends(get_db), _=Depends(get_current_admin)):
    """作业总体统计：各班级作业次数、提交情况、成绩趋势、优秀人数等。
    优化：使用 MongoDB 聚合管道一次性完成统计，避免 N+1。"""
    cached = _stats_cache.get("all")
    if cached is not None:
        return cached
    classes = list(database["classes"].find())
    class_map = {str(c["_id"]): c["class_name"] for c in classes}
    # 预置所有已知班级
    class_stats: dict = {
        str(c["_id"]): {
            "class_id": str(c["_id"]),
            "class_name": c["class_name"],
            "student_count": 0,
            "total_assignments": 0,
            "total_submissions": 0,
            "total_graded": 0,
            "score_sum": 0,
            "score_count": 0,
            "excellent_count": 0,
            "_trend": {},  # aid -> [scores]
        } for c in classes
    }

    # 1. 一次性统计每个班级学生数
    # 修复：原 `for cid, cnt in aggregate(...)` 解包的是聚合结果文档 dict 本身
    # （取前两个 key：'_id'、'count'），导致 class_student_counts={'_id': 'count'}，
    # 所有班级的 student_count 恒为 0。改为逐文档取 _id / count。
    class_student_counts = {
        str(doc["_id"]): doc["count"]
        for doc in database["students"].aggregate(
                [
                    {"$match": {"class_id": {"$ne": None}}},
                    {"$group": {"_id": "$class_id", "count": {"$sum": 1}}},
                ],
                allowDiskUse=True,
            )
        if doc.get("_id") is not None  # 过滤 class_id 为 null 的无班学生
    }
    for cid_str, stat in class_stats.items():
        stat["student_count"] = class_student_counts.get(cid_str, 0)

    # 2. 一次性聚合 submissions + gradings，避免 N+1
    # 使用 $lookup 把每个 submission 的批改分数一并带出
    pipeline = [
        {
            "$lookup": {
                "from": "gradings",
                "let": {"sid": {"$toString": "$_id"}},
                "pipeline": [
                    # 修复：排除学生重交后的旧批改（superseded），否则统计取到过期成绩
                    {"$match": {"$expr": {"$eq": ["$submission_id", "$$sid"]},
                                "superseded": {"$ne": True}}},
                    {"$sort": {"graded_at": -1}},
                    {"$project": {"score": 1, "is_excellent": 1, "_id": 0}},
                ],
                "as": "grading",
            }
        },
        {
            "$project": {
                "assignment_id": 1,
                "class_id": 1,
                "status": 1,
                "grading_score": {"$ifNull": [{"$arrayElemAt": ["$grading.score", 0]}, None]},
                "grading_excellent": {"$ifNull": [{"$arrayElemAt": ["$grading.is_excellent", 0]}, False]},
            }
        },
    ]
    enriched_subs = list(database["submissions"].aggregate(pipeline, allowDiskUse=True))

    # 3. 按 (assignment_id, class_id) 聚合每个作业在每个班级的提交数和成绩
    aid_to_meta: dict = {str(a["_id"]): a for a in database["assignments"].find()}
    assignment_titles = [
        {"id": aid, "title": a.get("title", "未知作业")}
        for aid, a in aid_to_meta.items()
    ]
    # 按 created_at 排序后再输出
    assignment_titles.sort(key=lambda x: aid_to_meta[x["id"]].get("created_at", datetime.min))

    # 4. 按作业计数每个班级的 target 次数
    for a in aid_to_meta.values():
        target_cids = a.get("target_class_ids", []) or []
        for cid in target_cids:
            cid_str = str(cid)
            if cid_str not in class_stats:
                # 出现于 target 但 class 已删除：建占位
                class_stats[cid_str] = {
                    "class_id": cid_str,
                    "class_name": class_map.get(cid_str, "未知班级"),
                    "student_count": 0,
                    "total_assignments": 0,
                    "total_submissions": 0,
                    "total_graded": 0,
                    "score_sum": 0,
                    "score_count": 0,
                    "excellent_count": 0,
                    "_trend": {},
                }
            class_stats[cid_str]["total_assignments"] += 1
            aid = str(a["_id"])
            class_stats[cid_str]["_trend"].setdefault(aid, [])

    # 5. 遍历 enriched subs，更新班级统计 + 趋势
    for sub in enriched_subs:
        cid_str = str(sub.get("class_id") or "")
        if not cid_str or cid_str not in class_stats:
            continue
        st = class_stats[cid_str]
        st["total_submissions"] += 1
        aid = sub.get("assignment_id", "")
        score = sub.get("grading_score")
        is_excellent = sub.get("grading_excellent", False)
        score_f = None
        if score is not None:
            st["total_graded"] += 1
            try:
                score_f = float(score)
                st["score_sum"] += score_f
                st["score_count"] += 1
            except (TypeError, ValueError):
                pass
            a_meta = aid_to_meta.get(aid) or {}
            # 修复：优秀阈值按满分缩放并支持 percent/score 两种模式（与批改/导出端口径一致），
            # 否则满分不足 100 的作业（如填空题）优秀人数统计恒为 0
            threshold = _calc_excellent_threshold(a_meta, _calc_max_score(a_meta) or 100)
            if is_excellent or (score_f is not None and score_f >= threshold):
                st["excellent_count"] += 1
            if aid:
                st["_trend"].setdefault(aid, []).append(float(score) if score is not None else 0)
        else:
            st["_trend"].setdefault(aid, [])

    # 6. 构造返回
    result = []
    for cid_str, st in class_stats.items():
        avg_score = round(st["score_sum"] / st["score_count"], 1) if st["score_count"] else 0
        result.append({
            "class_id": cid_str,
            "class_name": st["class_name"],
            "student_count": st["student_count"],
            "total_assignments": st["total_assignments"],
            "total_submissions": st["total_submissions"],
            "total_graded": st["total_graded"],
            "avg_score": avg_score,
            "excellent_count": st["excellent_count"],
        })

    # 构建趋势数据
    trend_assignments = []
    for a_info in assignment_titles:
        trend_assignments.append(a_info)

    trend_classes = []
    for cid_str, st in class_stats.items():
        scores_per_assignment = []
        for a_info in trend_assignments:
            aid = a_info["id"]
            scores = st["_trend"].get(aid) or []
            if scores:
                scores_per_assignment.append(round(sum(scores) / len(scores), 1))
            else:
                scores_per_assignment.append(None)
        trend_classes.append({
            "class_id": cid_str,
            "class_name": st["class_name"],
            "scores": scores_per_assignment,
        })

    result = {
        "class_stats": result,
        "score_trend": {"assignments": trend_assignments, "classes": trend_classes},
        "total_assignments": len(aid_to_meta),
    }
    # 修复：原 set 位于 return 之后为死代码，缓存从未写入，统计页每次全量聚合
    _stats_cache.set("all", result)
    return result


@router.get("/stats/student")
def student_assignment_stats(class_id: str = "", database=Depends(get_db), _=Depends(get_current_admin)):
    """学生个人作业完成情况：以学生为行、作业为列的矩阵。"""
    # 修复（P2）：TTL 缓存——学生数 × 作业数的矩阵在班级/作业规模大时是重查询
    # （students + assignments + submissions + gradings 四次全量拉取），教师
    # 反复打开统计页会重复聚合。与 /stats 一致使用 30s TTL；批改/删除等写
    # 操作会主动 invalidate（见批改与 delete_* 路径），不会长期陈旧。
    _cache_key = f"student:{class_id or 'all'}"
    _cached = _stats_cache.get(_cache_key)
    if _cached is not None:
        return _cached

    # 1. 获取所有学生（含未提交的）
    student_q = {}
    if class_id:
        student_q["class_id"] = _parse_class_id(class_id)
    all_students = list(database["students"].find(student_q).sort("student_id", 1))
    if not all_students:
        return {"students": [], "assignments": [], "summary": {"total_students": 0}}

    # 2. 获取所有作业
    all_assignments = list(database["assignments"].find().sort("created_at", 1))

    # 3. 获取班级映射
    class_map = {}
    for c in database["classes"].find():
        class_map[str(c["_id"])] = c.get("class_name", "未知")

    # 4. 获取所有提交和评分（仅查询相关学生和作业，避免全表扫描）
    student_oids = [s["_id"] for s in all_students]
    assignment_oids = [a["_id"] for a in all_assignments]
    # 终审十八批（P2）：投影排除 files/note——本统计只用标量字段，原查询
    # 拉回每份提交的学生代码全文（单份可达 MB 级），5000 条上限下内存尖峰失控
    all_subs = list(database["submissions"].find({
        "$or": [
            {"student_id": {"$in": [str(oid) for oid in student_oids]}},
            {"assignment_id": {"$in": [str(oid) for oid in assignment_oids]}},
        ]
    }, {"files": 0, "note": 0}))
    sub_ids = [str(s["_id"]) for s in all_subs]
    # 修复：排除学生重交后的旧批改（superseded），否则重交后可能取到旧分数
    all_gradings = {g["submission_id"]: g for g in database["gradings"].find(
        {"submission_id": {"$in": sub_ids}, "superseded": {"$ne": True}})} if sub_ids else {}

    # 5. 构建 学生 → {assignment_id → submission} 的映射
    sub_map = {}  # {student_id: {assignment_id: sub_dict}}
    for sub in all_subs:
        sid = sub["student_id"]
        aid = sub["assignment_id"]
        if sid not in sub_map:
            sub_map[sid] = {}
        sub_map[sid][aid] = sub

    # 6. 为每个学生构建矩阵行
    students = []
    for stu in all_students:
        sid = str(stu["_id"])
        stu_subs = sub_map.get(sid, {})
        cells = []
        completed = 0
        total_score = 0
        scored_count = 0
        for a in all_assignments:
            aid = str(a["_id"])
            sub = stu_subs.get(aid)
            if sub:
                completed += 1
                g = all_gradings.get(str(sub["_id"]))
                score = g.get("score") if g else None
                if score is not None:
                    total_score += score
                    scored_count += 1
                cells.append({
                    "assignment_id": aid,
                    "assignment_title": a.get("title", ""),
                    "submitted": True,
                    "status": "graded" if g else "submitted",
                    "score": score,
                    "is_excellent": g.get("is_excellent", False) if g else False,
                    "submitted_at": sub.get("submitted_at"),
                    "comment": g.get("comment", "") if g else "",
                })
            else:
                cells.append({
                    "assignment_id": aid,
                    "assignment_title": a.get("title", ""),
                    "submitted": False,
                    "status": "not_submitted",
                    "score": None,
                    "is_excellent": False,
                    "submitted_at": None,
                    "comment": "",
                })
        students.append({
            "student_db_id": sid,
            "student_id": stu.get("student_id", ""),
            "student_name": stu.get("name", ""),
            "class_id": str(stu.get("class_id", "")),
            "class_name": class_map.get(str(stu.get("class_id", "")), "未分班"),
            "assignments": cells,
            "completed": completed,
            "total": len(all_assignments),
            "avg_score": round(total_score / scored_count, 1) if scored_count > 0 else None,
        })

    # 7. 按班级统计人数
    class_counts = {}
    for stu in all_students:
        cid = str(stu.get("class_id", ""))
        cname = class_map.get(cid, "未分班")
        if cname not in class_counts:
            class_counts[cname] = 0
        class_counts[cname] += 1

    _result = {
        "students": students,
        "assignments": [{"id": str(a["_id"]), "title": a.get("title", "")} for a in all_assignments],
        "summary": {
            "total_students": len(all_students),
            "total_assignments": len(all_assignments),
            "class_counts": class_counts,
        },
    }
    # 修复（P2）：写入 TTL 缓存（30s 后自动过期，写路径会主动失效）
    _stats_cache.set(_cache_key, _result)
    return _result


@router.get("/export")
def export_assignments_data(class_id: str = "", database=Depends(get_db), _=Depends(get_current_admin)):
    """导出作业数据为 Excel 格式。"""
    try:
        from openpyxl import Workbook
    except ImportError:
        raise HTTPException(500, "未安装 openpyxl，请运行: pip install openpyxl")

    wb = Workbook()
    class_map = {str(c["_id"]): c["class_name"] for c in database["classes"].find()}
    # 终审修复（P1）：Excel 公式注入——导出单元格统一走 _safe_cell_value
    # （"= + - @ \t \r" 前缀加 ' 存为文本），openpyxl 会把 "=" 开头字符串存为
    # 公式单元格（DDE/HYPERLINK/WEBSERVICE 可执行）；学生姓名/学号来自名单导入、
    # 评语来自 AI 输出（可被提示词注入诱导以 "=" 开头），导出打开即触发
    from services.excel_handler import _safe_cell_value as _scv

    ws1 = wb.active
    ws1.title = "作业总览"
    ws1.append(["作业ID", "标题", "描述", "截止日期", "状态", "优秀分数线", "目标班级", "创建时间"])
    for a in database["assignments"].find().sort("created_at", 1):
        cids = [class_map.get(str(c), "未知") for c in a.get("target_class_ids", [])]
        ws1.append([_scv(v) for v in [
            str(a["_id"]), a.get("title",""), a.get("description",""),
            a.get("due_date",""), a.get("status","draft"),
            a.get("excellent_threshold", 80), ", ".join(cids),
            a.get("created_at").strftime("%Y-%m-%d %H:%M") if isinstance(a.get("created_at"), datetime) else ""
        ]])

    ws2 = wb.create_sheet("提交记录")
    ws2.append(["学生姓名", "学号", "班级", "作业标题", "状态", "得分", "是否优秀", "提交时间", "批改时间", "评语"])
    q = {}
    if class_id:
        _parse_class_id(class_id)
        q["class_id"] = class_id
    MAX_EXPORT = 5000
    # 终审十八批（P2）：投影排除 files/note（同 stats 口径——导出行只用标量）
    subs = list(database["submissions"].find(q, {"files": 0, "note": 0})
                .sort("submitted_at", -1).limit(MAX_EXPORT))
    # 终审十七批（P3）：此处 len(subs) 必须先保存——下方统计循环用
    # `subs = _subs_by_aid.get(aid, [])` 复用了同名变量，末尾截断标记若再读
    # len(subs) 拿到的是最后一个作业的提交数，「提交记录」Sheet 达到上限时
    # X-Export-Truncated 响应头会漏标。
    _sheet2_subs_count = len(subs)
    # 批量预加载关联数据
    student_ids = [oid for oid in (_to_oid(s.get("student_id")) for s in subs) if oid is not None]
    class_ids = [oid for oid in (_to_oid(s.get("class_id")) for s in subs) if oid is not None]
    sub_ids = [str(s["_id"]) for s in subs]
    student_map = {str(s["_id"]): s for s in database["students"].find({"_id": {"$in": student_ids}})}
    class_docs = {str(c["_id"]): c for c in database["classes"].find({"_id": {"$in": class_ids}})}
    # 修复：排除学生重交后的旧批改（superseded），导出不得取过期成绩
    grading_map = {g["submission_id"]: g for g in database["gradings"].find(
        {"submission_id": {"$in": sub_ids}, "superseded": {"$ne": True}})}
    # 预加载作业标题
    assign_ids = [oid for oid in (_to_oid(s.get("assignment_id")) for s in subs) if oid is not None]
    assign_map = {str(a["_id"]): a for a in database["assignments"].find({"_id": {"$in": assign_ids}})}
    for sub in subs:
        student = student_map.get(sub.get("student_id", ""))
        a = assign_map.get(sub.get("assignment_id", ""))
        cls = class_docs.get(sub.get("class_id", "")) if sub.get("class_id") else None
        g = grading_map.get(str(sub["_id"]))
        ws2.append([_scv(v) for v in [
            student["name"] if student else "",
            student.get("student_id", "") if student else "",
            cls["class_name"] if cls else "",
            a["title"] if a else "",
            sub.get("status","submitted"),
            g.get("score","") if g else "",
            "是" if (g and g.get("is_excellent")) else "",
            sub.get("submitted_at").strftime("%Y-%m-%d %H:%M") if isinstance(sub.get("submitted_at"), datetime) else "",
            g.get("graded_at").strftime("%Y-%m-%d %H:%M") if (g and isinstance(g.get("graded_at"), datetime)) else "",
            _truncate_cell(g.get("comment")) if g else "",
        ]])

    ws3 = wb.create_sheet("班级统计")
    ws3.append(["班级", "作业次数", "提交次数", "已批改", "平均分", "优秀人数"])
    # 内联统计逻辑（V4.4.4：消除 N+1——原每作业 2 次 DB 查询，作业多时导出
    # 阻塞数秒；改为全量 assignments 的 submissions/gradings 两次 $in 批量预取）
    assignments = list(database["assignments"].find().sort("created_at", 1))
    _aids = [str(a["_id"]) for a in assignments]
    # 修复（P2）：统计 Sheet 行数上限——原全量拉取所有提交参与聚合，作业多/
    # 提交量大时内存与耗时失控；与「提交记录」Sheet 同口径限制 5000 条
    #（超出时在自定义响应头标记，见下方 _export_truncated）
    _STATS_MAX_EXPORT = 5000
    _subs_all = list(database["submissions"].find(
        {"assignment_id": {"$in": _aids}}, {"files": 0, "note": 0})
        .limit(_STATS_MAX_EXPORT)) if _aids else []
    _subs_by_aid: dict[str, list] = {}
    for _sub in _subs_all:
        _subs_by_aid.setdefault(_sub.get("assignment_id", ""), []).append(_sub)
    # 修复：排除学生重交后的旧批改（superseded），班级统计不得取过期成绩；
    # gradings 按截断后的提交 id 查询（与 _subs_all 口径一致，避免全量拉回）
    _sub_ids_all = [str(_s["_id"]) for _s in _subs_all]
    _grad_all = {g["submission_id"]: g for g in (
        database["gradings"].find({"submission_id": {"$in": _sub_ids_all}, "superseded": {"$ne": True}}) if _sub_ids_all else [])}
    cs_map = {}
    for cid, cname in class_map.items():
        cs_map[cid] = {"class_name": cname, "total_assignments": 0, "total_submissions": 0, "total_graded": 0, "scores": [], "excellent_count": 0}
    for a in assignments:
        aid = str(a["_id"])
        for cid in a.get("target_class_ids", []):
            cid_str = str(cid)
            if cid_str not in cs_map:
                cs_map[cid_str] = {"class_name": class_map.get(cid_str, "未知班级"), "total_assignments": 0, "total_submissions": 0, "total_graded": 0, "scores": [], "excellent_count": 0}
            cs_map[cid_str]["total_assignments"] += 1
        subs = _subs_by_aid.get(aid, [])
        gradings = _grad_all
        for sub in subs:
            cid_str = str(sub.get("class_id", ""))
            if cid_str in cs_map:
                cs_map[cid_str]["total_submissions"] += 1
            g = gradings.get(str(sub["_id"]))
            if g and cid_str in cs_map:
                cs_map[cid_str]["total_graded"] += 1
                score = g.get("score", 0)
                cs_map[cid_str]["scores"].append(score)
                # 修复：优秀阈值按满分缩放并支持 percent/score 两种模式
                if g.get("is_excellent") or _score_ge(score, _calc_excellent_threshold(a, _calc_max_score(a) or 100)):
                    cs_map[cid_str]["excellent_count"] += 1
    for cid, cs in cs_map.items():
        scores = cs["scores"]
        ws3.append([_scv(cs["class_name"]), cs["total_assignments"], cs["total_submissions"], cs["total_graded"],
                    round(sum(scores) / len(scores), 1) if scores else 0, cs["excellent_count"]])
    # 终审修复（P2-11）：导出固定 5000 条上限，超出时静默截断——加自定义响应头
    # 供前端/脚本感知（不破坏 Excel 结构）；完整数据建议缩小筛选范围后分批导出。
    # P2（修复 4）：班级统计 Sheet 的聚合提交数也计入截断标记
    _export_truncated = _sheet2_subs_count >= MAX_EXPORT or len(_subs_all) >= _STATS_MAX_EXPORT

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    zip_bytes = buf.getvalue()
    _resp_headers = {"Content-Disposition": "attachment; filename=assignments_data.xlsx",
                     "Content-Length": str(len(zip_bytes))}
    if _export_truncated:
        _resp_headers["X-Export-Truncated"] = "1"
    return Response(content=zip_bytes, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers=_resp_headers)


@router.delete("/submissions/{sub_id}")
def delete_submission(sub_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """删除单条提交记录及其批改记录。"""
    sub_oid = _parse_object_id(sub_id, "submission_id")
    sub = database["submissions"].find_one({"_id": sub_oid})
    if not sub:
        raise HTTPException(404, "提交记录不存在")
    database["gradings"].delete_many({"submission_id": sub_id})
    database["submissions"].delete_one({"_id": sub_oid})
    # 修复（P2）：统计 TTL 缓存写后主动失效（删除提交影响完成度/均分统计）
    _stats_cache.invalidate(None)
    return {"message": "已删除"}


MAX_BATCH_DELETE = 1000  # V5.0（P2-5）：批量删除类端点统一 ids 数量上限——删除涉及
# 级联清理（附件/提交/学生网盘目录），无上限时误操作可造成长时间同步阻塞


@router.post("/submissions/batch-delete")
def batch_delete_submissions(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除提交记录及其批改记录。"""
    sub_ids = body.get("submission_ids", [])
    if not sub_ids:
        raise HTTPException(400, "请选择要删除的记录")
    if not isinstance(sub_ids, list) or len(sub_ids) > MAX_BATCH_DELETE:
        raise HTTPException(400, f"记录数必须在 1~{MAX_BATCH_DELETE} 之间")
    sub_oids = [_parse_object_id(sid, "submission_id") for sid in sub_ids]
    # V5.0（P2-5）：批改删除由逐条循环合并为单次 $in delete_many——
    # 原实现对 N 条提交各自 delete_many（N 次 DB 往返，提交数大时同步阻塞）
    r = database["submissions"].delete_many({"_id": {"$in": sub_oids}})
    database["gradings"].delete_many({"submission_id": {"$in": sub_ids}})
    # 修复（P2）：统计 TTL 缓存写后主动失效（批量删除同理）
    _stats_cache.invalidate(None)
    return {"message": f"已删除 {r.deleted_count} 条记录", "deleted": r.deleted_count}


MAX_CLEAR_BATCH_CLASSES = 100     # 单次清除的班级数上限（防滥用，与分页/列表字段口径一致）
MAX_CLEAR_BATCH_ASSIGNMENTS = 200  # 单次清除的作业数上限


@router.post("/submissions/clear-batch")
def clear_submissions_batch(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """按「班级 × 作业」组合批量清除提交记录（含全部批改记录）。

    与 /submissions/batch-delete（按提交 id 逐条勾选）互补：教师勾选班级与
    作业标题，一次性清除这些班级在这些作业下的全部提交与批改，常用于
    作业重做/换班重置。操作不可恢复。
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须为对象")
    class_ids = body.get("class_ids")
    assignment_ids = body.get("assignment_ids")
    if not isinstance(class_ids, list) or not class_ids:
        raise HTTPException(400, "请选择要清除的班级")
    if not isinstance(assignment_ids, list) or not assignment_ids:
        raise HTTPException(400, "请选择要清除的作业")
    if len(class_ids) > MAX_CLEAR_BATCH_CLASSES:
        raise HTTPException(400, f"单次最多选择 {MAX_CLEAR_BATCH_CLASSES} 个班级")
    if len(assignment_ids) > MAX_CLEAR_BATCH_ASSIGNMENTS:
        raise HTTPException(400, f"单次最多选择 {MAX_CLEAR_BATCH_ASSIGNMENTS} 个作业")
    cid_oids = _parse_object_id_list(class_ids, "class_id")
    aid_oids = [_parse_object_id(str(a), "assignment_id") for a in assignment_ids]

    # submissions.assignment_id 以字符串存储；class_id 以字符串存储（历史数据
    # 可能存 ObjectId）——$in 同时覆盖两种类型（MongoDB 按类型精确匹配）
    q = {
        "class_id": {"$in": [str(c) for c in cid_oids] + cid_oids},
        "assignment_id": {"$in": [str(a) for a in aid_oids]},
    }
    # 先收集 submission id 删除关联批改，再删提交本体（与 delete_submission 同序）
    sub_ids = [str(s["_id"]) for s in database["submissions"].find(q, {"_id": 1})]
    deleted_gradings = 0
    if sub_ids:
        deleted_gradings = database["gradings"].delete_many(
            {"submission_id": {"$in": sub_ids}}).deleted_count
    r = database["submissions"].delete_many(q)
    # 提交记录影响作业列表统计与班级/学生统计，两个缓存都失效
    assignment_cache.invalidate_prefix("assignment:list:")
    _stats_cache.invalidate(None)
    return {
        "ok": True,
        "deleted": r.deleted_count,
        "deleted_gradings": deleted_gradings,
        "message": f"已清除 {r.deleted_count} 条提交记录（含 {deleted_gradings} 条批改记录）",
    }


@router.delete("/gradings/{sub_id}")
def delete_grading(sub_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """删除单条批改记录。"""
    r = database["gradings"].delete_one({"submission_id": sub_id})
    if r.deleted_count == 0:
        raise HTTPException(404, "批改记录不存在")
    # 修复（P2）：统计 TTL 缓存写后主动失效（删除批改影响均分/优秀数）
    _stats_cache.invalidate(None)
    return {"message": "已删除"}


@router.post("/gradings/batch-delete")
def batch_delete_gradings(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除批改记录。"""
    sub_ids = body.get("submission_ids", [])
    if not sub_ids:
        raise HTTPException(400, "请选择要删除的记录")
    r = database["gradings"].delete_many({"submission_id": {"$in": sub_ids}})
    # 修复（P2）：统计 TTL 缓存写后主动失效（批量删除批改同理）
    _stats_cache.invalidate(None)
    return {"message": f"已删除 {r.deleted_count} 条记录", "deleted": r.deleted_count}


@router.get("/{aid}")
def get_assignment(aid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    aid_oid = _parse_object_id(aid, "assignment_id")
    m = database["assignments"].find_one({"_id": aid_oid})
    if not m:
        raise HTTPException(404, "作业不存在")
    return _out(m)


@router.put("/{aid}")
async def update_assignment(aid: str, request: Request, database=Depends(get_db), _=Depends(get_current_admin)):
    # V4.4.7（P2）：与 create_assignment 同款请求体 2MB 上限
    from .proxy_common import _read_body_limited
    body = await _read_body_limited(request)
    aid_oid = _parse_object_id(aid, "assignment_id")
    m = database["assignments"].find_one({"_id": aid_oid})
    if not m:
        raise HTTPException(404, "作业不存在")
    upd = _normalize_assignment_payload(body, partial=True)
    if upd:
        database["assignments"].update_one({"_id": aid_oid}, {"$set": upd})
    # 修复：update 后未失效作业列表缓存（最长 60s 显示旧数据）
    assignment_cache.invalidate_prefix("assignment:list:")
    return {"ok": True}


# 修复（P2）：附件 MIME 校验白名单——扩展名必须落在 utils.MIME_MAP 已知类型
# 内（未知扩展名直接拒绝，防伪装成任意文件的恶意上传）；浏览器声明的
# content_type 与扩展名推导不一致且非 application/octet-stream 时同样拒绝
#（octet-stream 是浏览器对无法识别文件的通用兜底，放行）。附件下载/预览
# 侧已按 MIME 服务（FileResponse media_type + 主动内容降级），上传侧补齐校验。
_ATTACH_KNOWN_EXTS = frozenset(_MIME_MAP)


@router.post("/upload-attachment")
async def upload_attachment(file: UploadFile = File(...), _=Depends(get_current_admin)):
    """上传作业附件（文档/图片/视频）。"""
    if not file.filename:
        raise HTTPException(400, "文件名不能为空")
    try:
        filename = safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # 修复（P2）：MIME 校验——扩展名白名单 + content_type 一致性校验
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    expected_mime = _mime_type(filename)
    if f".{ext}" not in _ATTACH_KNOWN_EXTS:
        raise HTTPException(400, f"不支持的文件类型：.{ext}（允许文档/图片/视频/压缩包等常用格式）")
    if file.content_type:
        _ct = file.content_type.split(";", 1)[0].strip().lower()
        if _ct != expected_mime and _ct != "application/octet-stream":
            raise HTTPException(400, f"文件类型与扩展名不一致（{ext} → {_ct}），已拒绝上传")
    # V4.4.6（P1）：边读边计数限制大小（此前先全量 read() 再检查，超大文件可耗空内存）
    from utils import read_upload_limited
    content = await read_upload_limited(file, 20 * 1024 * 1024)
    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    aid = f"{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{secrets.token_hex(4)}_{filename}"
    fpath = _safe_attachment_path(aid)
    # 终审修复：≤20MB 同步写盘移入线程池，async 路由不再阻塞事件循环
    await asyncio.to_thread(fpath.write_bytes, content)
    return {
        "id": aid,
        "name": filename,
        "size": len(content),
        "mime": file.content_type or "",
        "url": f"/admin/assignments/attachment/{quote(aid, safe='')}",
    }


@router.get("/attachment/{fid}")
def get_attachment(fid: str, _=Depends(get_current_admin)):
    """获取附件文件。"""
    fpath = _safe_attachment_path(fid)
    if not fpath.is_file():
        raise HTTPException(404, "附件不存在")
    # 终审五批（P3）：附件内联响应安全加固——与 public-raw 同口径：主动内容
    # 扩展名（.html/.js/.svg/.xml 等）按纯文本提供 + 追加安全头（nosniff、
    # sandbox CSP）。原直接以原始 MIME 内联返回，直接手动打开附件 URL 时
    # 构成同源 XSS 面（UI 预览走 public-url 安全路径不受影响）。
    mime = safe_preview_media_type(fpath.name) or _mime_type(fpath.name)
    security_headers = preview_security_headers(fpath.name)
    # 终审修复（P2-11）：改 FileResponse 流式——原 read_bytes() 整文件载入
    # 内存（最大 20MB 附件），流式边读边发；浏览器内联预览语义不变
    # （media_type + 不设 Content-Disposition，与原 StreamingResponse 一致）
    return FileResponse(str(fpath), media_type=mime, headers=security_headers)


@router.get("/attachment/{fid}/public-url")
def get_attachment_public_url(fid: str, _=Depends(get_current_admin)):
    """签发 30 分钟有效的附件公开预览 URL。"""
    fpath = _safe_attachment_path(fid)
    if not fpath.is_file():
        raise HTTPException(404, "附件不存在")
    token = _make_attachment_token(fid)
    return {"url": f"/admin/assignments/attachment/{quote(fid, safe='')}/public-raw?token={token}"}


@router.get("/attachment/{fid}/public-raw")
def get_attachment_raw(fid: str, token: str = Query("")):
    """公开附件访问（供 kkFileView 等外部预览服务使用）。

    CRIT-2 修复：增加 token 鉴权 + 严格路径校验 + MIME 白名单。
    旧版"无鉴权 + 路径穿越"已修复。
    """
    if not token:
        raise HTTPException(403, "缺少访问令牌")
    try:
        payload = parse_signed_token("attach", token)
    except ValueError as e:
        raise HTTPException(403, str(e))
    file_id, ts = payload.get("f"), payload.get("t")
    if not all([file_id, ts]):
        raise HTTPException(403, "token 不完整")
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        raise HTTPException(403, "token 时间非法")
    # 修复（P2）：token 只允许过去时间窗口——原 abs(now - ts) > 1800 会把
    # 未来 30 分钟内签发的 token 也放行（clock skew 容忍被滥用来伪造"未来
    # 签发"的链接），改为严格 0 ≤ now - ts ≤ 1800：过期或未来时间一律拒绝
    if not (0 <= time.time() - ts <= 1800):  # 30 分钟，且不允许未来时间
        raise HTTPException(403, "预览链接已过期")
    # 强校验：fid 必须与 token 中 file_id 完全一致
    if file_id != fid:
        raise HTTPException(403, "token 与文件不匹配")
    # 严格路径校验（防 CRIT-2 路径穿越）
    fpath = _safe_attachment_path(fid)
    if not fpath.is_file():
        raise HTTPException(404, "附件不存在")
    # MIME 白名单（修复：补 svg/html/htm/ofd/mkv/flv——前端 nativeExts/JitViewer
    # 已支持预览这些格式，原白名单缺失导致预览必 403）
    allowed_exts = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
                    ".mp4", ".webm", ".ogg", ".mov", ".avi", ".mkv", ".flv",
                    ".mp3", ".wav", ".flac", ".txt", ".md", ".csv",
                    ".svg", ".html", ".htm", ".ofd"}
    if fpath.suffix.lower() not in allowed_exts:
        raise HTTPException(403, "文件类型不允许公开访问")
    # 主动内容（html/svg）按纯文本 + CSP sandbox 提供，防 XSS
    # （与 utils.safe_preview_media_type / preview_security_headers 一致）
    from utils import safe_preview_media_type, preview_security_headers
    resp = FileResponse(str(fpath), media_type=safe_preview_media_type(fpath.name), filename=fpath.name)
    for _k, _v in preview_security_headers(fpath.name).items():
        resp.headers[_k] = _v
    return resp


@router.delete("/attachment/{fid}")
def delete_attachment(fid: str, _=Depends(get_current_admin)):
    fpath = _safe_attachment_path(fid)
    if fpath.exists():
        fpath.unlink()
    return {"ok": True}


@router.post("/run-code")
async def run_code(request: Request, _=Depends(get_current_admin)):
    """在隔离沙箱中运行 Python 代码并返回输出（教师批改作业使用，CRIT-1 修复后）。"""
    from config import settings
    from .proxy_common import _read_body_limited
    # 终审修复（P2-12）：与 /student/run-code 对齐——请求体 ≤2MB + stdin 限长
    # 64KB。原实现 body: dict 直读无大小限制（数百 MB JSON 即可打挂 worker）
    # 且 stdin 无上限（可拖垮后端内存，与 student 版修复前同款问题）。
    body = await _read_body_limited(request)
    code = body.get("code", "")
    stdin_text = body.get("stdin", "")
    # 终审十一批（P3）：类型防护——非字符串时 code.strip() 抛 AttributeError → 500
    if not isinstance(code, str) or not isinstance(stdin_text, str):
        raise HTTPException(400, "code 与 stdin 必须为字符串")
    code = code.strip()
    if not code:
        raise HTTPException(400, "代码不能为空")
    if len(code) > 50_000:
        raise HTTPException(400, "代码过长（最大 50000 字符）")
    if len(stdin_text) > 64 * 1024:
        raise HTTPException(400, "标准输入过长（最大 65536 字符）")

    timeout = getattr(settings, "CODE_RUN_TIMEOUT", 10) or 10
    want_flow = body.get("flowchart") is True

    # 沙箱执行是同步阻塞调用，async 端点内转线程池执行避免阻塞事件循环。
    # 终审修复：改调 run_code_isolated（统一沙箱入口）——原 run_code_sandbox
    # 仅本地进程内防护、不读取 SANDBOX_URL；容器部署（SANDBOX_URL 配置）下
    # 学生端走容器隔离而教师批改"试运行"却执行学生提交的代码于宿主机进程内，
    # 同一份学生代码两个入口隔离级别不一致，容器隔离承诺被绕过。
    # 终审十一批（P3）：改用 _SANDBOX_EXECUTOR 独立线程池（与 /student/run-code、
    # /student/notebook/run 一致）——默认执行器与全应用 DB 往返共享线程，
    # 教师试运行阻塞等待子进程期间会挤占业务线程。
    from utils_sandbox import _SANDBOX_EXECUTOR
    loop = asyncio.get_running_loop()
    def _run():
        res = run_code_isolated(
            code, stdin_text=stdin_text, timeout=timeout, prefix="admin_run_", trace=want_flow
        )
        flow = None
        if want_flow:
            from services.python_flowchart import build_flowchart
            flow = build_flowchart(code)
        return res, flow

    result, flow = await loop.run_in_executor(
        _SANDBOX_EXECUTOR, _run)
    out = {
        "stdout": result["stdout"],
        "stderr": result["stderr"] if not result["timed_out"] else f"执行超时（{timeout} 秒），程序可能包含无限循环或耗时过长",
        "returncode": result["returncode"],
    }
    if result["timed_out"]:
        out["returncode"] = -1
    if want_flow:
        out["flowchart"] = flow
        tr = result.get("trace")
        out["trace"] = tr if isinstance(tr, list) else []
        out["trace_truncated"] = bool(result.get("trace_truncated", False))
    return out


def _publish_assignment_core(m: dict, aid_oid: ObjectId, database) -> dict:
    """发布单个作业（复制题目/模板/附件到目标学生网盘），供单作业发布与
    批量发布共用。m 为作业文档（target_class_ids 已是最终值），返回响应 dict；
    无接收学生时抛 HTTPException(400)，全部写盘失败时抛 HTTPException(500)。"""

    students = _resolve_students(m, database)
    if not students:
        raise HTTPException(400, "未选择接收班级或学生，无法发布")

    dest_dir_name = f"作业/{_safe_name(m['title'])}_{aid_oid}"

    def _write_unless_modified(path, content) -> bool:
        """内容一致的写盘：目标不存在或已存在且内容与将要写入的相同 →
        写入/保持并返回 True；已存在且内容不一致（可能被学生修改过）→
        不覆盖、返回 False。用于发布时避免静默覆盖学生已改动的文件。"""
        if path.exists():
            if isinstance(content, bytes):
                existing = path.read_bytes()
            else:
                existing = path.read_text(encoding="utf-8")
            return existing == content
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return True

    def _publish_to_student(stu: dict) -> str:
        """向单个学生网盘写入作业题目/模板/附件；内容一致不重写、不一致
        跳过不覆盖。返回 "ok"/"skipped"；写盘异常抛异常由调用方收集。"""
        dest = BASE / stu["_id"] / dest_dir_name
        dest.mkdir(parents=True, exist_ok=True)
        skipped = False
        # V6.1：题目描述中的图片附件复制到 作业/.../images/，并把
        # Markdown 的 attachment:<fid> 改写为相对路径，学生打开 题目.md
        # 即可直接看到题图（主观题/填空题通用）。
        _img_exts = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
        _img_map: dict[str, str] = {}
        _img_names: set[str] = set()
        _img_dir = dest / "images"
        for att in m.get("attachments", []):
            _name = _coerce_safe_filename(att.get("name", "attachment"), "attachment")
            if Path(_name).suffix.lower() not in _img_exts:
                continue
            _src = _safe_attachment_path(att["id"])
            if not _src.exists():
                continue
            _local = _name
            _i = 1
            while _local.lower() in _img_names:
                _stem = Path(_name).stem
                _suffix = Path(_name).suffix
                _local = f"{_stem}_{_i}{_suffix}"
                _i += 1
            _img_names.add(_local.lower())
            _img_dir.mkdir(parents=True, exist_ok=True)
            _img_bytes = _src.read_bytes()
            if not _write_unless_modified(_img_dir / _local, _img_bytes):
                skipped = True
            # JitViewer 预览 题目.md 时相对路径无法解析（raw URL 带查询串），
            # 小图直接内联 data URI，保证工作区里也能看到题图；大图保留相对路径。
            if len(_img_bytes) <= 2 * 1024 * 1024:
                _img_map[str(att["id"])] = (
                    f"data:{_mime_type(_name)};base64,"
                    + base64.b64encode(_img_bytes).decode("ascii"))
            else:
                _img_map[str(att["id"])] = f"images/{_local}"
        _desc = str(m.get("description", ""))
        if _img_map:
            _desc = re.sub(
                r"attachment:(?://)?([A-Za-z0-9%._~-]+)",
                lambda mm: _img_map.get(unquote(mm.group(1)), mm.group(0)),
                _desc,
            )
        md = f"# {m['title']}\n\n{_desc}\n\n截止日期：{m.get('due_date','')}"
        if not _write_unless_modified(dest / "题目.md", md):
            skipped = True
        for tf in m.get("template_files", []):
            template_name = _coerce_safe_filename(tf.get("name", "template.txt"), "template.txt")
            if not _write_unless_modified(dest / template_name, tf.get("content", "")):
                skipped = True
        for att in m.get("attachments", []):
            src = _safe_attachment_path(att["id"])
            if src.exists():
                att_name = _coerce_safe_filename(att.get("name", "attachment"), "attachment")
                if not _write_unless_modified(dest / att_name, src.read_bytes()):
                    skipped = True
        return "skipped" if skipped else "ok"

    published = 0
    skipped_students = []
    failed_students = []
    for stu in students:
        try:
            if _publish_to_student(stu) == "skipped":
                skipped_students.append(stu)
            else:
                published += 1
        except Exception as e:
            logger.warning("发布到学生 %s 失败: %s", stu.get("_id"), e)
            failed_students.append(stu)

    # 修复：逐学生写盘失败被捕获跳过时作业仍置 published，受影响学生端
    # "有作业但无题目文件"。对失败学生重试一次，仍失败的在响应中返回
    # failed_students 供前端提示/再次重试；保持 published/total_students 字段兼容。
    if failed_students:
        retry_failed = []
        for stu in failed_students:
            try:
                if _publish_to_student(stu) == "skipped":
                    skipped_students.append(stu)
                else:
                    published += 1
            except Exception as e:
                logger.warning("重试发布到学生 %s 仍失败: %s", stu.get("_id"), e)
                retry_failed.append(stu)
        failed_students = retry_failed

    # V4.4.7（P2）：修复发布静默覆盖——原实现无脑覆盖学生网盘文件，教师
    # 修改作业后重新发布会把学生已开始的作答/模板覆盖掉。现内容不一致时
    # 跳过该学生文件并计入 skipped_students 返回前端提示。
    if published == 0 and not skipped_students:
        raise HTTPException(500, "作业发布失败：未能复制到任何学生网盘")

    database["assignments"].update_one({"_id": aid_oid}, {"$set": {"status": "published"}})
    return {
        "published": published,
        "total_students": len(students),
        "skipped_students": [
            {"student_id": str(stu.get("_id", "")), "name": stu.get("name", "")}
            for stu in skipped_students
        ],
        "failed_students": [
            {"student_id": str(stu.get("_id", "")), "name": stu.get("name", "")}
            for stu in failed_students
        ],
    }


@router.post("/{aid}/publish")
def publish_assignment(aid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """发布作业 → 复制模板文件和附件到目标学生网盘。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    m = database["assignments"].find_one({"_id": aid_oid})
    if not m:
        raise HTTPException(404, "作业不存在")
    result = _publish_assignment_core(m, aid_oid, database)
    # 修复：发布后未失效作业列表缓存（非分页列表最长 60s 仍显示未发布状态）
    assignment_cache.invalidate_prefix("assignment:list:")
    return result


MAX_BATCH_PUBLISH = 50  # 单次批量发布作业数上限：发布涉及逐学生写盘，防止误选全量作业造成长时间阻塞


@router.post("/batch-publish")
def batch_publish_assignments(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量发布：勾选的作业统一发布，并设定统一接收班级（覆盖各作业原班级设置）。

    - class_ids 必填：写入每个作业的 target_class_ids（target_student_ids 保留，
      与班级学生合并解析为最终接收人，与单作业发布口径一致）；
    - 已发布作业同样处理（重复发布同步补发文件到新增班级，内容不一致的
      学生文件跳过不覆盖，与单作业发布同款保护）；
    - 单个作业失败不影响其余作业，逐作业结果在 results 中返回。
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须为对象")
    aids = body.get("assignment_ids")
    class_ids = body.get("class_ids")
    if not isinstance(aids, list) or not aids:
        raise HTTPException(400, "请提供要发布的作业 ID 列表")
    if not isinstance(class_ids, list) or not class_ids:
        raise HTTPException(400, "请选择接收班级")
    if len(aids) > MAX_BATCH_PUBLISH:
        raise HTTPException(400, f"单次最多批量发布 {MAX_BATCH_PUBLISH} 个作业")
    # 去重保持顺序（重复勾选同一作业只发布一次）
    seen: set = set()
    aids = [a for a in aids if not (str(a) in seen or seen.add(str(a)))]
    cids = _parse_object_id_list(class_ids, "class_id")

    results = []
    succeeded = 0
    failed = 0
    for aid in aids:
        aid_str = str(aid)
        try:
            aid_oid = _parse_object_id(aid_str, "assignment_id")
        except HTTPException as e:
            results.append({"assignment_id": aid_str, "title": "", "ok": False, "error": e.detail})
            failed += 1
            continue
        m = database["assignments"].find_one({"_id": aid_oid})
        if not m:
            results.append({"assignment_id": aid_str, "title": "", "ok": False, "error": "作业不存在"})
            failed += 1
            continue
        # 设定接收班级（覆盖原 target_class_ids；显式指定的 target_student_ids 保留）
        database["assignments"].update_one(
            {"_id": aid_oid}, {"$set": {"target_class_ids": cids}})
        m["target_class_ids"] = cids
        try:
            r = _publish_assignment_core(m, aid_oid, database)
            results.append({
                "assignment_id": aid_str,
                "title": m.get("title", ""),
                "ok": True,
                **r,
            })
            succeeded += 1
        except HTTPException as e:
            logger.warning("批量发布作业 %s 失败: %s", aid_str, e.detail)
            results.append({"assignment_id": aid_str, "title": m.get("title", ""), "ok": False, "error": e.detail})
            failed += 1
        except Exception as e:
            logger.exception("批量发布作业 %s 异常", aid_str)
            results.append({"assignment_id": aid_str, "title": m.get("title", ""), "ok": False, "error": "发布异常"})
            failed += 1

    # 批量发布可能改写 target_class_ids/status 并写盘，两个缓存都失效
    assignment_cache.invalidate_prefix("assignment:list:")
    _stats_cache.invalidate(None)
    return {
        "ok": failed == 0,
        "total": len(aids),
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
    }


@router.delete("/{aid}")
def delete_assignment(aid: str, body: dict | None = None, database=Depends(get_db), _=Depends(get_current_admin)):
    """删除单个作业（含附件、提交、学生网盘中的已发布文件夹）。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    m = database["assignments"].find_one({"_id": aid_oid})
    if not m:
        raise HTTPException(404, "作业不存在")
    body = body or {}
    delete_teacher_ws = body.get("delete_teacher_workspace", False)
    _cleanup_assignment(aid, m, database, delete_teacher_workspace=delete_teacher_ws)
    database["assignments"].delete_one({"_id": aid_oid})
    assignment_cache.invalidate_prefix("assignment:list:")
    # 修复（P2）：统计 TTL 缓存写后主动失效（删作业连带删提交/批改）
    _stats_cache.invalidate(None)
    return {"ok": True, "deleted": 1}


@router.post("/batch-delete")
def batch_delete_assignments(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除作业。

    逐作业隔离失败：单个作业清理异常（如学生网盘存在被占用/只读文件）记入
    failures 并继续删除其余作业——原实现任一作业抛异常即整体 500 且已删除的
    前几个无法恢复（半删除状态），教师无从判断删到哪一步。
    """
    aids = body.get("assignment_ids", [])
    if not aids or not isinstance(aids, list):
        raise HTTPException(400, "请提供要删除的作业 ID 列表")
    # V5.0（P2-5）：作业级联清理涉及全部学生网盘目录，上限防误操作长时间阻塞
    if len(aids) > MAX_BATCH_DELETE:
        raise HTTPException(400, f"单次最多删除 {MAX_BATCH_DELETE} 个作业")
    delete_teacher_ws = body.get("delete_teacher_workspace", False)
    deleted = 0
    failures = []
    for aid in aids:
        try:
            aid_oid = _parse_object_id(aid, "assignment_id")
        except HTTPException:
            failures.append({"id": aid, "error": "无效的作业 ID"})
            continue
        m = database["assignments"].find_one({"_id": aid_oid})
        if not m:
            failures.append({"id": aid, "title": "", "error": "作业不存在或已被删除"})
            continue
        try:
            _cleanup_assignment(aid, m, database, delete_teacher_workspace=delete_teacher_ws)
            database["assignments"].delete_one({"_id": aid_oid})
            deleted += 1
        except Exception as e:
            logger.exception("批量删除作业失败: aid=%s title=%s error=%s", aid, m.get("title"), e)
            failures.append({"id": aid, "title": m.get("title", ""), "error": f"{type(e).__name__}: {str(e)[:200]}"})
    assignment_cache.invalidate_prefix("assignment:list:")
    # 修复（P2）：统计 TTL 缓存写后主动失效（批量删作业同理）
    _stats_cache.invalidate(None)
    return {"ok": len(failures) == 0, "deleted": deleted, "total": len(aids), "failures": failures}


def _cleanup_assignment(aid: str, m: dict, database, *, delete_teacher_workspace: bool = False):
    """清理作业关联数据：附件文件、提交记录、学生网盘文件夹。"""
    # 删除附件文件（rmtree-force 同源修复：只读属性文件 unlink 会 WinError 5）
    for att in m.get("attachments", []):
        try:
            fpath = _safe_attachment_path(att.get("id", ""))
        except Exception:
            continue
        if fpath.exists():
            try:
                _unlink_force(fpath)
            except OSError:
                logger.warning("删除附件文件失败: fid=%s error=%s", att.get("id"), "忽略继续")
    # 删除所有提交及批改记录
    submissions = list(database["submissions"].find({"assignment_id": aid}))
    for sub in submissions:
        database["gradings"].delete_many({"submission_id": str(sub["_id"])})
    database["submissions"].delete_many({"assignment_id": aid})
    # 删除学生网盘中的已发布文件夹（精确匹配 + 兜底搜索 *_{aid}）
    if not BASE.exists():
        return
    safe_title = _safe_name(m.get("title", ""))
    suffix = f"_{aid}"
    exact_name = f"{safe_title}{suffix}"

    # 审查 P1：兜底删除必须校验"作业特征"——原实现仅按 _{aid} 后缀匹配，
    # 学生可创建 `作业/我的笔记_<aid>` 之类目录，教师删除作业时被 rmtree
    # 连带删除（不可恢复的数据丢失）。作业目录由系统创建（含 题目.md），
    # 学生自定义目录不含该特征，据此区分。
    def _is_assignment_dir(d) -> bool:
        return (d / "题目.md").exists() or (d / "题目.txt").exists()

    for stu_dir in BASE.iterdir():
        if not stu_dir.is_dir() or stu_dir.name == "admin":
            continue
        hw_dir = stu_dir / "作业"
        if not hw_dir.exists():
            continue
        # 精确匹配（终审修复 P2-1：与兜底分支同校验——学生可创建与
        # "作业标题_<aid>"同名的自定义目录，原实现直接 rmtree 会连带删除
        # 不可恢复数据；仅当目录含作业特征文件（题目.md/txt）才删除）
        exact_path = hw_dir / exact_name
        if exact_path.exists() and _is_assignment_dir(exact_path):
            _rmtree_force(exact_path)
        # 兜底：仅删除以 _{aid} 结尾且含作业特征文件的文件夹
        to_remove = [d for d in hw_dir.iterdir()
                     if d.is_dir() and d.name.endswith(suffix) and _is_assignment_dir(d)]
        for d in to_remove:
            _rmtree_force(d)
    # 可选：删除教师端网盘中的作业文件夹
    if delete_teacher_workspace:
        teacher_hw_dir = BASE / "admin" / "作业"
        if teacher_hw_dir.exists():
            exact_path = teacher_hw_dir / exact_name
            # 终审修复（P2-1）：教师端精确匹配同样须通过 _is_assignment_dir 校验
            if exact_path.exists() and _is_assignment_dir(exact_path):
                _rmtree_force(exact_path)
            to_remove_teacher = [d for d in teacher_hw_dir.iterdir()
                                 if d.is_dir() and d.name.endswith(suffix) and _is_assignment_dir(d)]
            for d in to_remove_teacher:
                _rmtree_force(d)
