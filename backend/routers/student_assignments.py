"""学生作业：查看、提交、查看批改结果。"""
import os
import time
from pathlib import Path
from datetime import datetime
from urllib.parse import quote
from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from fastapi import APIRouter, Depends, HTTPException, Request
from database import get_db
from auth import get_current_student
from utils import make_signed_token

router = APIRouter(prefix="/student/assignments", tags=["student-assignments"])

# 审查 P1：请求体大小上限依赖（5MB，覆盖提交载荷；超大 JSON 在解析前拦截）
async def _limit_body(request: Request):
    from routers.proxy_common import _read_body_limited
    await _read_body_limited(request, 5 * 1024 * 1024)

BASE = Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"
MAX_SUBMISSION_FILES = 20
MAX_SUBMISSION_FILE_BYTES = 2 * 1024 * 1024
MAX_SUBMISSION_TOTAL_BYTES = 5 * 1024 * 1024
MAX_SUBMISSION_NOTE_CHARS = 5000
MAX_SUBMIT_COUNT = 20  # 单作业重交次数上限（防无限重交刷批改）


def _parse_due_date(value) -> datetime | None:
    """解析作业截止日期字符串；无法解析时返回 None（兼容历史自由文本，放行）。

    终审修复（时区审查 P2）：仅日期（%Y-%m-%d）原解析为当日 00:00——教师选
    "2026-08-20" 作截止日时整个 8 月 20 日当天学生都无法提交，比预期早一天。
    date-only 输入按当日 23:59:59 解释（教师预期"截止到当天结束"）。
    """
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(value).strip(), fmt)
        except ValueError:
            continue
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    except ValueError:
        return None


def _parse_object_id(value: str, label: str) -> ObjectId:
    try:
        return ObjectId(str(value))
    except (InvalidId, TypeError):
        raise HTTPException(400, f"非法的 {label}")


def _safe_student_path(student_id: str, rel: str) -> Path:
    root = (BASE / student_id).resolve()
    root.mkdir(parents=True, exist_ok=True)
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    if "\x00" in rel or any(ord(c) < 32 for c in rel):
        raise HTTPException(403, "路径非法")
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(403, "路径非法")
    return target


def _same_id(a, b) -> bool:
    return str(a or "") == str(b or "")


def _assignment_targets_student(assignment: dict, student: dict) -> bool:
    sid = str(student.get("_id") or student.get("id") or "")
    class_id = str(student.get("class_id") or "")
    target_students = assignment.get("target_student_ids") or []
    target_classes = assignment.get("target_class_ids") or []
    return (
        any(_same_id(sid, item) for item in target_students)
        or any(_same_id(class_id, item) for item in target_classes)
    )


def _is_assignment_file_path(rel_path: str, aid: str) -> bool:
    # 修复：原仅按字符串切分校验 parts[1] 后缀，路径含 ".." 时
    # （如 作业/X_{aid}/../自建目录/f.py）仍可通过，学生可提交作业目录之外的文件。
    # 先归一化真实路径（消除 "." / ".." 成分，与 _safe_student_path 的 resolve
    # 语义一致）再校验：第一段必须为"作业"，第二段目录名以 "_{aid}" 结尾。
    # 注意 Windows 的 os.path.normpath 会把 "/" 规范为 "\\"，需再次统一分隔符。
    norm = os.path.normpath(str(rel_path or "").replace("\\", "/")).strip("/")
    parts = norm.replace("\\", "/").split("/")
    return len(parts) >= 3 and parts[0] == "作业" and parts[1].endswith(f"_{aid}")


@router.get("")
def list_assignments(database=Depends(get_db), s: dict = Depends(get_current_student)):
    """学生作业列表（根据网盘中的作业目录识别）。"""
    ws = BASE / s["id"] / "作业"
    items = []
    if ws.exists():
        # 修复：消除 N+1——先收集全部作业目录与 aid，再两次 $in 批量查
        # submissions 与 gradings（原每作业目录 2 次查询，2N 次 DB 往返）
        dirs = [d for d in sorted(ws.iterdir(), reverse=True) if d.is_dir()]
        aids = [(d.name.rsplit("_", 1)[-1] if "_" in d.name else d.name) for d in dirs]
        sub_map = {
            sub["assignment_id"]: sub
            for sub in database["submissions"].find({
                "assignment_id": {"$in": aids},
                "student_id": s["id"],
            })
        }
        sub_ids = [str(sub["_id"]) for sub in sub_map.values()]
        grading_map = {
            g["submission_id"]: g
            for g in database["gradings"].find({"submission_id": {"$in": sub_ids}})
        }

        for d, aid in zip(dirs, aids):
            readme = d / "题目.md"
            title = d.name
            desc = ""
            due = ""
            if readme.exists():
                # 终审五批（P3）：题目.md 读取容错——教师上传的非 UTF-8 内容
                # （GBK 等）read_text 抛 UnicodeDecodeError → 学生作业列表 500；
                # 读取失败回落空描述，不影响列表
                try:
                    content = readme.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    content = ""
                for line in content.splitlines():
                    if line.startswith("# "):
                        title = line[2:]
                    elif line.startswith("截止日期："):
                        due = line[5:]

            # 从批量预加载的映射中取提交/批改记录
            sub = sub_map.get(aid)
            grading = grading_map.get(str(sub["_id"])) if sub else None

            items.append({
                    "id": aid,
                    "title": title,
                    "description": desc,
                    "due_date": due,
                    "path": str(d.relative_to(BASE / s["id"])).replace("\\", "/"),  # 从网盘根目录算，含"作业/"前缀
                    "status": sub["status"] if sub else "pending",
                    "submitted_at": sub.get("submitted_at") if sub else None,
                    "grading": {
                        "score": grading.get("score", 0),
                        "comment": grading.get("comment", ""),
                        "is_ai_assisted": grading.get("is_ai_assisted", False),
                        "is_excellent": grading.get("is_excellent", False),
                        "graded_at": grading.get("graded_at"),
                        "graded_by": grading.get("graded_by", ""),
                        # 修复：重交后旧批改标记 superseded，前端提示"已重交，待重新批改"
                        "superseded": grading.get("superseded", False),
                    } if grading else None,
                })
    return items


@router.get("/{aid}/question")
def get_question(aid: str, database=Depends(get_db), s: dict = Depends(get_current_student)):
    """查看已发布作业的题目（含图片附件的临时访问 URL）。

    V6.1：主观题与客观题共用。附件 URL 使用 30 分钟短效签名令牌，
    仅为当前作业的附件签发，学生无需管理员权限即可查看题图。
    """
    aid_oid = _parse_object_id(aid, "assignment_id")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment or assignment.get("status") != "published":
        raise HTTPException(404, "作业不存在或未发布")
    if not _assignment_targets_student(assignment, s):
        raise HTTPException(403, "该作业未分配给当前学生")

    image_exts = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
    items = []
    urls = {}
    for att in assignment.get("attachments") or []:
        fid = str(att.get("id") or "")
        name = str(att.get("name") or "")
        if not fid:
            continue
        ext = Path(name).suffix.lower()
        token = make_signed_token("attach", {"f": fid, "t": int(time.time())})
        url = f"/admin/assignments/attachment/{quote(fid, safe='')}/public-raw?token={token}"
        is_image = ext in image_exts
        items.append({"id": fid, "name": name, "is_image": is_image, "url": url})
        if is_image:
            urls[fid] = url

    return {
        "id": aid,
        "title": assignment.get("title", ""),
        "description": assignment.get("description", ""),
        "assignment_type": assignment.get("assignment_type", "programming"),
        "due_date": assignment.get("due_date", ""),
        "attachments": items,
        "image_urls": urls,
        "template_files": [{"name": tf.get("name", "")} for tf in assignment.get("template_files") or []],
    }


@router.post("/{aid}/submit", dependencies=[Depends(_limit_body)])
def submit_assignment(aid: str, body: dict, database=Depends(get_db), s: dict = Depends(get_current_student)):
    """提交作业（从网盘选择文件提交）。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment or assignment.get("status") != "published":
        raise HTTPException(404, "作业不存在或未发布")

    if not _assignment_targets_student(assignment, s):
        raise HTTPException(403, "该作业未分配给当前学生")

    files = body.get("files", [])
    if not isinstance(files, list) or not files:
        raise HTTPException(400, "请选择要提交的文件")
    if len(files) > MAX_SUBMISSION_FILES:
        raise HTTPException(400, f"单次最多提交 {MAX_SUBMISSION_FILES} 个文件")
    note = str(body.get("note", ""))[:MAX_SUBMISSION_NOTE_CHARS]

    student = database["students"].find_one({"_id": ObjectId(s["id"])})
    class_id = str(student["class_id"]) if student and student.get("class_id") else ""

    # 读取实际文件内容
    file_contents = []
    total_bytes = 0
    for f in files:
        if not isinstance(f, dict):
            raise HTTPException(400, "files 项格式错误")
        file_path = str(f.get("path", ""))
        if not _is_assignment_file_path(file_path, aid):
            raise HTTPException(403, "只能提交当前作业目录中的文件")
        target = _safe_student_path(s["id"], file_path)
        if not target.exists() or not target.is_file():
            raise HTTPException(404, f"文件不存在: {file_path}")
        try:
            size = target.stat().st_size
        except OSError:
            raise HTTPException(400, f"无法读取文件: {file_path}")
        if size > MAX_SUBMISSION_FILE_BYTES:
            raise HTTPException(400, f"单个提交文件不能超过 {MAX_SUBMISSION_FILE_BYTES // (1024 * 1024)}MB")
        total_bytes += size
        if total_bytes > MAX_SUBMISSION_TOTAL_BYTES:
            raise HTTPException(400, f"提交文件总大小不能超过 {MAX_SUBMISSION_TOTAL_BYTES // (1024 * 1024)}MB")
        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise HTTPException(400, f"仅支持提交 UTF-8 文本文件: {file_path}")
        except OSError:
            raise HTTPException(400, f"无法读取文件: {file_path}")
        file_contents.append({"name": target.name, "path": file_path, "content": content})

    now = datetime.now()

    # ── 截止日期校验（修复：due_date 此前仅为展示字符串，截止后仍可提交）──
    due = _parse_due_date(assignment.get("due_date", ""))
    if due is not None and now > due:
        raise HTTPException(403, f"作业已截止（截止时间 {due.strftime('%Y-%m-%d %H:%M')}），无法再提交")

    existing = database["submissions"].find_one({
        "assignment_id": aid,
        "student_id": s["id"],
    })

    if existing:
        # 重交次数上限（修复：原无上限，可无限重交刷批改）。
        # 修复（P2）：submit_count 占位与内容写入原子化——原两阶段（$inc 占位
        # → 读回校验 → 超限回滚 → 再 $set 内容）存在窗口：占位成功后 $set
        # 失败（DB 异常）时计数已 +1 而内容未更新，下次重交配额错乱且并发
        # 下仍有窄竞态。改为单条 find_one_and_update 原子操作：过滤条件
        # submit_count < MAX_SUBMIT_COUNT（不满足返回 None 直接拒绝，超限
        # 并发请求也只有一份成功），同次更新内完成计数 +1 与内容写入，
        # 无回滚路径、无双写窗口。
        if existing.get("submit_count", 1) >= MAX_SUBMIT_COUNT:
            raise HTTPException(403, f"重交次数已达上限（{MAX_SUBMIT_COUNT} 次），请联系教师解锁")
        # 重交：保留首次提交时间，记录重交时间
        sub_doc = {
            "assignment_id": aid,
            "student_id": s["id"],
            "class_id": class_id,
            "files": file_contents,
            "note": note,
            "status": "submitted",
            "submitted_at": now,
            "first_submitted_at": existing.get("first_submitted_at") or existing.get("submitted_at"),
            "resubmitted": True,
            "resubmitted_at": now,
        }
        updated = database["submissions"].find_one_and_update(
            {"_id": existing["_id"], "submit_count": {"$lt": MAX_SUBMIT_COUNT}},
            {"$inc": {"submit_count": 1}, "$set": sub_doc},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise HTTPException(403, f"重交次数已达上限（{MAX_SUBMIT_COUNT} 次），请联系教师解锁")
        sub_id = str(existing["_id"])
    else:
        sub_doc = {
            "assignment_id": aid,
            "student_id": s["id"],
            "class_id": class_id,
            "files": file_contents,
            "note": note,
            "status": "submitted",
            "submitted_at": now,
            "first_submitted_at": now,
            "resubmitted": False,
            "submit_count": 1,
        }
        # 首次提交：upsert 原子创建（修复并发双击/双标签页重复提交——
        # 原 insert_one 在并发下被 (assignment_id, student_id) 唯一索引拦截
        # 抛未捕获的 DuplicateKeyError 导致 500）
        database["submissions"].update_one(
            {"assignment_id": aid, "student_id": s["id"]},
            {"$setOnInsert": sub_doc},
            upsert=True,
        )
        sub = database["submissions"].find_one({"assignment_id": aid, "student_id": s["id"]})
        sub_id = str(sub["_id"])

    # 修复：重交不再删除批改记录（原 delete_one 会静默销毁教师/AI 的评分成果）。
    # 旧批改保留并标记 superseded，由教师重新批改后自动解除标记。
    database["gradings"].update_one(
        {"submission_id": sub_id},
        {"$set": {"superseded": True, "superseded_at": now}},
    )

    return {"ok": True, "submission_id": sub_id}


@router.get("/{aid}/result")
def get_result(aid: str, database=Depends(get_db), s: dict = Depends(get_current_student)):
    """查看批改结果。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment or not _assignment_targets_student(assignment, s):
        raise HTTPException(404, "作业不存在")
    sub = database["submissions"].find_one({
        "assignment_id": aid,
        "student_id": s["id"],
    })
    if not sub:
        raise HTTPException(404, "未提交")

    grading = database["gradings"].find_one({"submission_id": str(sub["_id"])})
    return {
        "submission": {
            "id": str(sub["_id"]),
            "status": sub.get("status", "submitted"),
            "files": sub.get("files", []),
            "note": sub.get("note", ""),
            "submitted_at": sub.get("submitted_at"),
            "first_submitted_at": sub.get("first_submitted_at"),
            "resubmitted": sub.get("resubmitted", False),
            "resubmitted_at": sub.get("resubmitted_at"),
            "submit_count": sub.get("submit_count", 1),
        },
        "grading": {
            "score": grading.get("score", 0),
            "rubric": grading.get("rubric", {}),
            "comment": grading.get("comment", ""),
            "is_ai_assisted": grading.get("is_ai_assisted", False),
            "is_excellent": grading.get("is_excellent", False),
            "graded_at": grading.get("graded_at"),
            "ai_score": grading.get("ai_score"),
            "ai_comment": grading.get("ai_comment"),
            "ai_suggestions": grading.get("ai_suggestions", []),
            # 填空题规则化自动批改：逐空明细（blank_N: {label, student_answer, ...}）
            "ai_rubric": grading.get("ai_rubric", {}),
            "graded_by": grading.get("graded_by", ""),
            # 修复：重交后旧批改标记 superseded，前端提示"已重交，待重新批改"
            "superseded": grading.get("superseded", False),
        } if grading else None,
    }
