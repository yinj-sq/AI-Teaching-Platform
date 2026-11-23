"""作业管理 - 提交查看 / 人工批改 / AI 批改（原 admin_assignments.py 拆分）。"""
import json
import math
import re
import threading
from datetime import datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request

from config import settings
from database import get_db
from auth import get_current_admin
from utils import resolve_chat_url, UPSTREAM_USER_AGENT
from services.fill_blank_grading import grade_fill_blank_assignment
from .proxy_common import _looks_like_quota_error, _validate_upstream_url
from .admin_assignments_common import (
    logger, _parse_object_id, _to_oid, _out_grading, _calc_max_score,
    _submission_unchanged, _calc_excellent_threshold,
)
# 修复（P2）：统计 TTL 缓存写后失效——批改是统计（优秀数/均分/得分分布）的
# 上游数据源，批改落库后不清缓存会让教师看到最多 30s 的陈旧统计。
from .admin_assignments_crud import _stats_cache

router = APIRouter(prefix="/admin/assignments", tags=["admin-assignments"])

# 修复（V4.4.3）：AI 批改并发上限（线程级信号量，单评与批量共享）——
# 批量任务与教师逐份单评均在线程池中直接 httpx 打上游，若不限流会绕过排队
# 系统/MAX_UPSTREAM_CONCURRENT，与学生在线流量叠加打爆聚合平台。
# 上限 = max(1, MAX_UPSTREAM_CONCURRENT/4)，封顶 4（在线流量保留 3/4 以上）。
# 信号量在 _ai_do_grade 调上游前获取，所有入口（单评 / 批量）统一受控。
# 终审修复（V4.4.7）：原 import 时固化——MAX_UPSTREAM_CONCURRENT 配置缺失/
# 非法（int() 抛 ValueError）时整个模块导入失败（批量批改功能直接不可用），
# 且运行期调整配置不生效。改为惰性创建：首次使用（_ai_do_grade 调上游前）
# 读取当前配置；创建失败时用保守默认值（2），不阻断功能。
_ai_grade_sem: "threading.Semaphore | None" = None
_ai_grade_sem_lock = threading.Lock()


# 请求体大小上限依赖（P3）：人工批改/AI 单评/批量批改均接收 body: dict，
# 原无大小限制（超大 JSON 可打挂 worker）。以依赖方式挂载（参考
# student_notebook._limit_body），不改动端点签名（测试直接调用需 body 参数）。
async def _limit_body(request: Request):
    from .proxy_common import _read_body_limited
    await _read_body_limited(request, 2 * 1024 * 1024)


def _get_ai_grade_sem() -> threading.Semaphore:
    """惰性获取 AI 批改并发信号量（首次使用时按当前配置创建，失败用保守默认 2）。"""
    global _ai_grade_sem
    if _ai_grade_sem is not None:
        return _ai_grade_sem
    with _ai_grade_sem_lock:
        if _ai_grade_sem is not None:
            return _ai_grade_sem
        try:
            limit = int(settings.MAX_UPSTREAM_CONCURRENT or 20)
        except (TypeError, ValueError):
            limit = 20
        _ai_grade_sem = threading.Semaphore(max(1, min(4, limit // 4)))
        return _ai_grade_sem


def _post_ai_limited(url: str, *, json_body: dict, headers: dict, timeout: float,
                     max_bytes: int = 4 * 1024 * 1024):
    """流式 POST 并读取响应体，限制大小（V4.4.7：AI 批改整块响应此前无上限，
    上游返回超大响应时 httpx.post 全量读入内存可打爆 worker）。

    与 proxy_media._post_json_limited 同构：Content-Length 预检 + 流式截断；
    超限返回 (resp, b"") 由调用方按失败处理（响应体已关闭，连接回收）。
    返回 (resp, body_bytes)；resp.status_code/headers 仍可读（客户端已回收）。
    """
    import httpx as _h
    # 终审二十二批：自建客户端同样携带统一上游 UA——Cloudflare 托管的中转站
    # （TaBiAI 等）按 UA 黑名单拦截 python-httpx 默认标识（403 error code 1010），
    # 共享池已带（proxy_common._get_shared_client），评分路径此前漏网
    # （httpx 默认 UA → 自定义模型评分必 403），本客户端补齐。
    with _h.Client(timeout=timeout, headers={"User-Agent": UPSTREAM_USER_AGENT}) as _client:
        req = _client.build_request("POST", url, json=json_body, headers=headers)
        resp = _client.send(req, stream=True)
        try:
            clen = resp.headers.get("content-length")
            if clen and clen.isdigit() and int(clen) > max_bytes:
                resp.close()  # 超限直接关闭，连接立即回收
                return resp, b""
            total = 0
            chunks = []
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    resp.close()  # 同上
                    return resp, b""
                chunks.append(chunk)
            body = b"".join(chunks)
            # 回填 _content：stream 模式下 iter_bytes 不会填充 .content，
            # 不回填则调用方 resp.json()/resp.text 抛 ResponseNotRead
            try:
                resp._content = body  # type: ignore[attr-defined]
            except Exception:
                pass
            return resp, body
        except Exception:
            resp.close()
            raise


@router.get("/{aid}/submissions")
def list_submissions(aid: str, class_id: str = "", database=Depends(get_db), _=Depends(get_current_admin)):
    """查看某作业的所有提交（支持班级筛选）。"""
    _parse_object_id(aid, "assignment_id")
    if class_id:
        _parse_object_id(class_id, "class_id")
    q = {"assignment_id": aid}
    # 修复（P2）：班级筛选下推 Mongo——原先全量 find 再在 Python 侧
    # `if class_id and cid != class_id: continue` 过滤，班级提交量大时
    # 白白拉回全部文档；class_id 有效时并入查询条件（与导出端口径一致）
    if class_id:
        q["class_id"] = class_id
    subs = list(database["submissions"].find(q).sort("submitted_at", -1))
    if not subs:
        return []

    # 批量预加载关联数据，消除 N+1 查询
    student_ids = [oid for oid in (_to_oid(s.get("student_id")) for s in subs) if oid is not None]
    class_ids = [oid for oid in (_to_oid(s.get("class_id")) for s in subs) if oid is not None]
    sub_ids = [str(s["_id"]) for s in subs]

    student_map = {}
    for st in database["students"].find({"_id": {"$in": student_ids}}):
        student_map[str(st["_id"])] = st

    class_map = {}
    for cl in database["classes"].find({"_id": {"$in": class_ids}}):
        class_map[str(cl["_id"])] = cl

    grading_map = {}
    for g in database["gradings"].find({"submission_id": {"$in": sub_ids}}):
        grading_map[g["submission_id"]] = g

    result = []
    for sub in subs:
        sid = sub.get("student_id", "")
        student = student_map.get(sid)
        cid = sub.get("class_id", "")
        class_obj = class_map.get(cid)
        # 班级筛选已下推 Mongo（见上方修复），此处不再重复 Python 侧过滤
        grading = grading_map.get(str(sub["_id"]))
        result.append({
            "id": str(sub["_id"]),
            "assignment_id": sub["assignment_id"],
            "student_id": sid,
            "student_name": student["name"] if student else "",
            "student_no": student["student_id"] if student else "",
            "class_name": class_obj["class_name"] if class_obj else "",
            "class_id": str(class_obj["_id"]) if class_obj else "",
            "files": sub.get("files", []),
            "note": sub.get("note", ""),
            "status": sub.get("status", "submitted"),
            "submitted_at": sub.get("submitted_at"),
            "first_submitted_at": sub.get("first_submitted_at"),
            "resubmitted": sub.get("resubmitted", False),
            "resubmitted_at": sub.get("resubmitted_at"),
            "submit_count": sub.get("submit_count", 1),
            "grading": _out_grading(grading) if grading else None,
        })
    return result


@router.post("/{aid}/grade/{sub_id}", dependencies=[Depends(_limit_body)])
def grade_submission(aid: str, sub_id: str, body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批改提交。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    sub_oid = _parse_object_id(sub_id, "submission_id")
    sub = database["submissions"].find_one({"_id": sub_oid, "assignment_id": aid})
    if not sub:
        raise HTTPException(404, "提交不存在")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment:
        raise HTTPException(404, "作业不存在")

    # 修复：分数必须为 0~满分之间的数字（字符串/None 曾直接落库，
    # 导致导出统计与优秀作业判定抛 TypeError 500）
    try:
        score = float(body.get("score", 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "分数必须是数字")
    # 修复：上限取作业满分（_calc_max_score：填空题按各空分值合计，主观题 100），
    # 不再硬编码 100——否则满分不足 100 的填空题无法按满分合规评分
    max_score = _calc_max_score(assignment)
    if max_score is None:
        max_score = 100
    if not (0 <= score <= max_score):
        raise HTTPException(400, f"分数必须在 0~{max_score} 之间")
    rubric = body.get("rubric", {})
    if not isinstance(rubric, dict):
        rubric = {}

    # 修复（P2）：is_excellent 严格校验 bool——前端可能传字符串 "true"/1 等，
    # 原 bool("false") 会把字符串 "false" 强转成 True 落库，导致统计与导出
    # 优秀作业口径错乱。仅接受 bool，其余一律视为 False。
    raw_excellent = body.get("is_excellent", False)
    if not isinstance(raw_excellent, bool):
        raw_excellent = False

    # 人工批改只更新人工字段，保留已有的 AI 字段（支持双评）
    human_fields = {
        "score": score,
        "rubric": rubric,
        "comment": str(body.get("comment", ""))[:5000],
        "is_excellent": raw_excellent,
        "graded_by": "admin",
        "graded_at": datetime.now(),
    }
    # 修复：原 find_one + insert_one 在并发批改同一提交时，后写入方会被
    # gradings.submission_id 唯一索引拦截抛未捕获 DuplicateKeyError → 500。
    # 统一改为 upsert 原子写入：已存在则更新人工字段并清除重交标记
    # （学生重交后旧批改被标记 superseded，教师重新批改即恢复），
    # 不存在则整条插入（新建批改为人工批改，is_ai_assisted=False）。
    database["gradings"].update_one(
        {"submission_id": sub_id},
        {
            "$set": human_fields,
            "$unset": {"superseded": "", "superseded_at": ""},
            "$setOnInsert": {
                "submission_id": sub_id,
                "assignment_id": aid,
                "student_id": sub["student_id"],
                "is_ai_assisted": False,
            },
        },
        upsert=True,
    )

    database["submissions"].update_one({"_id": sub_oid}, {"$set": {"status": "graded"}})
    # 修复（P2）：统计 TTL 缓存写后主动失效——批改落库会改变优秀数/均分等统计
    _stats_cache.invalidate(None)
    return {"ok": True}


DEFAULT_DIMENSIONS = [
    {"name": "正确性", "max_score": 40, "key": "correctness", "description": "代码是否能正确运行并满足题目要求"},
    {"name": "代码规范", "max_score": 20, "key": "code_quality", "description": "命名、注释、格式是否符合 PEP8"},
    {"name": "算法效率", "max_score": 20, "key": "efficiency", "description": "时间复杂度、空间复杂度是否合理"},
    {"name": "健壮性", "max_score": 10, "key": "robustness", "description": "异常处理、边界条件、输入校验"},
    {"name": "代码简洁", "max_score": 10, "key": "simplicity", "description": "逻辑清晰、无冗余、可维护性好"},
]

SYSTEM_ROLE = "你是一位资深编程教师，正在批改学生编程作业。请严格按照以下标准进行评分。"

DEFAULT_SCORING_PRINCIPLES = """1. 必须给出部分分数，不能因为代码有小错误就给0分。但**如果学生完全未作答（代码空白、仅有注释、或仅复制了题目），所有维度必须给0分，总分必须为0**。
2. 代码思路正确但有语法错误或小bug时，应根据正确部分的比例给分（如10分制下，思路正确但有一处小错可给6~8分）。
3. 学生作业得分必须严格按照评分标准，总分不能超过满分。每个维度的score必须为0到该维度满分之间的整数。
4. 所有comment和suggestions都不能为空。"""

DEFAULT_FILL_BLANK_SCORING_RULES = """1. 逐空独立判分。只根据该空学生答案与参考答案的匹配情况给分，答对则该空得满分，**答错或未填则该空得0分**。
2. 各空得分互不影响。例如空①答错只扣空①的分，不影响其他空的得分。
3. 总分 = 各空得分之和。
4. **严禁**给未作答的空任何分数。如果学生某空完全空白、写"不会"、"不知道"等无关内容，该空必须得0分，不得找借口给分。
5. 你必须输出每个空的判断情况、该空得分、总分，以及针对性的评语和建议。所有comment和suggestions不能为空。"""


def _get_student_code(sub: dict) -> str:
    code = ""
    for f in sub.get("files", []):
        if f.get("content"):
            code += f"\n# === {f['name']} ===\n{f['content']}\n"
    return code


def _build_prompt_items(sub: dict, assignment: dict) -> list:
    """构建提示词各项组件（供前端预览和编辑）。"""
    assignment_type = assignment.get("assignment_type", "programming")

    if assignment_type == "fill_blank":
        return _build_fill_blank_prompt_items(sub, assignment)
    else:
        return _build_programming_prompt_items(sub, assignment)


def _build_programming_prompt_items(sub: dict, assignment: dict) -> list:
    """构建主观题提示词组件。"""
    student_code = _get_student_code(sub)
    ref_solution = assignment.get("reference_solution", "")

    items = [
        {
            "key": "system_role",
            "label": "系统角色设定",
            "content": SYSTEM_ROLE,
            "editable": True,
            "checked": True,
        },
        {
            "key": "assignment_info",
            "label": "作业题目与要求",
            "content": assignment.get("description", ""),
            "editable": True,
            "checked": True,
        },
        {
            "key": "reference_solution",
            "label": "参考答案",
            "content": ref_solution,
            "editable": True,
            "checked": bool(ref_solution),
        },
        {
            "key": "student_code",
            "label": "学生作业",
            "content": student_code,
            "editable": False,
            "checked": True,
        },
        {
            "key": "rubric",
            "label": "评分标准",
            "editable": True,
            "checked": True,
            "dimensions": [dict(d) for d in DEFAULT_DIMENSIONS],
        },
        {
            "key": "scoring_principles",
            "label": "重要评分原则",
            "content": DEFAULT_SCORING_PRINCIPLES,
            "editable": False,
            "checked": True,
        },
        {
            "key": "comment_guidance",
            "label": "评语要求",
            "content": "",
            "editable": True,
            "checked": False,
            "placeholder": "例如：从代码可读性、算法选择、创新性等角度给出评语",
        },
    ]
    return items


def _build_fill_blank_prompt_items(sub: dict, assignment: dict) -> list:
    """构建填空题提示词组件。"""
    student_code = _get_student_code(sub)
    fill_blank_items = assignment.get("fill_blank_items", [])

    default_items = [
        {"key": "blank_1", "answer": "", "score": 3, "alt_answers": []},
        {"key": "blank_2", "answer": "", "score": 3, "alt_answers": []},
        {"key": "blank_3", "answer": "", "score": 4, "alt_answers": []},
    ]
    if not fill_blank_items:
        fill_blank_items = default_items

    total_score = sum(item.get("score", 0) for item in fill_blank_items)

    items = [
        {
            "key": "system_role",
            "label": "系统角色设定",
            "content": "你是一个严格的评分助手。请根据以下规则，对学生的填空题作答进行逐空评分，最终给出总分和评语。",
            "editable": True,
            "checked": True,
        },
        {
            "key": "assignment_info",
            "label": "作业题目与要求",
            "content": assignment.get("description", ""),
            "editable": True,
            "checked": True,
        },
        {
            "key": "student_code",
            "label": "学生作业",
            "content": student_code,
            "editable": False,
            "checked": True,
        },
        {
            "key": "fill_blank_config",
            "label": "填空题答案配置",
            "editable": True,
            "checked": True,
            "fill_blank_items": fill_blank_items,
            "total_score": total_score,
        },
        {
            "key": "fill_blank_rules",
            "label": "评分规则",
            "content": DEFAULT_FILL_BLANK_SCORING_RULES,
            "editable": False,
            "checked": True,
        },
        {
            "key": "comment_guidance",
            "label": "评语要求",
            "content": "",
            "editable": True,
            "checked": False,
            "placeholder": "例如：针对错误空的改进建议",
        },
    ]
    return items


def _build_prompt_from_config(config: dict, sub: dict, assignment: dict) -> str:
    """根据前端传回的配置构建最终提示词。"""
    assignment_type = assignment.get("assignment_type", "programming")
    logger.debug("AI评分 prompt builder: assignment_type=%s", assignment_type)

    if assignment_type == "fill_blank":
        return _build_fill_blank_prompt_from_config(config, sub, assignment)
    else:
        return _build_programming_prompt_from_config(config, sub, assignment)


def _build_programming_prompt_from_config(config: dict, sub: dict, assignment: dict) -> str:
    """构建主观题提示词。"""
    items = config.get("items", [])
    # 修复（P2）：prompt_config 维度项类型校验——前端/历史数据可能出现
    # items 内混入非 dict（如 None、字符串），原 it["key"] 直接 KeyError/TypeError
    # 500。过滤非 dict 项后再取 key。
    items = [it for it in items if isinstance(it, dict)]
    item_map = {it["key"]: it for it in items}

    parts = []

    # 系统角色
    sys_item = item_map.get("system_role")
    if sys_item and sys_item.get("checked"):
        parts.append(sys_item.get("content", SYSTEM_ROLE))

    # 作业题目
    ai = item_map.get("assignment_info")
    if ai and ai.get("checked"):
        parts.append(f"\n【作业题目与要求】\n{ai.get('content', '')}")

    # 参考答案
    rs = item_map.get("reference_solution")
    if rs and rs.get("checked") and rs.get("content", "").strip():
        parts.append(f"""\n【标准范例/参考答案】\n```python\n{rs['content']}\n```""")

    # 学生作业
    sc = item_map.get("student_code")
    if sc and sc.get("checked"):
        code = sc.get("content", "") or _get_student_code(sub)
        placeholder = "（每份提交的学生作业将自动填充）"
        if code == placeholder or not code:
            code = _get_student_code(sub)
        logger.debug("AI评分 student_code length=%d", len(code))
        parts.append(f"""\n【学生作业】\n```python\n{code}\n```""")

    # 评分标准
    rb = item_map.get("rubric")
    json_parts = []
    if rb and rb.get("checked"):
        # 修复（P2）：维度项类型校验——dimensions 中混入非 dict 时
        # d.get/d["name"] 抛 AttributeError/KeyError → 500，过滤后取 .get 兜底
        dims = [d for d in (rb.get("dimensions") or DEFAULT_DIMENSIONS) if isinstance(d, dict)]
        total = sum(d.get("max_score", 0) for d in dims)
        lines = [f"【评分标准（满分{total}分）】"]
        for d in dims:
            lines.append(f"- {d.get('name', '评分维度')} ({d.get('max_score', 0)}分)：{d.get('description', '')}")
        parts.append("\n" + "\n".join(lines))

        # JSON 输出格式
        for d in dims:
            json_parts.append(f'"{d.get("key", "dim")}":{{{{"score":0~{d.get("max_score", 0)},"comment":"该维度的具体评语"}}}}')

    # 重要评分原则
    sp = item_map.get("scoring_principles")
    if sp and sp.get("checked"):
        principles_text = sp.get("content", "").strip()
        if principles_text:
            parts.append(f"\n【重要评分原则】\n{principles_text}")

    # JSON 输出格式（紧跟评分原则之后）
    if rb and rb.get("checked"):
        parts.append(f"""\n请严格按照以下JSON格式输出：
{{{{"score":0~{total},{','.join(json_parts)},"suggestions":["具体改进建议1","具体改进建议2","具体改进建议3"],"comment":"对学生作业的详细总体评价，必须包含具体内容"}}}}""")

    # 评语要求
    cg = item_map.get("comment_guidance")
    if cg and cg.get("checked") and cg.get("content", "").strip():
        parts.append(f"""\n【评语要求】\n请从以下角度撰写评语：{cg['content']}""")

    return "\n".join(parts)


def _build_fill_blank_prompt_from_config(config: dict, sub: dict, assignment: dict) -> str:
    """构建填空题提示词。"""
    items = config.get("items", [])
    # 修复（P2）：同上——items 内非 dict 项直接过滤，防 it["key"] 500
    items = [it for it in items if isinstance(it, dict)]
    item_map = {it["key"]: it for it in items}

    parts = []

    # 系统角色
    sys_item = item_map.get("system_role")
    if sys_item and sys_item.get("checked"):
        parts.append(sys_item.get("content", "你是一个严格的评分助手。请根据以下规则，对学生的填空题作答进行逐空评分，最终给出总分和评语。"))

    # 作业题目
    ai = item_map.get("assignment_info")
    if ai and ai.get("checked"):
        parts.append(f"\n【题目及答案】\n{ai.get('content', '')}")

    # 学生作业
    sc = item_map.get("student_code")
    if sc and sc.get("checked"):
        code = sc.get("content", "")
        placeholder = "（每份提交的学生作业将自动填充）"
        logger.debug("AI评分 fill_blank student_code length=%d", len(code) if code else 0)
        if not code or code == placeholder:
            code = _get_student_code(sub)
            logger.debug("AI评分 fill_blank loaded submission code length=%d", len(code))
        parts.append(f"\n【学生答案】\n{code}")

    # 填空题答案配置
    fb = item_map.get("fill_blank_config")
    if fb and fb.get("checked"):
        # 修复（P2）：填空项类型校验——fill_blank_items 中混入非 dict 时
        # item.get 抛 AttributeError → 500
        fb_items = [it for it in (fb.get("fill_blank_items") or []) if isinstance(it, dict)]
        total_score = sum(item.get("score", 0) for item in fb_items)

        if fb_items:
            blank_count = len(fb_items)
            parts.append(f"\n本题为程序填空题，共有{blank_count}个空，参考答案及分值如下：\n")

            for i, item in enumerate(fb_items, 1):
                answer = item.get("answer", "")
                score = item.get("score", 0)
                alt_answers = item.get("alt_answers", [])

                chinese_num = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"][i-1] if i <= 10 else str(i)

                if alt_answers:
                    all_answers = [answer] + alt_answers
                    answers_str = " 或 ".join(all_answers)
                    parts.append(f"空{chinese_num} 参考答案：{answers_str}  分值：{score}分")
                else:
                    parts.append(f"空{chinese_num} 参考答案：{answer}  分值：{score}分")

            parts.append(f"\n满分{total_score}分。")

    # 评分规则
    fr = item_map.get("fill_blank_rules")
    if fr and fr.get("checked"):
        rules_text = fr.get("content", "").strip()
        if rules_text:
            parts.append(f"\n【评分规则——务必遵守】\n{rules_text}")

    # 评语要求
    cg = item_map.get("comment_guidance")
    if cg and cg.get("checked") and cg.get("content", "").strip():
        parts.append(f"\n【评语要求】\n{cg['content']}")

    # JSON 输出格式
    fb = item_map.get("fill_blank_config")
    if fb and fb.get("checked"):
        fb_items = [it for it in (fb.get("fill_blank_items") or []) if isinstance(it, dict)]
        if fb_items:
            json_blank_parts = []
            for i, item in enumerate(fb_items, 1):
                chinese_num = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"][i-1] if i <= 10 else str(i)
                json_blank_parts.append(f'''  "空{chinese_num}": {{
    "学生答案": "提取的学生作答内容",
    "是否正确": true/false,
    "得分": 整数
  }}''')

            blanks_json = ",\n".join(json_blank_parts)
            json_template = '''{
''' + blanks_json + ''',
  "总分": 整数,
  "comment": "整体评价，必须包含对每个空正确与否的说明",
  "suggestions": "针对错误空的改进建议，若无错误可写鼓励语"
}'''
            parts.append(f"\n【输出格式】\n请严格按照以下JSON格式输出，不要添加额外文字：\n{json_template}")

    return "\n".join(parts)


@router.post("/{aid}/prompt-preview/{sub_id}")
def prompt_preview(aid: str, sub_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """获取提示词构建预览（供教师编辑后再提交 AI 评分）。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    sub_oid = _parse_object_id(sub_id, "submission_id")
    sub = database["submissions"].find_one({"_id": sub_oid, "assignment_id": aid})
    if not sub:
        raise HTTPException(404, "提交不存在")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment:
        raise HTTPException(404, "作业不存在")
    student_oid = _to_oid(sub.get("student_id"))
    student = database["students"].find_one({"_id": student_oid}) if student_oid else None

    return {
        "items": _build_prompt_items(sub, assignment),
        "submission_id": sub_id,
        "assignment_id": aid,
        "student_name": student.get("name", "") if student else "",
        "student_id": student.get("student_id", "") if student else "",
    }


@router.post("/{aid}/prompt-preview")
def prompt_preview_batch(aid: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """获取批量提示词构建预览（不含学生作业）。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment:
        raise HTTPException(404, "作业不存在")
    items = _build_prompt_items({"files": []}, assignment)
    # 批量模式下学生作业占位
    for it in items:
        if it["key"] == "student_code":
            it["content"] = "（每份提交的学生作业将自动填充）"
            it["editable"] = False
            it["checked"] = True
    return {
        "items": items,
        "submission_id": None,
        "assignment_id": aid,
        "student_name": "",
        "student_id": "",
        "is_batch": True,
    }


@router.post("/{aid}/ai-grade/{sub_id}", dependencies=[Depends(_limit_body)])
def ai_grade_submission(aid: str, sub_id: str, body: dict | None = None, database=Depends(get_db), _=Depends(get_current_admin)):
    """AI 辅助批改。支持 prompt_config 自定义提示词。"""
    aid_oid = _parse_object_id(aid, "assignment_id")
    sub_oid = _parse_object_id(sub_id, "submission_id")
    sub = database["submissions"].find_one({"_id": sub_oid, "assignment_id": aid})
    if not sub:
        raise HTTPException(404, "提交不存在")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment:
        raise HTTPException(404, "作业不存在")

    prompt_config = body.get("prompt_config") if body else None
    model_id = body.get("model_id") if body else None
    # 填空题：规则化自动批改，忽略提示词配置与模型选择
    if assignment.get("assignment_type") == "fill_blank":
        prompt_config = None
        model_id = None
    # P1 终审修复：单评与批量路径对齐——传入评分开始时的 submit_count 快照，
    # 评分期间学生重交则跳过写库（原 None 使 _submission_unchanged 恒放行，
    # 旧内容成绩会覆盖新提交并错误清除 superseded 标记，见重交竞态修复）。
    r = _ai_do_grade(sub, assignment, database, prompt_config, model_id,
                     expected_submit_count=sub.get("submit_count", 1))
    if r.get("ok"):
        # 修复（P2）：统计 TTL 缓存写后主动失效——AI 批改成功落库会改变统计
        _stats_cache.invalidate(None)
        # 修复：返回完整评分信息（契约审计 F3）——前端弹窗期望 suggestions 与
        # 各评分维度对象（correctness/code_quality 等）平铺在 ai_grade 中
        ai_grade = {
            "score": r["score"],
            "comment": r["comment"],
            "suggestions": r.get("ai_suggestions", []),
        }
        ai_grade.update(r.get("ai_rubric", {}) or {})
        return {"ai_grade": ai_grade}
    # 填空题规则批改失败（无模板/无标记等配置错误）→ 明确 400 提示，前端直接 toast
    if assignment.get("assignment_type") == "fill_blank":
        raise HTTPException(400, r.get("error", "自动批改失败"))
    # 终审修复（V4.4.7）：AI 单评失败原返回 200 + {"ai_grade": {"score": 0, ...}}——
    # 前端评分弹窗把 score 0 展示为"0 分"误导教师（成绩实际未落库，_ai_do_grade
    # 失败路径不写 gradings）。改为 400 + detail（与上方填空题失败路径同构）：
    # 前端 api() 抛错 → toast 展示错误信息，不弹 0 分弹窗、不诱导误存成绩。
    raise HTTPException(400, r.get("error", "AI 评估失败"))


def _ai_do_grade(sub: dict, assignment: dict, database, prompt_config: dict = None, model_id: str = None,
                 expected_submit_count: int = None, overwrite_human: bool = False) -> dict:
    """对单个提交执行 AI 评分并保存（供单评和批量复用）。
    返回 {"ok": True, "score": int, "comment": str} 或 {"ok": False, "error": str}

    expected_submit_count：批量任务传入评分时的 submit_count 快照。评分期间
    学生重交会使计数变化——写库前校验不一致则跳过，防止旧成绩覆盖新提交并
    错误清除 superseded 标记（重交竞态修复）。
    overwrite_human：是否覆盖已有人工批改。单评默认 False（P1 终审修复：AI 批改
    只写 ai_* 字段，不覆盖教师人工成绩）；批量任务透传其 overwrite 设置。
    """
    import httpx
    import time as _t
    from config import settings

    def _unchanged() -> bool:
        """提交内容是否与快照一致（未在评分期间被重交）。"""
        return _submission_unchanged(database, str(sub["_id"]), expected_submit_count)

    # ── 填空题：规则化自动批改（纯规则逐空判分，不调用 AI）──
    if assignment.get("assignment_type") == "fill_blank":
        return _grade_fill_blank_to_db(sub, assignment, database, expected_submit_count,
                                       overwrite_human=overwrite_human)

    student_code = _get_student_code(sub)
    logger.debug("AI评分 submission=%s files=%d code_length=%d", sub.get("_id"), len(sub.get("files", [])), len(student_code))

    # ── 空提交检查：学生未作答任何内容，直接给 0 分并保存 ──
    _trimmed = student_code.strip()
    if _trimmed:
        _meaningful = [l for l in _trimmed.splitlines()
                       if l.strip() and not l.strip().startswith(("#", "//", "/*", "<!--"))]
        if not _meaningful:
            _trimmed = ""
    if not _trimmed:
        # 修复：评分期间学生重交则跳过（防止旧内容自动评 0 分覆盖新提交）
        if not _unchanged():
            return {"ok": False, "error": "提交已在评分期间被学生重交，本次评分已跳过（请重新批改）"}
        logger.info("AI评分 submission=%s 无有效作答，自动评0分", sub.get("_id"))
        _now = datetime.now()
        _sub_id = str(sub["_id"])
        _empty_fields = {
            "ai_score": 0, "ai_comment": "学生未提交有效作答内容，自动评0分。请教师人工核实。",
            "ai_rubric": {}, "ai_suggestions": [], "ai_graded_at": _now, "is_ai_assisted": True,
            "score": 0, "comment": "学生未提交有效作答内容，自动评0分。请教师人工核实。",
            "graded_by": "ai", "graded_at": _now, "is_excellent": False,
        }
        # 终审四批（P2）：对齐主 AI 路径 has_valid_human 保护——教师已人工批改的
        # 空提交（有效人工批改未被 superseded）此前会被无条件 $set 覆盖为 0 分
        # 与自动文案且不可恢复（batch 路径有预扫描跳过，单评路径无）。命中时仅
        # 写 ai_* 辅助字段，保留 score/comment/graded_by 等人工成绩（与主路径
        # has_valid_human 分支同构；批量任务 overwrite_human=True 时允许覆盖）。
        _existing = database["gradings"].find_one({"submission_id": _sub_id})
        _has_valid_human = bool(not overwrite_human and _existing
                                and _existing.get("graded_by") == "admin"
                                and not _existing.get("superseded"))
        _write_fields = ({k: v for k, v in _empty_fields.items()
                          if k.startswith("ai_") or k == "is_ai_assisted"}
                         if _has_valid_human else _empty_fields)
        # 修复：单评与批量任务并发触发同一提交时，原 find_one + insert_one 会被
        # gradings.submission_id 唯一索引拦截抛 DuplicateKeyError → 统一 upsert 原子写入
        database["gradings"].update_one(
            {"submission_id": _sub_id},
            {
                "$set": _write_fields,
                "$unset": {"superseded": "", "superseded_at": ""},
                "$setOnInsert": {
                    "submission_id": _sub_id,
                    "assignment_id": str(assignment["_id"]),
                    "student_id": sub.get("student_id", ""),
                },
            },
            upsert=True,
        )
        database["submissions"].update_one({"_id": ObjectId(_sub_id)}, {"$set": {"status": "graded"}})
        return {"ok": True, "score": 0, "comment": _empty_fields["ai_comment"],
                "ai_rubric": {}, "ai_suggestions": [], "ai_comment": _empty_fields["ai_comment"]}

    # 预设满分（主观题）：约束评分上限与优秀阈值（人工批改由 grade_submission 校验）
    max_score = _calc_max_score(assignment) or 100

    if prompt_config:
        prompt = _build_prompt_from_config(prompt_config, sub, assignment)
    else:
        student_code = _get_student_code(sub)
        ref_solution = assignment.get('reference_solution', '')
        ref_section = f"""
【标准范例/参考答案】
```python
{ref_solution}
```""" if ref_solution else ""
        prompt = f"""你是一位资深编程教师，正在批改学生编程作业。请严格按照以下标准进行评分。

【作业题目与要求】
{assignment.get('description','')}
{ref_section}

【学生作业】
```python
{student_code}
```

【评分标准（满分{int(max_score)}分）】
- 正确性 (占40%)：代码是否能正确运行并满足题目要求
- 代码规范 (占20%)：命名、注释、格式是否符合 PEP8
- 算法效率 (占20%)：时间复杂度、空间复杂度是否合理
- 健壮性 (占10%)：异常处理、边界条件、输入校验
- 代码简洁 (占10%)：逻辑清晰、无冗余、可维护性好
（各维度按满分比例计分，总分不得超过满分{int(max_score)}分）

【重要评分原则】
{DEFAULT_SCORING_PRINCIPLES}
请输出 JSON（不含其他文字）：
{{"score":{int(max_score*0.85)},"correctness":{{"score":{int(max_score*0.35)},"comment":"通过了主要测试用例，但边缘情况处理有误"}},"code_quality":{{"score":{int(max_score*0.16)},"comment":"命名规范，但缺少必要注释"}},"efficiency":{{"score":{int(max_score*0.18)},"comment":"O(n)复杂度合理"}},"robustness":{{"score":{int(max_score*0.06)},"comment":"未处理空输入"}},"simplicity":{{"score":{int(max_score*0.08)},"comment":"逻辑清晰但有重复代码"}},"suggestions":["建议1","建议2"],"comment":"总体评价"}}"""

    model_name = None
    api_format = "openai"
    model_type = "chat"
    _selected_mcfg = None  # 保存选中的模型配置，供后续获取自定义 API URL/Key
    if model_id:
        _m = database["model_configs"].find_one({"model_id": model_id, "is_active": True})
        if _m:
            model_name = model_id
            api_format = _m.get("api_format", "openai")
            model_type = _m.get("model_type", "chat")
            _selected_mcfg = _m
            logger.info("AI评分 使用指定模型: %s (api_format=%s, model_type=%s)", model_id, api_format, model_type)
        else:
            logger.warning("AI评分 指定模型不可用或未激活，回退到默认: %s", model_id)
    if not model_name:
        preferred = settings.AI_GRADE_MODEL
        if preferred:
            _m = database["model_configs"].find_one({"model_id": preferred, "is_active": True})
            if _m:
                model_name = preferred
                api_format = _m.get("api_format", "openai")
                model_type = _m.get("model_type", "chat")
                _selected_mcfg = _m
                logger.info("AI评分 使用系统默认模型: %s (api_format=%s)", preferred, api_format)
    if not model_name:
        _m = database["model_configs"].find_one({"model_type": "chat", "is_active": True})
        if _m:
            model_name = _m["model_id"]
            api_format = _m.get("api_format", "openai")
            model_type = _m.get("model_type", "chat")
            _selected_mcfg = _m
            logger.info("AI评分 使用回退模型: %s (api_format=%s)", model_name, api_format)
    if not model_name:
        return {"ok": False, "error": "没有可用的 chat 模型"}

    ai_result = None
    try:
        # 模型的自定义 API URL 和 Key（优先于系统配置）
        custom_api_url = _selected_mcfg.get("api_url") if _selected_mcfg else None
        custom_api_key = _selected_mcfg.get("api_key") if _selected_mcfg else None
        # SSRF 防护：批改请求直连 custom_api_url，须与模型写入端同口径校验
        # （拒绝本机回环/链路本地/云元数据；内网私有 IP 放行）
        if custom_api_url:
            _validate_upstream_url(custom_api_url)

        base_urls = {
            "chat": settings.CHAT_BASE_URL or settings.AGGREGATOR_BASE_URL,
            "code": settings.CODE_BASE_URL or settings.AGGREGATOR_BASE_URL,
            "image": settings.IMAGE_BASE_URL or settings.AGGREGATOR_BASE_URL,
            "video": settings.VIDEO_BASE_URL or settings.AGGREGATOR_BASE_URL,
            "audio": settings.AUDIO_BASE_URL or settings.AGGREGATOR_BASE_URL,
        }
        # 优先使用模型自定义 URL，其次系统配置
        if custom_api_url:
            base = custom_api_url.rstrip("/")
        else:
            base = base_urls.get(model_type, settings.CHAT_BASE_URL or settings.AGGREGATOR_BASE_URL)
        url = resolve_chat_url(base, api_format)

        # 优先使用模型自定义 Key，其次系统 MASTER_API_KEY
        effective_key = custom_api_key or settings.MASTER_API_KEY

        if api_format == "anthropic":
            model_max_tokens = _selected_mcfg.get("max_tokens") if _selected_mcfg else None
            try:
                model_max_tokens = int(model_max_tokens) if model_max_tokens is not None else None
            except (TypeError, ValueError):
                model_max_tokens = None
            req_headers = {
                "x-api-key": effective_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
            req_body = {
                "model": model_name,
                "max_tokens": model_max_tokens if model_max_tokens is not None else 8192,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            }
        else:
            req_headers = {
                "Authorization": f"Bearer {effective_key}",
                "Content-Type": "application/json",
            }
            req_body = {
                "model": model_name,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            }
            if _selected_mcfg and _selected_mcfg.get("max_tokens") is not None:
                try:
                    req_body["max_tokens"] = int(_selected_mcfg.get("max_tokens"))
                except (TypeError, ValueError):
                    pass

        # 与学生对话共用地址、鉴权和附加头规则，避免“对话可用但 AI 批改 401”。
        from .proxy_common import _resolve_upstream_url
        from utils import normalize_client_profile, effective_chat_protocol
        url, req_headers = _resolve_upstream_url(_selected_mcfg)
        # V5.3 审查修复（P1）：按最终 URL 的"有效协议"构建请求/解析响应——
        # 原实现只认声明格式，模型改为 openai_responses（或 URL 后缀 /responses、
        # /messages 触发自动切换）后，批改会发送错协议体并静默失败
        proto = effective_chat_protocol(url, api_format)
        if proto == "anthropic":
            _g_max_tokens = None
            if _selected_mcfg and _selected_mcfg.get("max_tokens") is not None:
                try:
                    _g_max_tokens = int(_selected_mcfg.get("max_tokens"))
                except (TypeError, ValueError):
                    _g_max_tokens = None
            req_body = {
                "model": model_name,
                "max_tokens": _g_max_tokens if _g_max_tokens is not None else 8192,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            }
            if normalize_client_profile(
                    _selected_mcfg.get("client_profile") or settings.UPSTREAM_CLIENT_PROFILE) == "claude_code":
                from .proxy_passthrough import _inject_claude_code_system
                _inject_claude_code_system(req_body)
        elif proto == "openai_responses":
            from .proxy_chat import _to_responses_body
            req_body = _to_responses_body(
                {"temperature": 0.2},
                [{"role": "user", "content": prompt}],
                model_name, _selected_mcfg or {}, False)

        # 评分场景专用超时上限：通用上游超时（默认 300s）对单次评分过长，
        # 教师等待体验差；120 秒对绝大多数模型（含长 prompt）足够。
        ai_timeout = min(int(settings.UPSTREAM_TIMEOUT or 300), 120)
        # 修复：评分前校验提交未被重交（避免白调上游评分旧内容）
        if not _unchanged():
            return {"ok": False, "error": "提交已在评分期间被学生重交，本次评分已跳过（请重新批改）"}
        logger.info("AI评分 请求上游: url=%s, model=%s, api_format=%s, timeout=%ds, prompt_length=%d", url, model_name, api_format, ai_timeout, len(prompt))
        import time
        start_time = time.time()
        # 并发上限（V4.4.3）：单评与批量共享同一线程级信号量，限制 AI 批改
        # 打上游的并发，避免与教学流量叠加超过 MAX_UPSTREAM_CONCURRENT
        # （V4.4.7：信号量惰性创建，见 _get_ai_grade_sem）
        # 终审十一批（P1）：必须持有信号量对象本身——threading.Semaphore 的
        # __enter__ 即 acquire()，返回 True（bool），原 `with ... as _sem` 使
        # _sem 为 True，退避分支的 _sem.release() 抛 AttributeError 被外层
        # except 吞成"AI 评估异常"：上游 429/503 时重试机制整体失效
        # （批量批改在上游限流高峰大面积失败，正是该重试要解决的场景）。
        _ai_sem = _get_ai_grade_sem()
        with _ai_sem:
            # 修复：上游 429/503 限流时自动重试（最多 2 次，指数退避），
            # 降低批量批改在高峰期的大面积失败
            resp = None
            _quota_hit = False
            for _attempt in range(3):
                # 终审修复（V4.4.7）：httpx.post 整块读入响应体且无大小上限 →
                # 改走 _post_ai_limited 流式读取并截断（4MB），超限返回 b"" 按失败处理
                resp, _body = _post_ai_limited(url, headers=req_headers, json_body=req_body, timeout=float(ai_timeout))
                if resp.status_code not in (429, 503) or _attempt == 2:
                    break
                # 配额/余额类 429（insufficient_quota 等）重试无意义，直接返回
                if resp.status_code == 429 and _looks_like_quota_error(_body):
                    _quota_hit = True
                    break
                # 终审九批（P3）：退避 sleep 期间不占用上游并发额度——先释放
                # 信号量让其他批改任务进入，sleep 结束后重新获取（净效果为零，
                # 退出 with 时仍正常释放一次）
                _ai_sem.release()
                try:
                    _t.sleep(1.5 * (_attempt + 1))
                finally:
                    _ai_sem.acquire()
            elapsed = time.time() - start_time
            logger.info("AI评分 响应状态=%d, elapsed=%.1fs", resp.status_code, elapsed)
            if resp.status_code == 200:
                if not _body:
                    # 终审修复（V4.4.7）：响应体超限被截断或为空——按失败处理，
                    # 不诱导落 0 分（_ai_do_grade 失败路径不写库）
                    logger.warning("AI评分 响应体超限或为空，已拒绝: model=%s", model_name)
                    return {"ok": False, "error": "AI 返回响应过大或内容为空，请重试或更换模型"}
                resp._content = _body  # 回填已流式读取的响应体，兼容既有 resp.json() 调用
                data = resp.json()
                # 修复：上游偶发返回 HTTP 200 但内容为空壳（choices=None、created=0、usage 全 0），
                # 此时自动重试一次（评分请求是幂等的），显著降低批量批改的偶发失败率
                _shell_choices = data.get("choices") if isinstance(data, dict) else None
                if (isinstance(data, dict) and not _shell_choices
                        and (data.get("created") == 0 or not data.get("usage"))):
                    logger.warning("AI评分 上游空壳响应，自动重试: model=%s", model_name)
                    _retry_resp, _retry_body = _post_ai_limited(url, headers=req_headers, json_body=req_body, timeout=float(ai_timeout))
                    if _retry_resp.status_code == 200 and _retry_body:
                        _retry_resp._content = _retry_body
                        data = _retry_resp.json()
                logger.debug("AI评分 响应数据 keys=%s", list(data.keys()) if isinstance(data, dict) else type(data))
                if proto == "anthropic":
                    content_blocks = data.get("content", [])
                    ai_content = ""
                    for block in content_blocks:
                        if isinstance(block, dict) and block.get("type") == "text":
                            ai_content += block.get("text", "")
                    if not ai_content:
                        # 终审修复（P2-15）：上游响应原文（可能含内部配置/密钥）仅记日志，
                        # 返回通用文案
                        logger.warning("AI评分 Anthropic 返回内容为空: model=%s resp=%r",
                                       model_name, str(data)[:200])
                        return {"ok": False, "error": "AI 返回内容为空，请重试或更换模型"}
                elif proto == "openai_responses":
                    from .proxy_chat import _responses_parse_full
                    if isinstance(data, dict) and (data.get("error") or data.get("status") in ("failed", "cancelled")):
                        logger.warning("AI评分 Responses 失败状态: model=%s resp=%r",
                                       model_name, str(data.get("error") or data.get("status"))[:200])
                        return {"ok": False, "error": "AI 返回失败状态，请重试或更换模型"}
                    ai_content, _, _, _ = _responses_parse_full(data if isinstance(data, dict) else {})
                    if not ai_content:
                        logger.warning("AI评分 Responses 内容为空: model=%s", model_name)
                        return {"ok": False, "error": "AI 返回内容为空，请重试或更换模型"}
                else:
                    choices = data.get("choices") if isinstance(data, dict) else None
                    if not choices or not isinstance(choices, list) or len(choices) == 0:
                        return {"ok": False, "error": "AI 返回数据异常（无有效内容），请重试或更换模型"}
                    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
                    if not msg:
                        # 终审修复（P2-15）：同上，原文片段记日志
                        logger.warning("AI评分 响应缺 message: model=%s choice=%r",
                                       model_name, str(choices[0])[:200])
                        return {"ok": False, "error": "AI 返回数据异常（无有效内容），请重试或更换模型"}
                    ai_content = msg.get("content")
                    if not ai_content:
                        ai_content = msg.get("reasoning_content") or msg.get("text") or ""
                    if not ai_content:
                        # 终审修复（P2-15）：同上，原文片段记日志
                        logger.warning("AI评分 内容为空: model=%s msg=%r", model_name, str(msg)[:200])
                        return {"ok": False, "error": "AI 返回内容为空，请重试或更换模型"}
                # 提取完整 JSON 对象：从第一个 '{' 开始，使用计数方式匹配嵌套大括号
                json_match = re.search(r'\{', ai_content)
                if json_match:
                    start = json_match.start()
                    depth = 0
                    end = start
                    for i, ch in enumerate(ai_content[start:], start):
                        if ch == '{':
                            depth += 1
                        elif ch == '}':
                            depth -= 1
                            if depth == 0:
                                end = i + 1
                                break
                    try:
                        ai_result = json.loads(ai_content[start:end])
                    except (json.JSONDecodeError, ValueError):
                        # 回退：尝试非贪婪匹配（兼容简单格式）
                        fallback = re.search(r'\{[\s\S]*?\}', ai_content)
                        if fallback:
                            try:
                                ai_result = json.loads(fallback.group())
                            except Exception:
                                # 终审修复（P2-15）：AI 返回原文（可能含敏感内容）仅记日志
                                logger.warning("AI评分 返回格式异常: model=%s ai_content=%r",
                                               model_name, ai_content[:100])
                                return {"ok": False, "error": "AI 返回格式异常，请重试或更换模型"}
                        else:
                            # 终审修复（P2-15）：同上
                            logger.warning("AI评分 返回格式异常: model=%s ai_content=%r",
                                           model_name, ai_content[:100])
                            return {"ok": False, "error": "AI 返回格式异常，请重试或更换模型"}
                else:
                    # 终审修复（P2-15）：同上
                    logger.warning("AI评分 返回格式异常: model=%s ai_content=%r",
                                   model_name, ai_content[:100])
                    return {"ok": False, "error": "AI 返回格式异常，请重试或更换模型"}
            else:
                if _quota_hit:
                    return {"ok": False, "error": "AI 服务商 API 配额/余额不足，请充值或更换 API Key 后再批改"}
                # 终审修复（P2-15）：上游错误详情（可能含 API Key/内部 URL）仅记日志，
                # 返回通用文案
                try:
                    err = resp.json()
                    err_msg = err.get("error", {}).get("message", "") or resp.text[:100]
                except Exception:
                    err_msg = resp.text[:100] or f"HTTP {resp.status_code}"
                logger.warning("AI评分 上游错误: model=%s status=%s err=%r",
                               model_name, resp.status_code, err_msg[:200])
                return {"ok": False, "error": f"AI 服务错误（{resp.status_code}），请检查上游配置后重试"}
    except httpx.TimeoutException:
        logger.warning("AI评分 请求超时 (%ds)", ai_timeout)
        return {"ok": False, "error": f"AI 评分请求超时（{ai_timeout}秒），请尝试选择响应更快的模型"}
    except Exception as e:
        # 终审修复（P2-15）：异常原文仅记日志（logger.exception 已含堆栈与异常消息）
        logger.exception("AI评分 异常: %s", type(e).__name__)
        return {"ok": False, "error": "AI 评估异常，请重试"}

    if not ai_result:
        return {"ok": False, "error": "无法解析 AI 结果"}

    # 获取分数（作业类型分支已在函数入口按 fill_blank 提前分流）
    # 获取分数：优先使用 score，其次使用 总分
    raw_score = ai_result.get("score")
    if raw_score is None:
        raw_score = ai_result.get("总分", 0)
    try:
        raw_score = float(raw_score)
        # 终审修复（P2）：NaN/Inf 校验——float("nan") 会通过下方 clamp 直接落库，
        # 污染成绩统计（round(NaN) 输出到 JSON 使前端解析失败、统计页瘫痪）；
        # "85分" 等带单位字符串解析失败按失败处理而非静默记 0 分
        if not math.isfinite(raw_score):
            logger.warning("AI评分 返回非有限分数: %r，按失败处理", ai_result.get("score"))
            return {"ok": False, "error": "AI 返回的分数不是有效数值，请重试或改用其他模型"}
    except (TypeError, ValueError):
        logger.warning("AI评分 分数解析失败: %r，按失败处理", ai_result.get("score"))
        return {"ok": False, "error": "AI 返回的分数格式无效，请重试或改用其他模型"}

    logger.debug("AI评分 解析结果: score=%s, keys=%s", raw_score, list(ai_result.keys()))

    # 计算评分标准总分（从 prompt_config 中提取，不依赖 checked 状态）
    # 修复（V4.4.3）：以预设满分（max_score）为硬性上限；自定义 prompt_config 的
    # rubric/填空维度合计用于告知 AI 评分尺度，最终仍受 max_score 约束。
    # 原实现仅当 rubric_total==max_score 且 max_score==100 时才警告——条件既
    # 会漏报（满分非 100 时提取失败无提示）又会误报（维度总分恰好等于 100 时
    # 误报"未能提取"）。改为显式跟踪提取状态：提取失败时警告，提取成功但
    # 与预设满分不一致时记录 INFO 供教师核对（评分 clamp 仍以 max_score 为准）。
    rubric_total = max_score
    extracted_total = False
    if prompt_config:
        # 修复（P2）：同上类型校验——items/维度/填空项混入非 dict 时
        # it.get/d.get 抛 AttributeError/KeyError → 500，先过滤非 dict 项
        items = [it for it in (prompt_config.get("items") or []) if isinstance(it, dict)]
        # 主观题：从 rubric 维度求总分
        # 终审十一批（P3）：局部名改 _dim_total——原用 _t 与函数顶部
        # `import time as _t` 同名，把 time 模块覆盖成 int。当前调用顺序下
        # _t.sleep 恒早于此处执行故未暴露，但任何顺序调整都会引入 AttributeError。
        rb_item = next((it for it in items if it.get("key") == "rubric"), None)
        if rb_item:
            dims = [d for d in (rb_item.get("dimensions") or DEFAULT_DIMENSIONS) if isinstance(d, dict)]
            _dim_total = sum(d.get("max_score", 0) for d in dims)
            if _dim_total > 0:
                rubric_total = _dim_total
                extracted_total = True
        # 填空题：从 fill_blank_config 的每题分值求总分
        fb_item = next((it for it in items if it.get("key") == "fill_blank_config"), None)
        if fb_item:
            fb_items = [it for it in (fb_item.get("fill_blank_items") or []) if isinstance(it, dict)]
            _dim_total = sum(item.get("score", 0) for item in fb_items)
            if _dim_total > 0:
                rubric_total = _dim_total
                extracted_total = True
        if not extracted_total:
            logger.warning("AI评分 未能从 prompt_config 中提取评分总分，使用预设满分 %s", max_score)
        elif rubric_total != max_score:
            logger.info("AI评分 配置评分尺度: 维度总分 %s 与预设满分 %s 不一致（评分以上限中较小者约束）",
                        rubric_total, max_score)

    if raw_score > max_score:
        logger.info("AI评分 分数超出预设满分：AI返回%s，满分%s，自动修正", raw_score, max_score)
        raw_score = max_score
    if raw_score < 0:
        raw_score = 0

    # 生成评语：如果 comment 为空，从各维度评语拼接
    ai_comment = ai_result.get("comment", "").strip()
    if not ai_comment:
        dim_comments = []
        for k, v in ai_result.items():
            if isinstance(v, dict) and "comment" in v and v["comment"]:
                dim_comments.append(f"{k}：{v['comment']}")
        if dim_comments:
            ai_comment = "；".join(dim_comments)
        else:
            ai_comment = f"AI评分：{raw_score}分"

    # 保存到 grading
    sub_id = str(sub["_id"])
    # 修复（写库前最后一道校验）：评分期间学生重交则跳过——
    # 防止旧成绩覆盖新提交并错误清除 superseded 标记
    if not _unchanged():
        return {"ok": False, "error": "提交已在评分期间被学生重交，本次评分已跳过（请重新批改）"}
    now = datetime.now()
    existing = database["gradings"].find_one({"submission_id": sub_id})

    # 确保 ai_suggestions 是数组
    suggestions = ai_result.get("suggestions", [])
    if not isinstance(suggestions, list):
        if isinstance(suggestions, str):
            suggestions = [suggestions]
        else:
            suggestions = []

    # 评语内容安全过滤（学生可诱导 LLM 输出违规内容，入库前净化）
    ai_comment, suggestions = _sanitize_grading_output(ai_comment, suggestions)
    # 终审修复：AI 评语入库前截断——原实现无长度限制（仅受流式响应 4MB 上限
    # 约束），模型输出未收敛/指令注入时评语可达 MB 级写入 MongoDB 文档并膨胀
    # 评分导出 Excel；与人工批改 comment 的 [:5000] 口径对齐。
    if len(ai_comment) > 20000:
        ai_comment = ai_comment[:20000] + "…（AI 评语过长已截断）"

    ai_fields = {
        "ai_score": raw_score,
        "ai_comment": ai_comment,
        "ai_rubric": _sanitize_rubric({k: v for k, v in ai_result.items() if k not in ("score", "comment", "suggestions", "总分")}),
        "ai_suggestions": suggestions,
        "ai_graded_at": now,
        "is_ai_assisted": True,
    }
    update = {**ai_fields}
    # 修复：优秀阈值按预设满分缩放（excellent_threshold 是百分制比例，默认 80%）——
    # 满分 50 的作业按 50×80%=40 判定优秀，不再依赖 rubric_total 是否等于 100
    effective_threshold = _calc_excellent_threshold(assignment, max_score)
    # P1 终审修复：AI 批改不覆盖有效人工批改（双评对称）——人工路径只更新人工
    # 字段并保留 ai_* 字段，AI 路径此前无条件写 score/graded_by="ai"，教师已人工
    # 批改后误点/重复点 AI 批改会静默替换人工成绩。存在未失效（非 superseded）
    # 人工批改时仅更新 ai_* 字段，成绩展示仍以人工字段为准；学生重交后旧人工
    # 批改已 superseded（作废），AI 重批正常写成绩并清除标记。批量任务显式
    # overwrite=True 时允许覆盖（与批量预扫描/运行期校验语义一致）。
    has_valid_human = bool(not overwrite_human and existing
                           and existing.get("graded_by") == "admin"
                           and not existing.get("superseded"))
    if not has_valid_human:
        update["score"] = ai_fields["ai_score"]
        update["comment"] = ai_fields["ai_comment"]
        update["graded_by"] = "ai"
        update["graded_at"] = now
        update["is_excellent"] = ai_fields["ai_score"] >= effective_threshold
    if existing:
        # $unset 清除重交标记（学生重交后旧批改被标记 superseded，AI 重新批改即恢复）
        database["gradings"].update_one(
            {"submission_id": sub_id},
            {"$set": update, "$unset": {"superseded": "", "superseded_at": ""}},
        )
    else:
        grading_doc = {
            **ai_fields,
            "submission_id": sub_id,
            "assignment_id": str(assignment["_id"]),
            "student_id": sub.get("student_id", ""),
            "score": ai_fields["ai_score"],
            "comment": ai_fields["ai_comment"],
            "is_excellent": ai_fields["ai_score"] >= effective_threshold,
            "graded_by": "ai",
            "graded_at": now,
        }
        # 修复：单评与批量任务并发触发同一提交时，insert_one 会被
        # gradings.submission_id 唯一索引拦截抛 DuplicateKeyError → 改为 upsert 原子写入
        database["gradings"].update_one(
            {"submission_id": sub_id},
            {"$set": grading_doc},
            upsert=True,
        )

    database["submissions"].update_one({"_id": ObjectId(sub_id)}, {"$set": {"status": "graded"}})
    # 修复：返回完整评分信息（契约审计 F3）——ai_rubric（各维度对象）、
    # ai_suggestions（改进建议）供前端评分弹窗展示
    return {"ok": True, "score": raw_score, "comment": ai_comment,
            "ai_rubric": ai_fields.get("ai_rubric", {}),
            "ai_suggestions": suggestions,
            "ai_comment": ai_comment}


def _sanitize_grading_output(comment: str, suggestions: list) -> tuple:
    """批改评语内容安全过滤（AI 与自动批改共用）。

    修复：AI 批改链路此前无内容过滤——学生可在提交中注入提示词诱导
    LLM 输出恶意/违规评语，原样入库展示。命中屏蔽词时不拦截批改
    （成绩必须落库），评语替换为安全提示。
    终审十七批（P3）：suggestions 列表逐条过滤——原实现仅净化 comment，
    suggestions 原样透传入库（函数名暗示已净化，实际未覆盖），学生提交
    注入的违规内容可经改进建议直达教师端展示。
    """
    if comment:
        try:
            from services.content_filter import check_text
            r = check_text(comment, scene="chat")
            if r.blocked:
                logger.warning("批改评语命中内容过滤，已隐藏: category=%s term=%s",
                               r.category_label, r.matched_term)
                return "（评语经内容安全过滤，已隐藏）", []
        except Exception:
            logger.exception("批改评语内容过滤异常（放行）")
    if isinstance(suggestions, list) and suggestions:
        try:
            from services.content_filter import check_text as _ct
            cleaned = []
            for s in suggestions:
                if isinstance(s, str):
                    sr = _ct(s, scene="chat")
                    cleaned.append("（该建议经内容安全过滤，已隐藏）" if sr.blocked else s)
                else:
                    cleaned.append(s)
            suggestions = cleaned
        except Exception:
            logger.exception("批改建议内容过滤异常（放行原文）")
    return comment, suggestions



def _sanitize_rubric(rubric: dict) -> dict:
    """AI 评分维度内容过滤（审查 P2）：ai_rubric 各维度的 comment 文本可由
    学生提示词注入诱导 LLM 输出违规内容，原实现仅净化评语未覆盖维度——
    与 _sanitize_grading_output 同策略（命中则替换为安全提示，成绩不受影响）。

    终审十七批（P2）：score/max_score 数值强制转换——LLM 返回 JSON 的数值键
    同样可被提示词注入为任意字符串（HTML），前端模板 `${v.score||0}` 未转义
    直接内插，形成存储型 XSS。数值化后该通道关闭；可转换的数字字符串转为
    数值，不可转换的一律置 0。"""
    if not isinstance(rubric, dict):
        return rubric
    out = {}
    for k, v in rubric.items():
        if isinstance(v, dict):
            d = {**v}
            if isinstance(d.get("comment"), str):
                c, _ = _sanitize_grading_output(d["comment"], [])
                d["comment"] = c
            for nk in ("score", "max_score"):
                if nk not in d:
                    continue
                nv = d[nk]
                if isinstance(nv, bool) or not isinstance(nv, (int, float)):
                    if isinstance(nv, str):
                        try:
                            d[nk] = float(nv)
                        except ValueError:
                            d[nk] = 0
                    else:
                        d[nk] = 0
            out[k] = d
        elif isinstance(v, str):
            c, _ = _sanitize_grading_output(v, [])
            out[k] = c
        else:
            out[k] = v
    return out


def _grade_fill_blank_to_db(sub: dict, assignment: dict, database, expected_submit_count: int = None,
                            overwrite_human: bool = False) -> dict:
    """填空题规则化自动批改并写库（供单评与批量复用）。

    规则判分失败（模板/答案配置缺失等）→ {"ok": False, "error"}，不写库。
    成功 → 写库字段与 AI 路径同构，graded_by="auto"（导出统计仍归 ai 分类，
    因为 is_ai_assisted=True 且 ai_score 非空）。
    overwrite_human：同 _ai_do_grade（P1 终审修复：默认不覆盖有效人工批改）。
    """
    result = grade_fill_blank_assignment(assignment, sub)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error", "自动批改失败")}

    sub_id = str(sub["_id"])
    # 写库前校验：评分期间学生重交则跳过（防止旧内容评分覆盖新提交）
    if not _submission_unchanged(database, sub_id, expected_submit_count):
        return {"ok": False, "error": "提交已在评分期间被学生重交，本次评分已跳过（请重新批改）"}

    now = datetime.now()
    max_score = _calc_max_score(assignment) or 0
    # 终审修复：满分无法计算（0/None）时优秀判定失义——阈值 0 下任何得分
    # （含 0 分）都判优秀；兜底 +inf 使 is_excellent 恒 False（不误判，宁缺勿滥）
    effective_threshold = _calc_excellent_threshold(assignment, max_score) if max_score > 0 else float("inf")

    # 规则批改评语含学生答案（可能带敏感内容），同样做内容安全过滤
    san_comment, san_suggestions = _sanitize_grading_output(
        result["ai_comment"], list(result["ai_suggestions"] or []))

    ai_fields = {
        "ai_score": result["score"],
        "ai_comment": san_comment,
        "ai_rubric": result["ai_rubric"],
        "ai_suggestions": san_suggestions,
        "ai_graded_at": now,
        "is_ai_assisted": True,
    }
    existing = database["gradings"].find_one({"submission_id": sub_id})

    update = {**ai_fields}
    # P1 终审修复：与 AI 路径一致——默认不覆盖有效人工批改（仅更新 ai_* 字段），
    # 批量任务显式 overwrite=True 时允许覆盖
    has_valid_human = bool(not overwrite_human and existing
                           and existing.get("graded_by") == "admin"
                           and not existing.get("superseded"))
    if not has_valid_human:
        update["score"] = result["score"]
        # 终审修复：与 ai_comment 一致使用净化后的评语（comment 当前为服务端模板
        # 字符串不含学生内容，但统一走净化值保持一致性——模板未来若引入学生答案
        # 不会产生存储型 XSS 面）
        update["comment"] = san_comment
        update["graded_by"] = "auto"
        update["graded_at"] = now
        update["is_excellent"] = result["score"] >= effective_threshold
    # 修复：与 AI 路径一致，新批改必须带 assignment_id / student_id——
    # 打包优秀作业、作业统计等按 assignment_id 查询 gradings 的功能依赖此字段
    update["assignment_id"] = str(assignment["_id"])
    update["student_id"] = sub.get("student_id", "")
    if existing:
        # $unset 清除重交标记（学生重交后旧批改被标记 superseded，重新批改即恢复）
        database["gradings"].update_one(
            {"submission_id": sub_id},
            {"$set": update, "$unset": {"superseded": "", "superseded_at": ""}},
        )
    else:
        # 单评与批量任务并发触发同一提交时，insert_one 会被 gradings.submission_id
        # 唯一索引拦截抛 DuplicateKeyError → 改为 upsert 原子写入
        database["gradings"].update_one(
            {"submission_id": sub_id},
            {"$set": update},
            upsert=True,
        )

    database["submissions"].update_one({"_id": ObjectId(sub_id)}, {"$set": {"status": "graded"}})
    return {"ok": True, "score": result["score"], "comment": result["comment"],
            "ai_rubric": result["ai_rubric"],
            "ai_suggestions": result["ai_suggestions"],
            "ai_comment": result["ai_comment"]}


@router.post("/{aid}/batch-ai-grade", dependencies=[Depends(_limit_body)])
def batch_ai_grade(aid: str, body: dict | None = None, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量 AI 评分（异步后台）。
    - class_ids: 班级 ID 列表，为空则全部
    - overwrite: 是否覆盖已人工批改的提交，默认 False
    - prompt_config: 自定义提示词配置
    - model_id: 指定使用的模型 ID，为空则使用默认
    """
    from tasks import submit_task, update_progress

    aid_oid = _parse_object_id(aid, "assignment_id")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment:
        raise HTTPException(404, "作业不存在")

    # 填空题批量自动批改：无模板文件无法逐空定位 → 快速失败，避免每份都报错
    if assignment.get("assignment_type") == "fill_blank" and not (
        assignment.get("template_files") or []
    ):
        raise HTTPException(400, "请先配置模板文件，再执行自动批改")

    body = body or {}
    class_ids = body.get("class_ids") or []
    overwrite = body.get("overwrite", False)
    model_id = body.get("model_id") if body else None
    if class_ids:
        if not isinstance(class_ids, list):
            raise HTTPException(400, "class_ids must be a list")
        for cid in class_ids:
            _parse_object_id(cid, "class_id")

    sub_query = {"assignment_id": aid}
    if class_ids:
        sub_query["class_id"] = {"$in": class_ids}

    # 终审修复（V4.4.7）：启动时不加载完整提交文档（files/学生代码可达 MB 级，
    # 几百份提交全量驻留内存）——只取 _id + student_id；评分循环内逐份
    # find_one 读取最新内容（下方 fresh 已是逐份读取，天然分批）
    subs = list(database["submissions"].find(sub_query, {"_id": 1, "student_id": 1}))
    if not subs:
        return {"task_id": None, "graded": 0, "failed": 0, "skipped": 0, "message": "该作业暂无提交"}

    # 终审十八批（P3）：预扫描改一次 $in 批量取回——原循环内逐份 find_one，
    # 几百份提交即几百次 DB 往返（同步端点占线程池，拖慢批量启动）。
    # superseded 过滤口径不变：被取代的旧批改视为不存在。
    _sub_ids_all = [str(_s["_id"]) for _s in subs]
    _existing_map = {g["submission_id"]: g for g in database["gradings"].find(
        {"submission_id": {"$in": _sub_ids_all}})} if _sub_ids_all else {}
    pending = []
    for sub in subs:
        sub_id = str(sub["_id"])
        existing = _existing_map.get(sub_id)
        if existing and existing.get("graded_by") == "admin" and not overwrite and not existing.get("superseded"):
            continue
        pending.append(sub)

    if not pending:
        return {"task_id": None, "graded": 0, "failed": 0, "skipped": len(subs), "message": "所有提交均已人工批改，如需覆盖请勾选「覆盖已人工批改」"}

    prompt_config = body.get("prompt_config") if body else None

    def _run_batch(tid: str):
        from tasks import is_cancelled
        graded, failed = 0, 0
        # 已有人工批改且未勾选覆盖的提交（任务开始前已排除）
        skipped = len(subs) - len(pending)
        results = []
        total = len(pending)
        # 修复：任务开始立即上报进度，避免首份评分期间前端一直显示"排队中"
        update_progress(tid, 0, total, f"开始评分（共 {total} 份）…")
        # 批量预加载学生姓名（修复 N+1）
        _stu_oids = [oid for oid in (_to_oid(s.get("student_id")) for s in pending) if oid is not None]
        _stu_names = {str(st["_id"]): st.get("name", "未知") for st in database["students"].find({"_id": {"$in": _stu_oids}})}
        for i, sub in enumerate(pending):
            # 修复：支持取消（每份前检查；取消后剩余提交计入 skipped）
            if is_cancelled(tid):
                skipped += total - i
                results.append("⏹ 任务已取消")
                break
            # 修复：重交快照竞态——评分前重新读取提交（用最新内容评分），
            # 并携带 submit_count 供 _ai_do_grade 写库前二次校验
            fresh = database["submissions"].find_one({"_id": sub["_id"]})
            if not fresh:
                failed += 1
                results.append(f"❌ 提交不存在：{sub.get('student_id', '')[:12]}…")
                update_progress(tid, i + 1, total, f"正在评分：{i+1}/{total}")
                continue
            # 终审修复（P2）：任务运行期间教师可能已人工批改该提交——
            # 未勾选覆盖时写库前二次校验（启动前的排除挡不住运行期的人工批改），
            # 防人工批改成果被任务静默冲掉
            if not overwrite:
                _existing_g = database["gradings"].find_one(
                    {"submission_id": str(sub["_id"]), "superseded": {"$ne": True}})
                if _existing_g and _existing_g.get("graded_by") == "admin":
                    skipped += 1
                    results.append("⏭ 已有人工批改，跳过")
                    update_progress(tid, i + 1, total, f"正在评分：{i+1}/{total}")
                    continue
            # 并发上限在 _ai_do_grade 内统一获取（单评与批量共享同一信号量）
            # P1 终审修复：透传 overwrite——批量勾选"覆盖人工批改"时允许 _ai_do_grade
            # 写 score（原仅在预扫描/运行期跳过，写库内层仍会静默覆盖，语义不一致）
            r = _ai_do_grade(fresh, assignment, database, prompt_config, model_id,
                             expected_submit_count=fresh.get("submit_count", 1),
                             overwrite_human=bool(overwrite))
            stu_name = _stu_names.get(str(sub.get("student_id")), "未知")
            if r.get("ok"):
                graded += 1
                results.append(f"✅ {stu_name}：{r['score']}分")
            else:
                failed += 1
                results.append(f"❌ {stu_name}：{r.get('error','未知错误')}")
            update_progress(tid, i + 1, total, f"正在评分：{stu_name} ({i+1}/{total})")
        # 修复（P2）：统计 TTL 缓存写后主动失效——批量批改可能一次改变大量
        # 提交的评分，任务结束统一失效统计缓存（含失败路径，取消也一并清掉）
        _stats_cache.invalidate(None)
        return {"graded": graded, "failed": failed, "skipped": skipped, "total": total, "details": results}

    tid = submit_task(_run_batch)
    return {"task_id": tid, "total": len(pending), "message": f"已开始后台评分，共 {len(pending)} 份提交"}


@router.post("/batch-ai-grade/{task_id}/cancel")
def batch_ai_grade_cancel(task_id: str, _=Depends(get_current_admin)):
    """取消批量 AI 评分任务（任务循环每份前检查后自行停止）。"""
    from tasks import cancel_task
    if not cancel_task(task_id):
        raise HTTPException(404, "任务不存在或已完成")
    return {"ok": True, "message": "已请求取消，任务将在当前份评分结束后停止"}


@router.get("/batch-ai-grade/{task_id}/status")
def batch_ai_grade_status(task_id: str, _=Depends(get_current_admin)):
    """查询批量 AI 评分进度。"""
    from tasks import get_task_status
    s = get_task_status(task_id)
    if not s:
        raise HTTPException(404, "任务不存在或已过期")
    return s