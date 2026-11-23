"""学生名单导入、邀请码生成、批量启停、导出。"""
import logging
import re
from pathlib import Path
from datetime import datetime
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query
from fastapi.responses import Response
from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError
from bson import ObjectId
from bson.errors import InvalidId
from database import get_db
from auth import get_current_admin
from cache import class_cache
from utils import gen_invite_code, rmtree_force
from services.excel_handler import parse_student_file, export_invite_codes, export_template

logger = logging.getLogger("admin_students")

router = APIRouter(prefix="/admin/students", tags=["admin-students"])

MAX_PAGE_SIZE = 200  # 单页上限

# 学生网盘根目录（与 admin_workspace.py / student_workspace.py 中 BASE 保持一致）
_WORKSPACE_BASE = Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"


def _purge_student_data(database, student_ids: list) -> None:
    """级联清理学生数据：提交、批改、用量、对话日志、网盘独立设置。

    修复：删除学生/班级仅删 students/virtual_keys/网盘，submissions/gradings/
    usage_logs/conversation_logs 残留成为孤儿数据（统计聚合错乱、导出包含已删学生）。
    本函数是单删/批量删/删班级（admin_classes.delete_class 复用）的统一清理
    漏斗，新增清理项一律加在此处。
    """
    if not student_ids:
        return
    sids = [str(s) for s in student_ids]
    sub_ids = [str(s["_id"]) for s in database["submissions"].find({"student_id": {"$in": sids}}, {"_id": 1})]
    if sub_ids:
        # 先删 gradings（外键 submission_id），再删 submissions
        database["gradings"].delete_many({"submission_id": {"$in": sub_ids}})
        database["submissions"].delete_many({"_id": {"$in": [ObjectId(x) for x in sub_ids]}})
    database["usage_logs"].delete_many({"student_id": {"$in": sids}})
    database["conversation_logs"].delete_many({"student_id": {"$in": sids}})
    # 修复（P2）：网盘独立设置（workspace_student_settings）级联清理——原缺失，
    # 删班级/删学生后教师管理页仍能读到已删学生的配额/禁用记录
    database["workspace_student_settings"].delete_many({"student_id": {"$in": sids}})
    database["login_records"].delete_many({"student_oid": {"$in": sids}})
    database["attendance_records"].delete_many({"student_oid": {"$in": sids}})


def _purge_student_workspace(sid) -> bool:
    """删除学生网盘目录 data/workspaces/{sid}/。

    返回是否实际删除了目录。带路径穿越防护：解析后的路径必须位于 BASE 之下，
    且 student_id 仅允许 24 位 hex（ObjectId），杜绝 ../ 逃逸。
    """
    s = str(sid)
    if not re.fullmatch(r"[0-9a-fA-F]{24}", s):
        logger.warning("跳过非法 student_id 的网盘清理: %r", s)
        return False
    try:
        ws = (_WORKSPACE_BASE / s).resolve()
        ws.relative_to(_WORKSPACE_BASE.resolve())  # 二次确认在 BASE 下
    except (ValueError, OSError):
        logger.warning("网盘路径穿越/解析失败，跳过: %r", s)
        return False
    if ws.exists():
        try:
            rmtree_force(ws)
            return True
        except OSError:
            logger.exception("删除学生网盘目录失败: %s", ws)
    return False


def _parse_class_id(class_id: str):
    """班级 ID 解析：classes 表的 _id 统一为 ObjectId；非 24 位十六进制视为非法。
    原代码错误地走 `int(class_id)` 分支，可能把 ObjectId 误转为整数导致全表扫描。"""
    if not class_id:
        return None
    try:
        return ObjectId(class_id)
    except (InvalidId, TypeError):
        raise HTTPException(400, f"非法的 class_id：{class_id}")


def _parse_student_id(student_id: str):
    try:
        return ObjectId(student_id)
    except (InvalidId, TypeError):
        raise HTTPException(400, f"非法的 student_id：{student_id}")


def _student_out(s: dict, class_obj: dict = None) -> dict:
    from services.login_session import session_active
    sess = s.get("session") or {}
    return {
        "id": str(s.get("_id", "")),
        "student_id": s.get("student_id", ""),
        "name": s.get("name", ""),
        "class_id": str(s.get("class_id", "")),
        "class_name": class_obj.get("class_name", "") if class_obj else "",
        "invite_code": s.get("invite_code", ""),
        "is_active": s.get("is_active", True),
        # 修复：批量生成邀请码的占位学生（未激活）标记，前端可区分显示；
        # 占位学生激活（首次登录）后由登录流程清除该标记
        "is_placeholder": bool(s.get("is_placeholder", False)),
        "created_at": s.get("created_at", datetime.now()),
        # V5.1：登录会话（单机登录）
        "online": session_active(sess),
        "login_ip": sess.get("ip", ""),
        "login_hostname": sess.get("hostname", ""),
        "login_at": sess.get("login_at"),
    }


def _resolve_target_sids(database, body: dict) -> list:
    """按 class_id 或 student_ids 解析目标学生 ObjectId 列表（批量操作共用）。"""
    class_id = body.get("class_id")
    student_ids = body.get("student_ids")
    if class_id:
        cid = _parse_class_id(class_id)
        return [s["_id"] for s in database["students"].find({"class_id": cid}, {"_id": 1})]
    if student_ids:
        if not isinstance(student_ids, list) or len(student_ids) > 5000:
            raise HTTPException(400, "student_ids 必须为列表且不超过 5000 个")
        return [_parse_student_id(sid) for sid in student_ids]
    raise HTTPException(400, "请提供 class_id 或 student_ids")


@router.post("/reset-quota")
def reset_quota(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """V5.1：重置学生 AI 使用次数（每分钟/每小时计数清零，立即可继续使用）。

    仅清除 AI 请求计数（kind=proxy 及历史无 kind 文档）；沙箱运行与视频轮询
    计数不受影响。用量审计日志（usage_logs）保留，不影响统计。
    """
    sids = _resolve_target_sids(database, body)
    if not sids:
        return {"reset": 0, "students": 0}
    str_ids = [str(x) for x in sids]
    r = database["rate_limits"].delete_many({
        "student_id": {"$in": str_ids},
        "$or": [{"kind": "proxy"}, {"kind": {"$exists": False}}],
    })
    return {"reset": r.deleted_count, "students": len(sids)}


@router.post("/reset-login")
def reset_login(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """V5.1：重置学生为未登录状态——释放单机登录占用并吊销旧令牌（原机器被下线）。"""
    sids = _resolve_target_sids(database, body)
    if not sids:
        return {"reset": 0}
    r = database["students"].update_many(
        {"_id": {"$in": sids}},
        {"$unset": {"session": ""}, "$inc": {"token_version": 1}},
    )
    return {"reset": r.matched_count}


def _unique_invite(db, class_name: str) -> str:
    for _ in range(20):
        code = gen_invite_code(class_name)
        if not db["students"].find_one({"invite_code": code}):
            return code
    raise HTTPException(500, "邀请码生成冲突，请重试")


@router.get("/template")
def download_template(_=Depends(get_current_admin)):
    data, fname = export_template()
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"},
    )


@router.post("/import")
def import_students(file: UploadFile = File(...), database=Depends(get_db), _=Depends(get_current_admin)):
    # 修复：async def 内部为同步 PyMongo 循环，会阻塞事件循环——
    # 改为 sync def，FastAPI 自动丢线程池执行，不阻塞其他请求。
    # V4.4.6（P1）：此前 file.read() 全量入内存后才解析，超大 Excel 可耗空
    # 后端内存——边读边计数，限制 20MB（与 parse_student_file 的规模预期匹配）。
    _MAX_IMPORT_BYTES = 20 * 1024 * 1024
    content = b""
    while True:
        _chunk = file.file.read(1024 * 1024)
        if not _chunk:
            break
        content += _chunk
        if len(content) > _MAX_IMPORT_BYTES:
            raise HTTPException(413, "文件过大（最大 20MB）")
    try:
        records = parse_student_file(file.filename or "", content)
    except Exception as e:
        # 终审修复（P2-14）：解析异常文本（可能含内部路径/库细节）不回显给学生端，
        # 收敛为通用提示，细节仅记日志
        logger.warning("Excel 导入解析失败（%s）：%s", file.filename or "未知", e)
        raise HTTPException(400, "文件解析失败，请检查格式")

    success = skipped = failed = 0
    changed = False  # 是否新建了班级或学生（决定要不要清班级列表缓存）

    # 修复（P2）：原逐行 2-3 次 find_one/insert_one 往返（万级导入 N×3 次 DB
    # 往返）——改为批量：班级一次性查/建 → 目标班级学号一次性查重 → 新学生
    # 分批 insert_many（500/批）。保留原语义：已存在跳过、唯一约束冲突计
    # failed、其它异常记录日志后上抛（不静默吞掉）。
    try:
        from pymongo.errors import BulkWriteError
    except ImportError:
        BulkWriteError = DuplicateKeyError

    try:
        # 1) 班级：批量查询 + 缺失批量创建（并发导入撞同名班级时回查已存在）
        _first_grade = {}
        for _r in records:
            _first_grade.setdefault(_r["班级"], _r.get("年级", ""))
        class_by_name = {c["class_name"]: c for c in database["classes"].find(
            {"class_name": {"$in": list(_first_grade.keys())}})}
        _new_classes = []
        for _name in dict.fromkeys(_r["班级"] for _r in records):
            if _name not in class_by_name:
                _new_classes.append({
                    "class_name": _name,
                    "grade": _first_grade.get(_name, ""),
                    "is_active": True,
                    "created_at": datetime.now(),
                })
        if _new_classes:
            try:
                _res = database["classes"].insert_many(_new_classes, ordered=False)
                for _doc, _iid in zip(_new_classes, _res.inserted_ids):
                    _doc["_id"] = _iid
            except (DuplicateKeyError, BulkWriteError):
                # 并发导入同名班级（唯一索引冲突）：回查已存在的
                for _c in database["classes"].find(
                        {"class_name": {"$in": [c["class_name"] for c in _new_classes]}}):
                    class_by_name[_c["class_name"]] = _c
            for _c in _new_classes:
                if "_id" in _c:
                    class_by_name[_c["class_name"]] = _c
            changed = True

        # 2) 学号批量查重：一次查询覆盖全部目标班级（替代逐行 find_one）
        _cls_ids = list({c["_id"] for c in class_by_name.values()})
        existing_keys = set()
        if _cls_ids:
            for _s in database["students"].find(
                    {"class_id": {"$in": _cls_ids}}, {"class_id": 1, "student_id": 1}):
                existing_keys.add((str(_s.get("class_id")), str(_s.get("student_id"))))

        # 3) 生成新学生文档：邀请码唯一 = 查库（_unique_invite）+ 本批次已生成
        #    集合（批内撞码靠 codes_seen 拦截，避免 insert_many 整批回滚）
        new_students = []
        codes_seen = set()
        for _r in records:
            _cls = class_by_name.get(_r["班级"])
            if _cls is None:
                failed += 1  # 班级创建失败（并发删除等极端情况），该行计入失败
                continue
            if (str(_cls["_id"]), str(_r["学号"])) in existing_keys:
                skipped += 1
                continue
            _code = None
            for _attempt in range(20):
                _cand = _unique_invite(database, _cls["class_name"])
                if _cand not in codes_seen:
                    _code = _cand
                    break
            if _code is None:
                raise HTTPException(500, "邀请码生成冲突，请重试")
            codes_seen.add(_code)
            existing_keys.add((str(_cls["_id"]), str(_r["学号"])))
            new_students.append({
                "class_id": _cls["_id"],
                "student_id": _r["学号"],
                "name": _r["姓名"],
                "invite_code": _code,
                "is_active": True,
                "created_at": datetime.now(),
            })
            changed = True

        # 4) 分批 insert_many：撞唯一约束时降级逐条插入并计 failed（不回显异常
        #    消息——DuplicateKeyError 含撞码的 invite_code 明文）；其它异常上抛
        for _i in range(0, len(new_students), 500):
            _chunk = new_students[_i:_i + 500]
            try:
                database["students"].insert_many(_chunk, ordered=False)
                success += len(_chunk)
            except (DuplicateKeyError, BulkWriteError):
                for _doc in _chunk:
                    try:
                        database["students"].insert_one(_doc)
                        success += 1
                    except DuplicateKeyError:
                        logger.warning("导入学生冲突（可能已存在）: 班级=%s 学号=%s",
                                       _doc.get("class_id"), _doc.get("student_id"))
                        failed += 1
    except Exception:
        # 修复：其它异常（数据库故障/数据格式错误等）记录日志并向上传播，
        # 不再静默吞掉计为 failed，避免部分行写入后接口仍返回成功
        logger.exception("导入学生失败（批量处理中断）")
        raise

    # 导入会新增班级 / 改变班级人数，须让班级列表缓存失效，否则界面要等 TTL 过期才更新
    if changed:
        class_cache.invalidate("class:list*")

    return {"success": success, "skipped": skipped, "failed": failed, "total": len(records)}


@router.post("/generate-codes")
def generate_codes(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    class_ids = body.get("class_ids") or ([body.get("class_id")] if body.get("class_id") else [])
    if not class_ids:
        raise HTTPException(400, "请提供 class_id 或 class_ids")
    # V5.1 审查修复（P3）：列表长度上限——原实现无限制，超大 JSON body 可携带
    # 数十万 ID 触发逐个 find_one 慢查询（同步端点占用线程池）。与批量端点
    # （_resolve_target_sids 上限 5000）对齐；班级数量级远小于学生，200 足够
    if len(class_ids) > 200:
        raise HTTPException(400, "class_ids 数量过多（单次最多 200 个班级）")

    out = []

    for cid_str in class_ids:
        cid = _parse_class_id(cid_str)
        cls = database["classes"].find_one({"_id": cid})
        if not cls:
            continue

        students = list(database["students"].find({"class_id": cid}))
        for s in students:
            if not s.get("invite_code"):
                s["invite_code"] = _unique_invite(database, cls["class_name"])
                database["students"].update_one({"_id": s["_id"]}, {"$set": {"invite_code": s["invite_code"]}})
                out.append(s["invite_code"])

        student_count = body.get("student_count")
        if not students and student_count:
            # 修复（P2）：isinstance(True, int) 为真——JSON 传 {"student_count": true}
            # 会通过 int 校验，range(True)=range(1) 静默生成 1 个邀请码。先排除 bool
            if isinstance(student_count, bool) or not isinstance(student_count, int) \
                    or student_count < 0 or student_count > 1000:
                raise HTTPException(400, "student_count 必须为 0-1000 之间的整数")
            for i in range(student_count):
                # 修复：_unique_invite 检查-插入非原子，并发下可能撞码
                # → 捕获唯一索引 DuplicateKeyError 重新生成
                # 终审修复：占位学号原取 ObjectId 末 3 位 hex + 序号，跨班
                # 1/4096 概率撞号（students.student_id 无唯一索引），撞号后
                # 登录锁定键与列表显示均按学号混淆。改为 uuid 短片段（16 位
                # hex，冲突概率 ~2^-64），保持可读前缀 TMP。
                import uuid as _uuid
                inserted = False
                for _attempt in range(5):
                    code = _unique_invite(database, cls["class_name"])
                    try:
                        database["students"].insert_one({
                            "class_id": cid,
                            "student_id": f"TMP{_uuid.uuid4().hex[:16]}",
                            "name": "",
                            "invite_code": code,
                            "is_active": True,
                            # 修复：占位学生标记，列表/统计可据此区分"未激活的邀请码座位"
                            "is_placeholder": True,
                            "created_at": datetime.now(),
                        })
                        inserted = True
                        break
                    except DuplicateKeyError:
                        continue
                if not inserted:
                    raise HTTPException(500, "邀请码生成冲突，请重试")
                out.append(code)

    # 生成了邀请码（新增占位学生或给已有学生补码）→ 班级 coded/total 变化，清缓存
    if out:
        class_cache.invalidate("class:list*")

    return {"generated": len(out), "codes": out}


@router.get("")
def list_students(
    class_id: str | None = None,
    is_active: bool | None = None,
    keyword: str | None = None,
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(50, ge=1, le=MAX_PAGE_SIZE, description="每页条数"),
    database=Depends(get_db),
    _=Depends(get_current_admin),
):
    match_filter = {}

    if class_id:
        match_filter["class_id"] = _parse_class_id(class_id)
    if is_active is not None:
        match_filter["is_active"] = is_active
    if keyword:
        # MED-2 修复：对用户输入做正则元字符转义，避免 ReDoS / 注入
        safe_kw = re.escape(keyword.strip()[:64])
        match_filter["$or"] = [
            {"student_id": {"$regex": safe_kw, "$options": "i"}},
            {"name": {"$regex": safe_kw, "$options": "i"}}
        ]

    total = database["students"].count_documents(match_filter)
    students_cursor = (
        database["students"]
        .find(match_filter)
        .sort([("class_id", ASCENDING), ("student_id", ASCENDING)])
        .skip((page - 1) * page_size)
        .limit(page_size)
    )
    students = list(students_cursor)

    # 批量预加载班级映射（消除 N+1）
    class_ids = [s.get("class_id") for s in students if s.get("class_id")]
    class_map = {}
    if class_ids:
        for c in database["classes"].find({"_id": {"$in": class_ids}}):
            class_map[str(c["_id"])] = c

    items = []
    for s in students:
        co = class_map.get(str(s.get("class_id", "")))
        items.append(_student_out(s, co))

    return {"total": total, "page": page, "page_size": page_size, "items": items}


@router.put("/{student_id}/toggle")
def toggle_student(student_id: str, is_active: bool, database=Depends(get_db), _=Depends(get_current_admin)):
    sid = _parse_student_id(student_id)
    s = database["students"].find_one({"_id": sid})
    if not s:
        raise HTTPException(404, "学生不存在")
    # 修复：记录"个人停用"标记，班级重新启用时不再覆盖个人停用状态
    if is_active:
        database["students"].update_one({"_id": sid}, {"$set": {"is_active": True}, "$unset": {"deactivated_individually": ""}})
    else:
        database["students"].update_one({"_id": sid}, {"$set": {"is_active": False, "deactivated_individually": True}})
    database["virtual_keys"].update_many({"student_id": s["_id"]}, {"$set": {"is_active": is_active}})
    class_cache.invalidate("class:list*")  # active 计数变化
    # 修复：停用后立即失效认证缓存，被停用者不再残留最长 5 秒的调用窗口
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"ok": True}


@router.put("/batch-toggle")
def batch_toggle(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    class_id = body.get("class_id")
    student_ids = body.get("student_ids")
    is_active = body.get("is_active", True)
    # 终审修复（P3）：is_active 必须为 bool——字符串 "false" 是 truthy，
    # 脚本/调试工具误传会把"停用"静默变成"启用"（逻辑写反风险）
    if not isinstance(is_active, bool):
        raise HTTPException(400, "is_active 必须是布尔值 true/false")

    sids = []
    if class_id:
        cid = _parse_class_id(class_id)
        sids = [s["_id"] for s in database["students"].find({"class_id": cid})]
    elif student_ids:
        sids = [_parse_student_id(sid) for sid in student_ids]
    else:
        raise HTTPException(400, "请提供 class_id 或 student_ids")

    # 修复：与 toggle_student 一致维护 deactivated_individually 标记——
    # 批量停用写标记，班级重新启用时（toggle_class 跳过有标记的学生）不再复活；
    # 批量启用清除标记（教师显式恢复个人停用）
    if is_active:
        database["students"].update_many(
            {"_id": {"$in": sids}},
            {"$set": {"is_active": True}, "$unset": {"deactivated_individually": ""}},
        )
    else:
        database["students"].update_many(
            {"_id": {"$in": sids}},
            {"$set": {"is_active": False, "deactivated_individually": True}},
        )
    database["virtual_keys"].update_many({"student_id": {"$in": sids}}, {"$set": {"is_active": is_active}})
    if sids:
        class_cache.invalidate("class:list*")  # active 计数变化
        # 修复：停用后立即失效认证缓存（见 toggle_student）
        from routers.proxy_common import _auth_cache
        _auth_cache.invalidate_prefix("auth:")
    return {"ok": True, "affected": len(sids)}


@router.post("/batch-delete")
def batch_delete_students(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除学生。"""
    student_ids = body.get("student_ids", [])
    if not student_ids:
        raise HTTPException(400, "请提供要删除的学生 ID 列表")
    # V5.0（P2-5）：删除级联清理学生网盘（rmtree），上限防误操作长时间同步阻塞
    if not isinstance(student_ids, list) or len(student_ids) > 1000:
        raise HTTPException(400, "单次最多删除 1000 名学生")
    
    sids = [_parse_student_id(sid) for sid in student_ids]
    deleted = 0

    for sid in sids:
        # 删除学生
        result = database["students"].delete_one({"_id": sid})
        if result.deleted_count > 0:
            deleted += 1
        # 删除该学生的所有虚拟密钥
        database["virtual_keys"].delete_many({"student_id": sid})
        # 一并清除网盘数据
        _purge_student_workspace(sid)
    # 修复：级联清理提交/批改/用量/对话日志（避免孤儿数据）
    _purge_student_data(database, sids)

    if deleted:
        class_cache.invalidate("class:list*")  # total/active/coded 计数变化
    # 审查 P2：批量删除同样失效认证缓存（与单删一致）
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"deleted": deleted, "total": len(student_ids)}


@router.post("/cleanup/orphan-keys")
def cleanup_orphan_keys(database=Depends(get_db), _=Depends(get_current_admin)):
    """清理孤立虚拟密钥（学生已删除但密钥还在）。

    使用批量游标避免海量密钥时 OOM。
    """
    total = 0
    cursor = database["virtual_keys"].find({}).batch_size(500)
    batch = []
    for vk in cursor:
        batch.append(vk)
        if len(batch) >= 500:
            total += _purge_orphan_batch(database, batch)
            batch = []
    if batch:
        total += _purge_orphan_batch(database, batch)
    return {"cleaned": total}


def _purge_orphan_batch(database, vk_batch: list) -> int:
    """批量处理一组虚拟密钥：查询对应学生是否存在，不存在则删除。"""
    vk_student_ids = [vk["student_id"] for vk in vk_batch if "student_id" in vk]
    existing_ids = set()
    if vk_student_ids:
        for s in database["students"].find({"_id": {"$in": vk_student_ids}}, {"_id": 1}):
            existing_ids.add(s["_id"])
    orphaned = 0
    for vk in vk_batch:
        # 修复：脏数据可能缺 student_id 键，原写法直接 vk["student_id"] 会 KeyError 中断整个清理
        vk_sid = vk.get("student_id")
        if vk_sid is None:
            orphaned += 1
            database["virtual_keys"].delete_one({"_id": vk["_id"]})
            logger.warning("清理无 student_id 的脏密钥：vk_id=%s", vk["_id"])
            continue
        if vk_sid not in existing_ids:
            database["virtual_keys"].delete_one({"_id": vk["_id"]})
            orphaned += 1
            logger.warning("清理孤立虚拟密钥：vk_id=%s, student_id=%s", vk.get("_id"), vk_sid)

    return orphaned


@router.get("/export")
def export_students(class_id: str | None = None, status: str | None = None, database=Depends(get_db), _=Depends(get_current_admin)):
    match_filter = {}

    if class_id:
        match_filter["class_id"] = _parse_class_id(class_id)
    if status == "active":
        match_filter["is_active"] = True
    elif status == "inactive":
        match_filter["is_active"] = False
    
    # 修复（P2）：原 list(find(...)) 把万级学生的整份文档全量载入内存——改为
    # 游标分批拉取（batch_size=500），边遍历边构建导出行；内存只保留导出行
    # 本身（行内仅导出字段，无整份文档），班级名在班级映射构建后一次性回填
    cursor = database["students"].find(match_filter).sort("class_id", ASCENDING).batch_size(500)
    rows = []
    class_ids = set()
    for s in cursor:
        if s.get("class_id"):
            class_ids.add(s["class_id"])
        rows.append({
            "class_id": s.get("class_id", ""),
            "student_id": s.get("student_id", ""),
            "name": s.get("name", ""),
            "invite_code": s.get("invite_code", ""),
            "is_active": s.get("is_active", True),
            # 修复：导出标注占位学生（批量生成邀请码、尚未激活）
            "is_placeholder": bool(s.get("is_placeholder", False)),
            "created_at": s.get("created_at"),
        })
    # 批量加载班级信息（消除 N+1）
    class_map = {}
    if class_ids:
        for c in database["classes"].find({"_id": {"$in": list(class_ids)}}):
            class_map[c["_id"]] = c.get("class_name", "")
    for row in rows:
        row["class_name"] = class_map.get(row.get("class_id"), "")
    
    class_name = ""
    if match_filter.get("class_id"):
        co = database["classes"].find_one({"_id": match_filter["class_id"]})
        class_name = co.get("class_name", "") if co else ""
    excel_data, filename = export_invite_codes(rows, class_name)
    return Response(
        excel_data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    )


@router.post("/{student_id}/reset-code")
def reset_student_code(student_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """单独重置学生邀请码。"""
    sid = _parse_student_id(student_id)
    s = database["students"].find_one({"_id": sid})
    if not s:
        raise HTTPException(404, "学生不存在")
    class_obj = database["classes"].find_one({"_id": s.get("class_id")})
    new_code = _unique_invite(database, class_obj.get("class_name", "") if class_obj else "")
    # 终审修复：同步 $inc token_version 吊销旧 JWT（与 student_auth.reset_code 对齐）。
    # 原实现仅改 invite_code + 失效认证缓存——邀请码泄露被管理员重置后，攻击者
    # 此前已登录的旧会话最长 8 小时仍有效；JWT 校验比对 token_version，
    # $inc 后所有旧 token 立即失效。
    # V5.1.1：同时清除登录会话（令牌已全部吊销，会话无人续期；与 reset-login 同口径）
    database["students"].update_one(
        {"_id": s["_id"]},
        {"$set": {"invite_code": new_code}, "$inc": {"token_version": 1},
         "$unset": {"session": ""}},
    )
    class_cache.invalidate("class:list*")  # coded 计数可能变化
    # 终审修复（P2-03）：重置凭据后失效认证缓存（同 student_auth.reset_code）
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"invite_code": new_code}


@router.post("/batch-reset-codes")
def batch_reset_codes(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量重置学生邀请码。"""
    class_id = body.get("class_id")
    student_ids = body.get("student_ids")

    sids = []
    if class_id:
        cid = _parse_class_id(class_id)
        sids = [s["_id"] for s in database["students"].find({"class_id": cid})]
    elif student_ids:
        sids = [_parse_student_id(sid) for sid in student_ids]
    else:
        raise HTTPException(400, "请提供 class_id 或 student_ids")

    if not sids:
        return {"reset": 0, "results": []}

    results = []
    for sid in sids:
        s = database["students"].find_one({"_id": sid})
        if not s:
            continue
        class_obj = database["classes"].find_one({"_id": s.get("class_id")})
        new_code = _unique_invite(database, class_obj.get("class_name", "") if class_obj else "")
        # 终审修复：批量重置同步 $inc token_version 吊销旧 JWT（同 reset_student_code）；
        # V5.1.1：同时清除登录会话
        database["students"].update_one(
            {"_id": sid},
            {"$set": {"invite_code": new_code}, "$inc": {"token_version": 1},
             "$unset": {"session": ""}},
        )
        results.append({"student_id": s.get("student_id"), "name": s.get("name"), "invite_code": new_code})

    if results:
        class_cache.invalidate("class:list*")  # coded 计数可能变化
        # 终审修复（P2-03）：批量重置凭据后失效认证缓存（同 reset_student_code）
        from routers.proxy_common import _auth_cache
        _auth_cache.invalidate_prefix("auth:")
    return {"reset": len(results), "results": results}


@router.delete("/{student_id}")
def delete_student(student_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    sid = _parse_student_id(student_id)
    s = database["students"].find_one({"_id": sid})
    if not s:
        raise HTTPException(404, "学生不存在")
    database["students"].delete_one({"_id": sid})
    database["virtual_keys"].delete_many({"student_id": s["_id"]})
    _purge_student_workspace(s["_id"])  # 一并清除网盘数据
    # 修复：级联清理提交/批改/用量/对话日志（避免孤儿数据）
    _purge_student_data(database, [sid])
    class_cache.invalidate("class:list*")  # total/active/coded 计数变化
    # 审查 P2：删除路径补认证缓存失效——原仅 toggle 路径失效，被删学生的
    # 虚拟 key 在 _auth_student 5 秒缓存窗口内仍可调用 AI 代理
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"ok": True}
