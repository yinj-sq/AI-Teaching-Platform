"""学生 API Key 管理 + 用量查询。"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError
from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime
from database import get_db
from auth import get_current_student
from utils import gen_api_key

router = APIRouter(prefix="/student", tags=["student-keys"])


def _parse_object_id(value: str, label: str) -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(400, f"{label} 无效")


def _to_dict(k: dict) -> dict:
    return {
        "id": str(k.get("_id", "")),
        "key_name": k.get("key_name", ""),
        "api_key": k.get("api_key", ""),
        "is_active": k.get("is_active", True),
        "created_at": k.get("created_at", datetime.now()),
    }


# 每名学生允许的虚拟密钥数量上限（每个 key 都是独立计费凭证，防凭证面失控）
MAX_KEYS_PER_STUDENT = 10


@router.post("/keys")
def create_key(body: dict, database=Depends(get_db), s: dict = Depends(get_current_student)):
    student_id = ObjectId(s.get("id"))
    # 修复（P2）：key_name 无长度校验——超长名称（如粘贴的整段文本）直接
    # 入库，存储与列表渲染膨胀；限长 ≤50 字符，超限返回 400。空值/纯空白
    # 归一为默认名称
    key_name = str(body.get("key_name") or "默认密钥").strip() or "默认密钥"
    if len(key_name) > 50:
        raise HTTPException(400, "密钥名称不能超过 50 个字符")
    # 修复：原无数量限制，学生可无限创建独立计费凭证（安全报告 #10）
    # 终审修复（P2-05）：先查后插并发竞态（乐观插入 + 超限自删）——原实现
    # 并发插入第 N+1 个密钥后双方各自自删并同时报错，明明有名额却全部失败；
    # 改为自删后重试一次（重试期间并发请求可能已释放名额），仍超限才报错
    for _attempt in range(2):
        count = database["virtual_keys"].count_documents({"student_id": student_id})
        if count >= MAX_KEYS_PER_STUDENT:
            raise HTTPException(400, f"虚拟密钥数量已达上限（{MAX_KEYS_PER_STUDENT} 个），请先删除旧密钥")
        k = {
            "student_id": student_id,
            "key_name": key_name,
            "api_key": gen_api_key(),
            "is_active": True,
            "created_at": datetime.now(),
        }
        result = database["virtual_keys"].insert_one(k)
        # 插入后二次校验，超限则回滚本次插入
        count_after = database["virtual_keys"].count_documents({"student_id": student_id})
        if count_after <= MAX_KEYS_PER_STUDENT:
            k["_id"] = result.inserted_id
            return _to_dict(k)
        database["virtual_keys"].delete_one({"_id": result.inserted_id})
    raise HTTPException(400, f"虚拟密钥数量已达上限（{MAX_KEYS_PER_STUDENT} 个），请先删除旧密钥")


@router.get("/keys")
def list_keys(database=Depends(get_db), s: dict = Depends(get_current_student)):
    student_id = ObjectId(s.get("id"))
    keys = list(database["virtual_keys"].find({"student_id": student_id}).sort("created_at", 1))
    if not keys:
        # 懒创建默认密钥（前端登录后依赖）。修复：并发 GET 通过
        # (student_id, kind) 唯一部分索引 + upsert 防重复插入；
        # 数量已达上限时不再自动创建（避免绕过 MAX_KEYS_PER_STUDENT）。
        count = database["virtual_keys"].count_documents({"student_id": student_id})
        if count >= MAX_KEYS_PER_STUDENT:
            return []
        # P1 终审修复：并发 upsert 同键时 Mongo 抛 DuplicateKeyError（唯一索引
        # student_id+kind 拦截）——list_keys 是登录后必调接口，并发首请求即 500。
        # 捕获后重查一次返回（与 student_auth.reset_code 的写法对齐）。
        try:
            database["virtual_keys"].update_one(
                {"student_id": student_id, "kind": "default"},
                {"$setOnInsert": {
                    "student_id": student_id,
                    "kind": "default",
                    "key_name": "默认密钥",
                    "api_key": gen_api_key(),
                    "is_active": True,
                    "created_at": datetime.now(),
                }},
                upsert=True,
            )
        except DuplicateKeyError:
            pass
        keys = list(database["virtual_keys"].find({"student_id": student_id}).sort("created_at", 1))
    return [_to_dict(k) for k in keys]


@router.delete("/keys/{kid}")
def delete_key(kid: str, database=Depends(get_db), s: dict = Depends(get_current_student)):
    student_id = ObjectId(s.get("id"))
    key_id = _parse_object_id(kid, "Key ID")
    result = database["virtual_keys"].delete_one({"_id": key_id, "student_id": student_id})
    if result.deleted_count == 0:
        raise HTTPException(404, "Key 不存在")
    # 终审修复（P2-03）：删除密钥后失效认证缓存——原缺失，被删 key 在
    # _auth_student 5 秒缓存窗口内仍可调用 AI 代理
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"ok": True}


@router.get("/usage")
def usage(database=Depends(get_db), s: dict = Depends(get_current_student)):
    student_id = s.get("id")
    total = database["usage_logs"].count_documents({"student_id": student_id})
    
    tokens_agg = database["usage_logs"].aggregate([
        {"$match": {"student_id": student_id}},
        {"$group": {"_id": None, "total": {"$sum": "$total_tokens"}, "cost": {"$sum": "$cost"}}}
    ])
    tokens_result = next(tokens_agg, None)
    tokens = tokens_result["total"] if tokens_result else 0
    cost = tokens_result["cost"] if tokens_result else 0.0
    
    by_model_agg = database["usage_logs"].aggregate([
        {"$match": {"student_id": student_id}},
        {"$group": {
            "_id": "$model_name",
            "requests": {"$sum": 1},
            "tokens": {"$sum": "$total_tokens"}
        }}
    ])
    by_model = [{"model": item["_id"], "requests": item["requests"], "tokens": int(item["tokens"])} for item in by_model_agg]
    
    return {
        "total_requests": total,
        "total_tokens": int(tokens),
        "total_cost": round(cost, 4),
        "by_model": by_model,
    }


@router.get("/usage/details")
def usage_details(
    # MED-4 修复：page_size 加上限校验
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(30, ge=1, le=200, description="每页条数（最大 200）"),
    database=Depends(get_db), s: dict = Depends(get_current_student),
):
    student_id = s.get("id")
    total = database["usage_logs"].count_documents({"student_id": student_id})
    cursor = database["usage_logs"].find({"student_id": student_id}).sort("created_at", DESCENDING)
    cursor = cursor.skip((page - 1) * page_size).limit(page_size)
    
    items = []
    for r in cursor:
        items.append({
            "id": str(r.get("_id", "")),
            "created_at": r.get("created_at"),
            "model_name": r.get("model_name", ""),
            "prompt_tokens": r.get("prompt_tokens", 0),
            "completion_tokens": r.get("completion_tokens", 0),
            "total_tokens": r.get("total_tokens", 0),
            "cost": r.get("cost", 0.0),
        })
    
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": items,
    }
