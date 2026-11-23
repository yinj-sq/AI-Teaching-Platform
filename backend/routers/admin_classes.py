"""班级管理。"""
import logging
import re
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pymongo import ASCENDING, errors as _pymongo_errors
from bson import ObjectId
from bson.errors import InvalidId
from database import get_db
from cache import class_cache
from auth import get_current_admin
from schemas import ClassCreate, ClassOut
from utils import rmtree_force
from datetime import datetime

router = APIRouter(prefix="/admin/classes", tags=["admin-classes"])
logger = logging.getLogger("admin_classes")
WORKSPACE_BASE = Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"


def _parse_class_object_id(class_id: str) -> ObjectId:
    try:
        return ObjectId(class_id)
    except (InvalidId, TypeError):
        raise HTTPException(400, f"非法的 class_id：{class_id}")


def _purge_student_workspace(student_id) -> bool:
    sid = str(student_id)
    if not re.fullmatch(r"[0-9a-fA-F]{24}", sid):
        logger.warning("跳过非法 student_id 的网盘清理: %r", sid)
        return False
    try:
        target = (WORKSPACE_BASE / sid).resolve()
        target.relative_to(WORKSPACE_BASE.resolve())
    except (OSError, ValueError):
        logger.warning("网盘路径解析失败，跳过: %r", sid)
        return False
    if not target.exists():
        return False
    try:
        # V5.1.1 审查修复（P2）：改用 rmtree_force（与 admin_students 删除学生同口径）
        # ——shutil.rmtree 遇 Windows 只读文件（网盘同步工具/解压继承的 +R 属性）
        # 抛 PermissionError，删班级后学生网盘目录残留成孤儿数据
        rmtree_force(target)
        return True
    except OSError:
        logger.exception("删除学生网盘目录失败: %s", target)
        return False


def _to_out(c: dict, students: list) -> ClassOut:
    return ClassOut(
        id=str(c.get("_id", "")),
        class_name=c.get("class_name", ""),
        grade=c.get("grade", ""),
        is_active=c.get("is_active", True),
        student_count=len(students),
        active_count=sum(1 for s in students if s.get("is_active", True)),
        coded_count=sum(1 for s in students if s.get("invite_code")),
        created_at=c.get("created_at", datetime.now()),
    )


def _to_out_from_agg(c: dict, stats: dict) -> ClassOut:
    """从预聚合统计构造输出（避免 N+1）。"""
    return ClassOut(
        id=str(c.get("_id", "")),
        class_name=c.get("class_name", ""),
        grade=c.get("grade", ""),
        is_active=c.get("is_active", True),
        student_count=int(stats.get("total", 0)),
        active_count=int(stats.get("active", 0)),
        coded_count=int(stats.get("coded", 0)),
        created_at=c.get("created_at", datetime.now()),
    )


def _list_classes_raw(database) -> list:
    """原始班级列表（带学生数统计），使用 MongoDB $lookup 一次性聚合，消除 N+1。"""
    pipeline = [
        {"$sort": {"class_name": ASCENDING}},
        {
            "$lookup": {
                "from": "students",
                "let": {"cid": "$_id"},
                "pipeline": [
                    {"$match": {"$expr": {"$eq": ["$class_id", "$$cid"]}}},
                    {
                        "$group": {
                            "_id": None,
                            "total": {"$sum": 1},
                            "active": {"$sum": {"$cond": [{"$eq": ["$is_active", True]}, 1, 0]}},
                            "coded": {
                                "$sum": {
                                    "$cond": [
                                        {"$and": [
                                            {"$ne": ["$invite_code", None]},
                                            {"$ne": ["$invite_code", ""]},
                                        ]},
                                        1, 0,
                                    ]
                                }
                            },
                        }
                    },
                ],
                "as": "student_stats",
            }
        },
        {
            "$addFields": {
                "_ss": {"$ifNull": [{"$arrayElemAt": ["$student_stats", 0]}, {}]}
            }
        },
        {
            "$project": {
                "_id": 1, "class_name": 1, "grade": 1,
                "is_active": 1, "created_at": 1,
                "total": {"$ifNull": ["$_ss.total", 0]},
                "active": {"$ifNull": ["$_ss.active", 0]},
                "coded": {"$ifNull": ["$_ss.coded", 0]},
            }
        },
    ]
    out = []
    for c in database["classes"].aggregate(pipeline):
        stats = {"total": c.pop("total", 0), "active": c.pop("active", 0), "coded": c.pop("coded", 0)}
        c.pop("_ss", None)
        c.pop("student_stats", None)
        out.append(_to_out_from_agg(c, stats))
    return out


@router.post("", response_model=ClassOut)
def create_class(body: ClassCreate, database=Depends(get_db), _=Depends(get_current_admin)):
    if database["classes"].find_one({"class_name": body.class_name}):
        raise HTTPException(400, "班级已存在")
    c = {
        "class_name": body.class_name,
        "grade": body.grade or "",
        "is_active": True,
        "created_at": datetime.now(),
    }
    try:
        result = database["classes"].insert_one(c)
    except _pymongo_errors.DuplicateKeyError:
        # 终审修复（P3）："先查后插"并发/双击提交时唯一索引拦截 → 友好 400 而非裸 500
        raise HTTPException(400, "班级已存在")
    c["_id"] = result.inserted_id
    class_cache.invalidate("class:list*")
    return _to_out(c, [])


@router.get("", response_model=list[ClassOut])
def list_classes(database=Depends(get_db), _=Depends(get_current_admin)):
    """班级列表（带学生数）。使用 class_cache 缓存 + MongoDB $lookup 消除 N+1。"""
    return class_cache.get_or_set("class:list", lambda: _list_classes_raw(database), ttl=120)


@router.put("/{class_id}", response_model=ClassOut)
def update_class(class_id: str, body: ClassCreate, database=Depends(get_db), _=Depends(get_current_admin)):
    oid = _parse_class_object_id(class_id)
    c = database["classes"].find_one({"_id": oid})
    if not c:
        raise HTTPException(404, "班级不存在")
    if database["classes"].find_one({"class_name": body.class_name, "_id": {"$ne": oid}}):
        raise HTTPException(400, "班级已存在")
    database["classes"].update_one(
        {"_id": oid},
        {"$set": {"class_name": body.class_name, "grade": body.grade or ""}}
    )
    c = database["classes"].find_one({"_id": oid})
    students = list(database["students"].find({"class_id": c["_id"]}))
    class_cache.invalidate("class:list*")
    return _to_out(c, students)


@router.delete("/{class_id}")
def delete_class(class_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    oid = _parse_class_object_id(class_id)
    c = database["classes"].find_one({"_id": oid})
    if not c:
        raise HTTPException(404, "班级不存在")
    # 级联删除：先删该班所有学生的虚拟密钥，再删学生，最后删班级
    student_ids = [s["_id"] for s in database["students"].find({"class_id": oid}, {"_id": 1})]
    if student_ids:
        database["virtual_keys"].delete_many({"student_id": {"$in": student_ids}})
        database["students"].delete_many({"class_id": oid})
        # 修复：级联清理提交/批改/用量/对话日志（避免孤儿数据）
        from .admin_students import _purge_student_data
        _purge_student_data(database, student_ids)
    deleted_workspaces = sum(1 for sid in student_ids if _purge_student_workspace(sid))
    # 空班级也可能有历史轮次，清理不可放在 if student_ids 内。
    from services.attendance import delete_sessions
    delete_sessions(database, {"class_id": oid})
    database["attendance_records"].delete_many({"class_id": oid})
    database["classes"].delete_one({"_id": oid})
    # V5.0（P2-8）：级联移除作业对该班级的引用——原实现删班后作业仍含已删
    # 班级 id，统计页/班级统计导出永久出现"未知班级"占位行（student_count=0）；
    # 兼容历史：target_class_ids 存 ObjectId 或字符串（旧数据）都拉除。
    database["assignments"].update_many(
        {"target_class_ids": oid},
        {"$pull": {"target_class_ids": oid}},
    )
    database["assignments"].update_many(
        {"target_class_ids": str(oid)},
        {"$pull": {"target_class_ids": str(oid)}},
    )
    try:
        from cache import assignment_cache
        assignment_cache.invalidate_prefix("assignment:list:")
    except Exception:
        pass
    class_cache.invalidate("class:list*")
    # 终审修复（P2-03/16）：删除班级级联删除学生与虚拟密钥后，失效认证缓存
    # ——原缺失，被删学生的 key 在 _auth_student 5 秒缓存窗口内仍可调用 AI 代理
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"ok": True, "deleted_students": len(student_ids), "deleted_workspaces": deleted_workspaces}


@router.put("/{class_id}/toggle")
def toggle_class(class_id: str, is_active: bool, database=Depends(get_db), _=Depends(get_current_admin)):
    oid = _parse_class_object_id(class_id)
    c = database["classes"].find_one({"_id": oid})
    if not c:
        raise HTTPException(404, "班级不存在")

    # 更新班级状态
    database["classes"].update_one({"_id": oid}, {"$set": {"is_active": is_active}})

    # 同步更新该班级所有学生的状态
    if is_active:
        # 修复：班级重新启用时跳过被单独停用的学生（deactivated_individually 标记），
        # 不再覆盖个人停用状态
        database["students"].update_many(
            {"class_id": oid, "deactivated_individually": {"$ne": True}},
            {"$set": {"is_active": True}}
        )
    else:
        database["students"].update_many(
            {"class_id": oid},
            {"$set": {"is_active": False}}
        )

    # 同步更新该班级学生的虚拟密钥状态
    # 修复：virtual_keys 文档只存 student_id（不存 class_id），原按 class_id 更新是静默 no-op
    class_student_ids = [s["_id"] for s in database["students"].find({"class_id": oid}, {"_id": 1})]
    if class_student_ids:
        database["virtual_keys"].update_many(
            {"student_id": {"$in": class_student_ids}},
            {"$set": {"is_active": is_active}}
        )

    # 统计影响的学生数量
    affected_students = database["students"].count_documents({"class_id": oid})

    class_cache.invalidate("class:list*")
    # 修复：启停后立即失效认证缓存，被停用学生不再残留最长 5 秒的调用窗口
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {
        "ok": True,
        "affected_students": affected_students,
        "message": f"已{'停用' if not is_active else '启用'}班级「{c.get('class_name')}」及其 {affected_students} 名学生"
    }
