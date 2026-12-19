"""学生 Python 练习题库（V6.1）。

题库数据来自学校提供的《2025级Python正考题汇总》及配套程序文件夹，
生成后存放在 backend/assets/python_bank/questions.json（含题目描述、模板、
逐空答案与插图）。学生端可按知识点浏览、在线修改代码、运行并查看答案。

安全边界：
- 题库文件为只读静态资源，不接收学生写入；
- 代码执行复用 /student/run-code 的隔离沙箱与限流，本模块不直接执行代码；
- 返回给学生的题目详情不包含答案，答案需单独请求（便于前端先练后看）。
"""
import asyncio
import base64
import json
import re
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from auth import get_current_student
from database import get_db
from services import python_bank_meta as bank_meta
from services import python_practice as practice

router = APIRouter(prefix="/student/python-bank", tags=["student-python-bank"])

_BANK_DIR = Path(__file__).resolve().parent.parent / "assets" / "python_bank"
_QUESTIONS_PATH = _BANK_DIR / "questions.json"
_IMAGES_DIR = _BANK_DIR / "images"

_bank_cache: dict | None = None
_bank_mtime: float = 0.0

# 练习自测/看答案的轻量限流（按学生每分钟；防止循环请求写库膨胀与刷接口）
_rl_lock = threading.Lock()
_rl_buckets: dict[tuple[str, str, int], int] = {}


def _sync_rate_limit(sid: str, kind: str, max_per_min: int) -> None:
    now = int(time.time() // 60)
    key = (str(sid or ""), kind, now)
    with _rl_lock:
        if len(_rl_buckets) > 4096:
            _rl_buckets.clear()
        count = _rl_buckets.get(key, 0) + 1
        _rl_buckets[key] = count
    if count > max_per_min:
        raise HTTPException(429, f"操作过于频繁，每分钟最多 {max_per_min} 次，请稍后再试")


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
    meta = bank_meta.question_meta(q)
    return {
        **meta,
        "blank_count": len(q.get("blanks") or []),
        "file_name": q.get("file_name", ""),
        "has_images": bool(q.get("images")),
    }


@router.get("")
def list_python_bank(_=Depends(get_current_student), difficulty: int = 0, knowledge: str = ""):
    """Python 练习题库列表（可按难度 / 知识点筛选）。"""
    data = _load_bank()
    questions = data.get("questions") or []
    items = [_public_item(q) for q in questions]
    if difficulty in (1, 2, 3):
        items = [it for it in items if it.get("difficulty") == difficulty]
    kw = (knowledge or "").strip()
    if kw:
        items = [it for it in items
                 if kw in (it.get("knowledge_points") or [])
                 or kw in (it.get("knowledge_names") or [])
                 or kw in (it.get("knowledge") or "")]
    return {"meta": data.get("meta") or {}, "count": len(items), "items": items}


@router.get("/graph")
def get_knowledge_graph(_=Depends(get_current_student)):
    """知识点图谱（节点、先修关系与难度标签）。"""
    return bank_meta.graph_public()


@router.get("/dashboard")
def get_practice_dashboard(s: dict = Depends(get_current_student), database=Depends(get_db)):
    """学生练习看板：知识点掌握度、难度进度、错题本与最近练习记录。"""
    questions = _load_bank().get("questions") or []
    return practice.get_student_dashboard(database, s, questions)


@router.post("/ai-flowchart")
async def ai_assisted_flowchart(body: dict, s: dict = Depends(get_current_student),
                               database=Depends(get_db)):
    """静态 AST 无法画流程图时，调用后台模型做 AI 辅助绘制（限 5 次/分钟）。"""
    code = body.get("code", "") if isinstance(body, dict) else ""
    if not isinstance(code, str) or not code.strip():
        raise HTTPException(400, "代码不能为空")
    if len(code) > 50_000:
        raise HTTPException(400, "代码过长（最大 50000 字符）")
    raw_err = body.get("error", "") if isinstance(body, dict) else ""
    error = str(raw_err)[:300] if isinstance(raw_err, str) else ""
    qid = body.get("qid", "") if isinstance(body, dict) else ""
    description = ""
    title = ""
    if qid:
        if not isinstance(qid, str) or not re.fullmatch(r"q\d{1,3}", qid):
            raise HTTPException(400, "非法的题目 ID")
        q = _find_question(qid)
        title = str(q.get("title") or "")
        description = str(q.get("description") or "")
    from services.ai_flowchart import (
        generate_ai_flowchart, validate_ai_flowchart_code,
        _AI_FLOW_EXECUTOR, try_enter_ai_flow, leave_ai_flow,
    )
    blocked = validate_ai_flowchart_code(code)
    if blocked:
        raise HTTPException(400, blocked)
    # 服务端确认静态 AST 确实无法绘制，防止绕过前端用合法代码刷模型额度
    try:
        from services.python_flowchart import build_flowchart
        static = build_flowchart(code)
        if static.get("ok") and not str(error or "").strip():
            raise HTTPException(400, "该代码可直接生成流程图，无需 AI 辅助绘制")
    except HTTPException:
        raise
    except Exception:
        pass
    if not try_enter_ai_flow():
        raise HTTPException(429, "AI 辅助绘制当前较忙，请稍后重试")
    minute_key = None
    hour_key = None
    sid = str(s.get("id") or s.get("_id") or "")

    async def _rollback_quota():
        from routers.proxy_common import _rollback_rate_limit, _rollback_hourly_limit
        if minute_key is not None:
            try:
                await _rollback_rate_limit(database, sid, minute_key, kind="ai_flow")
            except Exception:
                pass
        if hour_key is not None:
            try:
                await _rollback_hourly_limit(database, sid, hour_key, kind="ai_flow")
            except Exception:
                pass

    try:
        from routers.proxy_common import _check_rate_limit, _check_hourly_limit
        minute_key = await _check_rate_limit(database, sid, max_rpm=5, kind="ai_flow")
        try:
            hour_key = await _check_hourly_limit(database, sid, kind="ai_flow")
        except Exception:
            await _rollback_quota()
            raise
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                _AI_FLOW_EXECUTOR, generate_ai_flowchart, database, code, error, description, title)
        except HTTPException:
            # 如上游地址校验失败（未实际调用模型）：归还配额
            await _rollback_quota()
            raise
        except Exception:
            await _rollback_quota()
            raise HTTPException(503, "AI 辅助绘制暂时不可用，请稍后重试")
        if not res.get("ok"):
            detail = str(res.get("error") or "AI 辅助绘制失败")
            busy = any(k in detail for k in ("没有可用", "繁忙", "暂时不可用"))
            # 仅“未配置模型/前置校验拒绝”这类未发生模型调用的情况归还配额；
            # 上游失败、坏 JSON 等已消耗模型调用，保留计数防止无限重试刷额度
            if res.get("rejected") or "没有可用" in detail:
                await _rollback_quota()
            raise HTTPException(503 if busy else 400, detail)
        return {"ok": True, "flowchart": res["flowchart"], "model": res.get("model", "")}
    finally:
        leave_ai_flow()


@router.get("/{qid}")
def get_python_question(qid: str, _=Depends(get_current_student)):
    """题目详情（描述、模板、插图；不含答案）。"""
    q = _find_question(qid)
    e = bank_meta.enrich_question(q)
    return {
        "id": e.get("id", ""),
        "folder": e.get("folder", ""),
        "title": e.get("title", ""),
        "knowledge": e.get("knowledge", ""),
        "knowledge_points": e.get("knowledge_points", []),
        "knowledge_names": e.get("knowledge_names", []),
        "difficulty": e.get("difficulty", 1),
        "difficulty_label": e.get("difficulty_label", "基础"),
        "difficulty_stars": e.get("difficulty_stars", "★☆☆"),
        "difficulty_color": e.get("difficulty_color", "#16a34a"),
        "description": q.get("description", ""),
        "template": q.get("template", ""),
        "file_name": q.get("file_name", ""),
        "blank_count": len(q.get("blanks") or []),
        "images": [u for u in (_image_data_url(n) for n in q.get("images") or []) if u],
    }


@router.post("/{qid}/check")
def check_python_answer(qid: str, body: dict, s: dict = Depends(get_current_student),
                        database=Depends(get_db)):
    """练习自测：提取每空学生答案并与参考答案比对，记录练习留痕。"""
    q = _find_question(qid)
    _sync_rate_limit(str(s.get("id") or s.get("_id") or ""), "python_check", 30)
    code = body.get("code", "") if isinstance(body, dict) else ""
    if not isinstance(code, str):
        raise HTTPException(400, "代码必须为字符串")
    if len(code) > 50_000:
        raise HTTPException(400, "代码过长（最大 50000 字符）")
    if len(code) > 20_000:
        code = code[:20_000]
    grade = practice.grade_python_question(q, code)
    if not grade.get("ok"):
        raise HTTPException(400, grade.get("error") or "自测判分失败")
    prog = practice.record_attempt(database, s, q, "check", code=code, grade=grade)
    out = dict(grade)
    out["id"] = q.get("id", "")
    out["title"] = q.get("title", "")
    out["progress"] = prog
    return out


def _build_answer(q: dict) -> dict:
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


@router.post("/{qid}/answer-view")
def view_python_answer(qid: str, s: dict = Depends(get_current_student), database=Depends(get_db)):
    """学生主动点击「查看答案」：返回答案并记录看过答案（不直接算掌握）。"""
    q = _find_question(qid)
    _sync_rate_limit(str(s.get("id") or s.get("_id") or ""), "python_answer", 20)
    out = _build_answer(q)
    prog = practice.record_attempt(database, s, q, "view_answer")
    out["progress"] = prog
    return out


@router.get("/{qid}/answer")
def get_python_answer(qid: str, s: dict = Depends(get_current_student), database=Depends(get_db)):
    """参考答案与完整代码（兼容旧接口；同样记录看过答案，防止绕过留痕）。"""
    q = _find_question(qid)
    _sync_rate_limit(str(s.get("id") or s.get("_id") or ""), "python_answer", 20)
    out = _build_answer(q)
    out["progress"] = practice.record_attempt(database, s, q, "view_answer")
    return out
