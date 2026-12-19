"""教师端：从 Python 题库挑选题目布置作业（V6.2）。

与「学生端 Python 题库」共用 backend/assets/python_bank/questions.json：
- 学生题库用于自主练习；
- 本接口把选中的题目快照成正式作业（描述、模板、逐空答案、公式/插图附件）。
"""
import re
import secrets
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_admin
from cache import assignment_cache
from database import get_db
from services import python_bank_meta as bank_meta
from services import python_practice as practice
from utils import mime_type

from .admin_assignments_common import (
    ATTACH_DIR, _coerce_safe_filename, _safe_attachment_path,
)
from .admin_assignments_crud import _normalize_assignment_payload, _publish_assignment_core
from .student_python_bank import _load_bank

router = APIRouter(prefix="/admin/python-bank", tags=["admin-python-bank"])

_IMG_DIR = Path(__file__).resolve().parent.parent / "assets" / "python_bank" / "images"


def _new_aid(name: str) -> str:
    safe = _coerce_safe_filename(name, "image.png")
    return f"{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{secrets.token_hex(4)}_{safe}"


def _public_item(q: dict) -> dict:
    meta = bank_meta.question_meta(q)
    return {
        **meta,
        "blank_count": len(q.get("blanks") or []),
        "has_images": bool(q.get("images")),
        "has_tables": "| --- |" in (q.get("description") or ""),
    }


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def default_scores(n: int) -> list[float]:
    """默认分值方案（与教师熟悉的 10 分制一致）。

    2 空：5/5；3 空：3/3/4；4 空：2.5×4；其它空数：10 分均分（尾差补到最后）。
    1 空给 10 分；0 空返回空列表。
    """
    if n <= 0:
        return []
    if n == 1:
        return [10.0]
    if n == 2:
        return [5.0, 5.0]
    if n == 3:
        return [3.0, 3.0, 4.0]
    if n == 4:
        return [2.5, 2.5, 2.5, 2.5]
    base = round(10.0 / n, 2)
    out = [base] * n
    out[-1] = round(10.0 - base * (n - 1), 2)
    return out


def _safe_scores(value, n: int) -> list[float] | None:
    if not isinstance(value, list) or len(value) != n:
        return None
    out = []
    for v in value:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        out.append(max(0.5, min(round(f, 2), 50.0)))
    return out


@router.get("")
def list_bank(_=Depends(get_current_admin)):
    data = _load_bank()
    items = [_public_item(q) for q in data.get("questions") or []]
    return {"meta": data.get("meta") or {}, "count": len(items), "items": items}


@router.get("/analytics")
def bank_analytics(class_id: str = "", days: int = 30, database=Depends(get_db),
                   _=Depends(get_current_admin)):
    """Python 题库学情分析：知识点掌握度、难度分层进度、错题最多题目与学生明细。

    class_id 留空=全校；days=最近练习统计窗口（1~365，默认 30）。
    """
    class_id = str(class_id or "").strip()
    if len(class_id) > 64:
        raise HTTPException(400, "非法的班级 ID")
    questions = _load_bank().get("questions") or []
    return practice.get_teacher_analytics(database, questions, class_id=class_id, days=days)


@router.get("/students/{sid}")
def student_practice_detail(sid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """教师查看单个学生的题库练习详情（掌握/错题/最近练习记录）。"""
    try:
        oid = ObjectId(sid)
    except (InvalidId, TypeError):
        raise HTTPException(400, "非法的学生 ID")
    stu = database["students"].find_one({"_id": oid})
    if not stu:
        raise HTTPException(404, "学生不存在")
    cls = database["classes"].find_one({"_id": stu.get("class_id")})
    student = {
        "id": str(stu["_id"]),
        "student_id": stu.get("student_id", ""),
        "student_no": stu.get("student_id", ""),
        "name": stu.get("name", ""),
        "class_id": str(stu.get("class_id") or ""),
        "class_name": (cls or {}).get("class_name", ""),
    }
    questions = _load_bank().get("questions") or []
    dash = practice.get_student_dashboard(database, student, questions)
    return {"student": student, **dash}


@router.post("/create-assignments")
def create_from_bank(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """把选中的题库题目生成作业（可立即发布）。

    body: {folders: [...], class_ids: [...], due_date: "", publish: false,
           score_mode: auto|uniform|custom,
           uniform_score: 2, blank_scores: [..], per_question_scores: {folder: [..]}}
    """
    folders = body.get("folders") or []
    if not isinstance(folders, list) or not folders:
        raise HTTPException(400, "请至少选择一道题")
    if len(folders) > 100:
        raise HTTPException(400, "单次最多布置 100 道题")
    folders = list(dict.fromkeys(str(f).strip() for f in folders if str(f).strip()))
    if not folders:
        raise HTTPException(400, "请至少选择一道题")
    if len(folders) > 100:
        raise HTTPException(400, "单次最多布置 100 道题")
    # V6.2.1：分值方案——默认按空数自动匹配（2空5/5、3空3/3/4、4空2.5×4、
    # 其它均分10），也支持统一每空或逐题逐空自定义。
    score_mode = str(body.get("score_mode") or ("uniform" if "score_per_blank" in body else "auto"))
    if score_mode not in ("auto", "uniform", "custom"):
        score_mode = "auto"
    try:
        uniform_score = float(body.get("uniform_score") or body.get("score_per_blank") or 2)
    except (TypeError, ValueError):
        uniform_score = 2
    uniform_score = max(0.5, min(round(uniform_score, 2), 50.0))
    per_question = body.get("per_question_scores") or {}
    if not isinstance(per_question, dict):
        per_question = {}
    global_scores = body.get("blank_scores")
    publish = _to_bool(body.get("publish"))
    class_ids_raw = body.get("class_ids")
    if class_ids_raw is None:
        class_ids_raw = []
    if not isinstance(class_ids_raw, list):
        raise HTTPException(400, "接收班级列表格式错误")
    class_ids = list(dict.fromkeys(str(x).strip() for x in class_ids_raw if str(x).strip()))
    if len(class_ids) > 200 or any(len(x) > 64 for x in class_ids):
        raise HTTPException(400, "接收班级列表过大或格式错误")
    if publish and not class_ids:
        raise HTTPException(400, "立即发布需要先选择接收班级")

    bank = {str(q.get("folder")): q for q in _load_bank().get("questions") or []}
    missing = [f for f in folders if f not in bank]
    if missing:
        raise HTTPException(400, "题库中不存在文件夹：" + "、".join(missing[:10]))
    empty = [f for f in folders if not (bank[f].get("blanks") or [])]
    if empty:
        raise HTTPException(400, "以下题目没有可填空答案，无法布置为填空题：" + "、".join(empty[:10]))

    created, published, failures = [], 0, []
    for folder in folders:
        q = bank[folder]
        # 复制题库插图 → 作业附件
        attachments = []
        for i, img_name in enumerate(q.get("images") or []):
            src = _IMG_DIR / img_name
            if not src.is_file():
                continue
            fid = _new_aid(img_name)
            ATTACH_DIR.mkdir(parents=True, exist_ok=True)
            dst = _safe_attachment_path(fid)
            dst.write_bytes(src.read_bytes())
            attachments.append({
                "id": fid,
                "name": img_name,
                "size": dst.stat().st_size,
                "mime": mime_type(img_name),
                "url": f"/admin/assignments/attachment/{quote(fid, safe='')}",
            })

        desc = str(q.get("description") or "")
        if attachments:
            img_md = "\n\n".join(
                f'![题图 {i + 1}](attachment:{quote(a["id"], safe="")})'
                for i, a in enumerate(attachments))
            if "（见下图）" in desc:
                desc = desc.replace("（见下图）", "\n\n" + img_md + "\n\n", 1)
                desc = re.sub(r"\n{3,}", "\n\n", desc)
                desc = re.sub(r"\n\n[，,]\s*", "\n\n", desc).strip()
            else:
                desc = desc.rstrip() + "\n\n" + img_md

        blanks = q.get("blanks") or []
        n_blanks = len(blanks)
        scores = None
        if isinstance(per_question.get(folder), list):
            scores = _safe_scores(per_question.get(folder), n_blanks)
        if scores is None and score_mode == "uniform":
            scores = [uniform_score] * n_blanks
        if scores is None and score_mode == "custom":
            scores = _safe_scores(global_scores, n_blanks)
        if scores is None:
            scores = default_scores(n_blanks)
        fill_items = []
        for i, b in enumerate(blanks):
            ans = b.get("answers") or []
            fill_items.append({
                "key": f"blank_{i + 1}",
                "answer": str(ans[0]) if ans else "",
                "score": scores[i] if i < len(scores) else 2,
                "alt_answers": [str(x) for x in ans[1:]],
            })

        raw = {
            "title": f"Python练习：{q.get('title') or folder}",
            "description": desc,
            "due_date": body.get("due_date") or "",
            "target_class_ids": class_ids,
            "target_student_ids": [],
            "template_files": [{"name": q.get("file_name") or "answer.py",
                                "content": q.get("template") or ""}],
            "reference_solution": "",
            "excellent_threshold": 80,
            "excellent_threshold_mode": "percent",
            "assignment_type": "fill_blank",
            "fill_blank_items": fill_items,
            "max_score": None,
            "attachments": attachments,
        }
        payload = _normalize_assignment_payload(raw)
        payload.update({
            "status": "draft", "created_by": "admin", "created_at": datetime.now(),
            "source_bank_id": q.get("id", ""),
        })
        res = database["assignments"].insert_one(payload)
        aid = res.inserted_id
        payload["_id"] = aid
        created.append({"id": str(aid), "title": payload["title"],
                        "total_score": round(sum(scores), 2)})
        if publish:
            try:
                _publish_assignment_core(payload, aid, database)
                published += 1
            except HTTPException as e:
                failures.append({"id": str(aid), "title": payload["title"], "error": str(e.detail)})
            except Exception as e:
                failures.append({"id": str(aid), "title": payload["title"], "error": type(e).__name__})

    assignment_cache.invalidate_prefix("assignment:list:")
    return {"ok": not failures, "created": created, "published": published,
            "failures": failures, "total": len(created)}
