"""学生 Python 练习题库（V6.1）。

题库数据来自学校提供的《2025级Python正考题汇总》及配套程序文件夹，
生成后存放在 backend/assets/python_bank/questions.json（含题目描述、模板、
逐空答案与插图）。学生端可按知识点浏览、在线修改代码、运行并查看答案。

安全边界：
- 题库文件为只读静态资源，不接收学生写入；
- 代码执行复用 /student/run-code 的隔离沙箱与限流，本模块不直接执行代码；
- 返回给学生的题目详情不包含答案，答案需单独请求（便于前端先练后看）。
"""
import base64
import json
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_student

router = APIRouter(prefix="/student/python-bank", tags=["student-python-bank"])

_BANK_DIR = Path(__file__).resolve().parent.parent / "assets" / "python_bank"
_QUESTIONS_PATH = _BANK_DIR / "questions.json"
_IMAGES_DIR = _BANK_DIR / "images"

_bank_cache: dict | None = None
_bank_mtime: float = 0.0


def _load_bank() -> dict:
    """加载题库（按文件 mtime 缓存，升级覆盖后无需重启即可生效）。"""
    global _bank_cache, _bank_mtime
    try:
        mtime = _QUESTIONS_PATH.stat().st_mtime
    except OSError:
        raise HTTPException(503, "Python 题库文件缺失，请检查安装目录 backend/assets/python_bank/")
    if _bank_cache is None or mtime != _bank_mtime:
        try:
            data = json.loads(_QUESTIONS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise HTTPException(503, f"Python 题库加载失败：{type(e).__name__}")
        questions = data.get("questions") if isinstance(data, dict) else None
        if not isinstance(questions, list):
            raise HTTPException(503, "Python 题库格式异常")
        _bank_cache = data
        _bank_mtime = mtime
    return _bank_cache


def _find_question(qid: str) -> dict:
    if not re.fullmatch(r"q\d{1,3}", qid or ""):
        raise HTTPException(400, "非法的题目 ID")
    for q in _load_bank().get("questions") or []:
        if q.get("id") == qid:
            return q
    raise HTTPException(404, "题目不存在")


def _image_data_url(name: str) -> str:
    """题库插图 → data URL（图片很小，内联返回可避免额外鉴权端点）。"""
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", name or ""):
        return ""
    path = _IMAGES_DIR / name
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _public_item(q: dict) -> dict:
    """列表项（不含答案与模板全文）。"""
    return {
        "id": q.get("id", ""),
        "folder": q.get("folder", ""),
        "title": q.get("title", ""),
        "knowledge": q.get("knowledge", ""),
        "blank_count": len(q.get("blanks") or []),
        "has_images": bool(q.get("images")),
    }


@router.get("")
def list_python_bank(_=Depends(get_current_student)):
    """Python 练习题库列表。"""
    data = _load_bank()
    items = [_public_item(q) for q in data.get("questions") or []]
    return {"meta": data.get("meta") or {}, "count": len(items), "items": items}


@router.get("/{qid}")
def get_python_question(qid: str, _=Depends(get_current_student)):
    """题目详情（描述、模板、插图；不含答案）。"""
    q = _find_question(qid)
    return {
        "id": q.get("id", ""),
        "folder": q.get("folder", ""),
        "title": q.get("title", ""),
        "knowledge": q.get("knowledge", ""),
        "description": q.get("description", ""),
        "template": q.get("template", ""),
        "file_name": q.get("file_name", ""),
        "blank_count": len(q.get("blanks") or []),
        "images": [u for u in (_image_data_url(n) for n in q.get("images") or []) if u],
    }


@router.get("/{qid}/answer")
def get_python_answer(qid: str, _=Depends(get_current_student)):
    """参考答案与完整代码（学生主动点击「查看答案」时才请求）。"""
    q = _find_question(qid)
    blanks = q.get("blanks") or []
    code = str(q.get("template") or "")
    markers = "①②③④⑤⑥⑦⑧⑨⑩"
    for i, b in enumerate(blanks):
        if i >= len(markers):
            break
        variants = b.get("answers") or []
        # 只替换该空第一次出现的标记，保留注释中“②处只需填一个数”这类说明
        code = code.replace(markers[i], str(variants[0]) if variants else "____", 1)
    return {
        "id": q.get("id", ""),
        "title": q.get("title", ""),
        "blanks": blanks,
        "answer_code": code,
    }
