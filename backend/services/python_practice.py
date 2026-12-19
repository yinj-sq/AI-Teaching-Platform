"""Python 题库练习留痕、错题本与学情统计（V6.4）。

集合：
  python_practice_attempts  只追加的练习事件流（run / check / view_answer）
  python_practice_progress  每生每题一行当前状态（掌握/错题/待订正/练习进度）

所有写库路径都经过本模块的 grade_python_question / record_attempt；
接口层只做参数校验与响应拼装。
"""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from datetime import datetime, timedelta

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from services import python_bank_meta as meta
from utils import utcnow
from services.fill_blank_grading import (
    _align_student_blank,
    _answers_match,
    _extract_answer_from_line,
    _filtered_code_lines,
    _normalize_spaces,
    _parse_acceptable_answers,
    _scan_markers,
)

MARKERS = "①②③④⑤⑥⑦⑧⑨⑩"
ACTIONS = ("run", "check", "view_answer")
ACTION_LABELS = {"run": "运行代码", "check": "提交自测", "view_answer": "查看答案"}
STATUS_LABELS = {
    "mastered": "已掌握",
    "wrong": "答错待订正",
    "viewed": "看过答案",
    "attempted": "练习中",
}

logger = logging.getLogger("python_practice")
_index_lock = threading.Lock()
_indexed_dbs: set = set()


def _iso(dt) -> str | None:
    if isinstance(dt, datetime):
        return dt.isoformat(timespec="seconds")
    if dt is None:
        return None
    return str(dt)


def _sid(student: dict) -> str:
    return str(student.get("id") or student.get("_id") or "")


def _student_identity(student: dict) -> dict:
    return {
        "student_id": _sid(student),
        "student_no": str(student.get("student_id") or ""),
        "student_name": str(student.get("name") or ""),
        "class_id": str(student.get("class_id") or ""),
        "class_name": str(student.get("class_name") or ""),
    }


def ensure_indexes(database) -> None:
    """幂等创建索引（每进程每库只执行一次；任一索引失败不标记就绪，下次重试）。"""
    key = getattr(database, "name", None) or id(database)
    if key in _indexed_dbs:
        return
    with _index_lock:
        if key in _indexed_dbs:
            return
        try:
            att = database["python_practice_attempts"]
            att.create_index([("student_id", ASCENDING), ("created_at", DESCENDING)])
            att.create_index([("student_id", ASCENDING), ("question_id", ASCENDING)])
            att.create_index([("class_id", ASCENDING), ("created_at", DESCENDING)])
            att.create_index([("question_id", ASCENDING), ("created_at", DESCENDING)])
            att.create_index([("created_at", DESCENDING)])
            att.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
            prog = database["python_practice_progress"]
            prog.create_index([("student_id", ASCENDING), ("question_id", ASCENDING)], unique=True)
            prog.create_index([("class_id", ASCENDING), ("status", ASCENDING)])
            prog.create_index([("question_id", ASCENDING)])
            _indexed_dbs.add(key)
        except Exception as e:
            # 测试 FakeCollection 或瞬时 DB 异常：不标记就绪，后续请求仍会重试
            logger.warning("python_practice 索引初始化失败（将在下次请求重试）: %s", e)


def grade_python_question(q: dict, code: str) -> dict:
    """按题库模板提取学生每空答案并与参考答案比对（仅供练习自测）。

    只返回逐空对错与得分，不返回参考答案（保持“先练后看答案”）。
    """
    template = str(q.get("template") or "")
    blanks = q.get("blanks") or []
    total = len(blanks)
    if not template or not blanks:
        return {"ok": False, "error": "该题未配置可自测的填空答案"}
    try:
        tpl_lines = template.splitlines()
        stu_lines = str(code or "").splitlines()
        marker_to_line = _scan_markers(tpl_lines)
        tpl_filtered = _filtered_code_lines(tpl_lines)
        stu_filtered = _filtered_code_lines(stu_lines)
        details = []
        correct = 0
        for i, b in enumerate(blanks, start=1):
            label = MARKERS[i - 1] if i <= 10 else str(i)
            accepted: list[str] = []
            for v in (b.get("answers") or []):
                for a in _parse_acceptable_answers(str(v)):
                    if a not in accepted:
                        accepted.append(a)
            accepted_norm = [_normalize_spaces(a) for a in accepted]
            student_answer = None
            lineno = marker_to_line.get(i)
            if lineno is not None and lineno < len(tpl_lines):
                aligned = _align_student_blank(
                    tpl_lines[lineno], lineno, stu_lines, tpl_filtered, stu_filtered
                )
                if aligned is not None and aligned < len(stu_lines):
                    student_answer = _extract_answer_from_line(
                        stu_lines[aligned], tpl_lines[lineno], i
                    )
            matched = bool(student_answer and accepted and _answers_match(student_answer, accepted, accepted_norm))
            if matched:
                correct += 1
            details.append({
                "blank_no": i,
                "label": label,
                "student_answer": student_answer or "",
                "is_correct": matched,
                "status": "correct" if matched else ("empty" if not student_answer else "wrong"),
            })
        score = round(correct / total * 100, 2) if total else 0.0
        passed = total > 0 and correct == total
        if passed:
            comment = f"全部 {total} 空都正确，已标记为掌握！"
        else:
            comment = f"答对 {correct}/{total} 空，请订正标红的空后再次提交自测。"
        return {
            "ok": True,
            "score": score,
            "passed": passed,
            "correct_blanks": correct,
            "total_blanks": total,
            "blanks": details,
            "comment": comment,
        }
    except Exception:
        return {"ok": False, "error": "自测判分失败，请检查代码后重试"}


# ── 练习留痕写入 ─────────────────────────────────────────────────────────

def record_attempt(database, student: dict, q: dict, action: str,
                   *, code: str = "", run_result: dict | None = None,
                   grade: dict | None = None) -> dict | None:
    """记录一次练习事件并原子更新该生该题当前进度。返回进度摘要（失败返回 None）。

    并发安全：progress 使用 MongoDB 聚合管道 upsert（$inc / 条件 $cond）单次原子
    更新，多个标签页同时 run/check 不会丢计数，也不会把已掌握回退为练习中。
    """
    if action not in ACTIONS:
        return None
    ident = _student_identity(student)
    sid = ident["student_id"]
    qid = str(q.get("id") or "")
    if not sid or not qid:
        return None
    try:
        ensure_indexes(database)
        now = datetime.now()
        e = meta.enrich_question(q)
        base_meta = {
            "question_id": qid,
            "folder": str(q.get("folder") or ""),
            "title": str(q.get("title") or ""),
            "difficulty": e.get("difficulty", 1),
            "knowledge_points": e.get("knowledge_points", []),
        }
        attempt = {
            **ident,
            **base_meta,
            "action": action,
            "created_at": now,
            "expires_at": utcnow() + timedelta(days=180),
        }
        if action == "run":
            rr = run_result or {}
            attempt.update({
                "returncode": int(rr.get("returncode") or 0),
                "timed_out": bool(rr.get("timed_out", False)),
                "stdout_preview": str(rr.get("stdout") or "")[:500],
                "stderr_preview": str(rr.get("stderr") or "")[:300],
                "code": str(code or "")[:1000],
            })
        elif action == "check":
            g = grade or {}
            attempt.update({
                "passed": bool(g.get("passed")),
                "score": float(g.get("score") or 0),
                "correct_blanks": int(g.get("correct_blanks") or 0),
                "total_blanks": int(g.get("total_blanks") or 0),
                "blanks": [{
                    "blank_no": b.get("blank_no"),
                    "label": str(b.get("label") or "")[:8],
                    "is_correct": bool(b.get("is_correct")),
                    "status": str(b.get("status") or "")[:12],
                    "student_answer": str(b.get("student_answer") or "")[:120],
                } for b in (g.get("blanks") or [])[:12]],
                "code": str(code or "")[:1000],
            })
        elif action == "view_answer":
            attempt["viewed_answer"] = True
        database["python_practice_attempts"].insert_one(attempt)

        def _inc(field: str, delta: int) -> dict:
            return {"$add": [{"$ifNull": [f"${field}", 0]}, delta]}

        check_passed = action == "check" and bool((grade or {}).get("passed"))
        check_failed = action == "check" and not check_passed
        score = float((grade or {}).get("score") or 0)
        prev_mastered = {"$ifNull": ["$mastered", False]}
        prev_best = {"$ifNull": ["$best_score", 0]}
        prev_status = {"$ifNull": ["$status", ""]}
        prev_viewed = {"$eq": [{"$ifNull": ["$viewed_answer", False]}, True]}
        set_fields = {
            **ident,
            **base_meta,
            "created_at": {"$ifNull": ["$created_at", now]},
            "first_attempt_at": {"$ifNull": ["$first_attempt_at", now]},
            "updated_at": now,
            "last_action": action,
            "last_attempt_at": now,
            "run_count": _inc("run_count", 1 if action == "run" else 0),
            "check_count": _inc("check_count", 1 if action == "check" else 0),
            "view_answer_count": _inc("view_answer_count", 1 if action == "view_answer" else 0),
            "wrong_count": _inc("wrong_count", 1 if check_failed else 0),
            "viewed_answer": True if action == "view_answer" else {"$ifNull": ["$viewed_answer", False]},
            "best_score": {"$cond": [{"$gte": [prev_best, score]}, prev_best, score]} if action == "check" else prev_best,
        }
        for key in ("last_score", "last_passed", "last_correct_blanks", "last_total_blanks"):
            set_fields[key] = {"$ifNull": [f"${key}", None]}
        if action == "run":
            rr = run_result or {}
            set_fields["last_run_at"] = now
            set_fields["last_returncode"] = int(rr.get("returncode") or 0)
        elif action == "view_answer":
            set_fields["viewed_answer"] = True
            set_fields["last_viewed_at"] = now
        elif action == "check":
            g = grade or {}
            set_fields.update({
                "last_check_at": now,
                "last_score": score,
                "last_passed": check_passed,
                "last_correct_blanks": int(g.get("correct_blanks") or 0),
                "last_total_blanks": int(g.get("total_blanks") or 0),
            })
        if check_passed:
            set_fields["mastered"] = True
            # 首次通过取当前时间；已掌握状态下的重复全对保留原掌握时间
            set_fields["mastered_at"] = {"$cond": [prev_mastered, {"$ifNull": ["$mastered_at", now]}, now]}
            set_fields["status"] = "mastered"
            # 标记“看过答案后通过”，方便教师识别（掌握记录仍保留）
            set_fields["passed_after_view"] = {"$or": [prev_viewed, {"$ifNull": ["$passed_after_view", False]}]}
        elif action == "check":
            # 掌握后再次答错：回退为错题待订正，重新全对后恢复掌握
            set_fields["mastered"] = False
            set_fields["mastered_at"] = None
            set_fields["passed_after_view"] = False
            set_fields["status"] = "wrong"
        elif action == "view_answer":
            set_fields["mastered"] = prev_mastered
            set_fields["mastered_at"] = {"$ifNull": ["$mastered_at", None]}
            set_fields["status"] = {"$cond": [prev_mastered, "mastered",
                                              {"$cond": [{"$eq": [prev_status, "wrong"]}, "wrong", "viewed"]}]}
        else:
            set_fields["mastered"] = prev_mastered
            set_fields["mastered_at"] = {"$ifNull": ["$mastered_at", None]}
            set_fields["status"] = {"$cond": [prev_mastered, "mastered",
                                              {"$cond": [{"$in": [prev_status, ["wrong", "viewed"]]},
                                                         prev_status, "attempted"]}]}
        col = database["python_practice_progress"]
        flt = {"student_id": sid, "question_id": qid}
        pipeline = [{"$set": set_fields}]
        for _attempt in range(2):
            try:
                col.update_one(flt, pipeline, upsert=True)
                break
            except DuplicateKeyError:
                if _attempt == 1:
                    raise
                # 并发首次 upsert 撞唯一索引：文档已存在，重试一次即走更新
                continue
        doc = col.find_one(flt) or {}
        st = doc.get("status") or "attempted"
        return {
            "question_id": qid,
            "status": st,
            "status_label": STATUS_LABELS.get(st, st),
            "mastered": bool(doc.get("mastered")),
            "best_score": float(doc.get("best_score") or 0),
            "wrong_count": int(doc.get("wrong_count") or 0),
            "check_count": int(doc.get("check_count") or 0),
            "run_count": int(doc.get("run_count") or 0),
            "view_answer_count": int(doc.get("view_answer_count") or 0),
        }
    except Exception as e:
        logger.warning("练习留痕写入失败: student=%s qid=%s action=%s err=%s", sid, qid, action, e)
        return None


def record_run_event(database, student: dict, qid: str, code: str, result: dict) -> dict | None:
    """由 /student/run-code 调用：按 qid 查题并记录 run 事件（异常不影响运行结果）。"""
    try:
        from routers.student_python_bank import _find_question
        q = _find_question(qid)
    except Exception:
        return None
    return record_attempt(database, student, q, "run", code=code, run_result=result)


# ── 学生看板 ─────────────────────────────────────────────────────────────

def _attempt_public(doc: dict, student: dict | None = None) -> dict:
    out = {
        "id": str(doc.get("_id") or ""),
        "question_id": str(doc.get("question_id") or ""),
        "folder": str(doc.get("folder") or ""),
        "title": str(doc.get("title") or ""),
        "action": doc.get("action", ""),
        "action_label": ACTION_LABELS.get(doc.get("action", ""), doc.get("action", "")),
        "created_at": _iso(doc.get("created_at")),
    }
    for k in ("passed", "score", "correct_blanks", "total_blanks", "returncode"):
        if doc.get(k) is not None:
            out[k] = doc.get(k)
    if student is not None:
        out["student_id"] = str(doc.get("student_id") or "")
        out["student_no"] = str(doc.get("student_no") or "")
        out["student_name"] = str(doc.get("student_name") or "")
    return out


def _progress_public(doc: dict) -> dict:
    status = doc.get("status") or "attempted"
    return {
        "question_id": str(doc.get("question_id") or ""),
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "mastered": bool(doc.get("mastered")),
        "best_score": float(doc.get("best_score") or 0),
        "last_score": doc.get("last_score"),
        "last_passed": doc.get("last_passed"),
        "wrong_count": int(doc.get("wrong_count") or 0),
        "run_count": int(doc.get("run_count") or 0),
        "check_count": int(doc.get("check_count") or 0),
        "view_answer_count": int(doc.get("view_answer_count") or 0),
        "viewed_answer": bool(doc.get("viewed_answer")),
        "passed_after_view": bool(doc.get("passed_after_view")),
        "last_action": doc.get("last_action", ""),
        "last_attempt_at": _iso(doc.get("last_attempt_at")),
        "mastered_at": _iso(doc.get("mastered_at")),
    }


def get_student_dashboard(database, student: dict, questions: list[dict], graph: dict | None = None) -> dict:
    ensure_indexes(database)
    sid = _sid(student)
    graph = graph or meta.load_knowledge_graph()
    nodes_meta = [n for n in (graph.get("nodes") or []) if isinstance(n, dict)]
    edges = meta.graph_edges()
    qmeta = {str(q.get("id")): meta.enrich_question(q) for q in questions if q.get("id")}

    p_docs = list(database["python_practice_progress"].find({"student_id": sid})) if sid else []
    # 只统计当前题库仍存在的题目，避免删题/旧数据使掌握率超过 100%
    p_by_q = {str(d.get("question_id")): d for d in p_docs if str(d.get("question_id")) in qmeta}
    attempts = []
    if sid:
        attempts = list(database["python_practice_attempts"].find(
            {"student_id": sid}).sort("created_at", DESCENDING).limit(30))

    total = len(questions)
    valid_docs = list(p_by_q.values())
    mastered_count = sum(1 for d in valid_docs if d.get("mastered"))
    wrong_count = sum(1 for d in valid_docs if not d.get("mastered") and d.get("status") == "wrong")
    viewed_count = sum(1 for d in valid_docs if not d.get("mastered") and d.get("status") == "viewed")
    attempted_count = len(valid_docs)
    try:
        total_attempts = database["python_practice_attempts"].count_documents({"student_id": sid}) if sid else 0
    except Exception:
        total_attempts = len(attempts)

    diff_stats = []
    labels = meta.difficulty_labels()
    for d in (1, 2, 3):
        qs_d = [q for q in questions if int(q.get("difficulty") or 1) == d]
        pd = [p_by_q.get(str(q.get("id"))) for q in qs_d]
        pd = [x for x in pd if x]
        m = sum(1 for x in pd if x.get("mastered"))
        w = sum(1 for x in pd if not x.get("mastered") and x.get("status") == "wrong")
        info = labels.get(str(d)) or {"label": str(d), "stars": "", "color": "#64748b"}
        diff_stats.append({
            "value": d,
            "label": info.get("label", str(d)),
            "stars": info.get("stars", ""),
            "color": info.get("color", "#64748b"),
            "total": len(qs_d),
            "attempted": len(pd),
            "mastered": m,
            "wrong": w,
            "mastery_percent": round(m / len(qs_d) * 100, 1) if qs_d else 0.0,
        })

    kp_stats = []
    for node in nodes_meta:
        nid = str(node.get("id"))
        qids = [str(q.get("id")) for q in questions if nid in (q.get("knowledge_points") or [])]
        pd = [p_by_q.get(qid) for qid in qids]
        pd = [x for x in pd if x]
        m = sum(1 for x in pd if x.get("mastered"))
        w = sum(1 for x in pd if not x.get("mastered") and x.get("status") == "wrong")
        n_total = len(qids)
        if n_total and (m >= n_total or (n_total >= 3 and m >= 3 and m / n_total >= 0.8)):
            state = "mastered"
        elif pd:
            state = "learning"
        else:
            state = "not_started"
        kp_stats.append({
            "id": nid,
            "name": node.get("name") or nid,
            "category": node.get("category", ""),
            "difficulty": node.get("difficulty", 1),
            "description": node.get("description", ""),
            "prerequisites": meta.normalize_str_list(node.get("prerequisites")),
            "total": n_total,
            "attempted": len(pd),
            "mastered": m,
            "wrong": w,
            "mastery_percent": round(m / n_total * 100, 1) if n_total else 0.0,
            "status": state,
        })

    wrong_book = []
    mastered_questions = []
    for qid, doc in p_by_q.items():
        q = next((x for x in questions if str(x.get("id")) == qid), None)
        if not q:
            continue
        item = meta.question_meta(q)
        item.update(_progress_public(doc))
        if doc.get("mastered"):
            mastered_questions.append(item)
        elif doc.get("status") in ("wrong", "viewed"):
            # 错题本只放答错待订正 / 看过答案待订正；仅运行过的题保留在进度与最近记录里
            wrong_book.append(item)

    def _wb_order(it):
        pr = {"wrong": 0, "viewed": 1, "attempted": 2}.get(it.get("status"), 3)
        return (pr, -int(it.get("wrong_count") or 0), it.get("last_attempt_at") or "")

    wrong_book.sort(key=_wb_order)
    mastered_questions.sort(key=lambda it: it.get("mastered_at") or "", reverse=True)

    return {
        "summary": {
            "total_questions": total,
            "attempted": attempted_count,
            "mastered": mastered_count,
            "wrong": wrong_count,
            "viewed": viewed_count,
            "total_attempts": total_attempts,
            "mastery_percent": round(mastered_count / total * 100, 1) if total else 0.0,
        },
        "difficulty": diff_stats,
        "knowledge_nodes": kp_stats,
        "knowledge_edges": edges,
        "wrong_book": wrong_book,
        "mastered_questions": mastered_questions,
        "recent_attempts": [_attempt_public(d) for d in attempts],
        "progress": {qid: _progress_public(doc) for qid, doc in p_by_q.items()},
        "difficulty_labels": labels,
        "graph": {
            "title": graph.get("title", "Python 知识点图谱"),
            "description": graph.get("description", ""),
            "nodes": [{
                "id": n.get("id"), "name": n.get("name"), "category": n.get("category", ""),
                "difficulty": n.get("difficulty", 1), "description": n.get("description", ""),
                "prerequisites": meta.normalize_str_list(n.get("prerequisites")),
            } for n in nodes_meta],
            "edges": edges,
        },
    }


# ── 教师端学情分析 ───────────────────────────────────────────────────────

def get_teacher_analytics(database, questions: list[dict], class_id: str = "", days: int = 30) -> dict:
    ensure_indexes(database)
    cid = str(class_id or "").strip()
    stu_filter: dict = {"is_active": True}
    if cid:
        try:
            stu_filter["class_id"] = ObjectId(cid)
        except (InvalidId, TypeError):
            stu_filter["class_id"] = cid
    students = list(database["students"].find(stu_filter))
    if cid and not students:
        students = list(database["students"].find({"is_active": True, "class_id": cid}))

    # 班级名映射（students 文档通常只存 class_id；同时修正转班后按当前班级统计）
    class_names: dict[str, str] = {}
    try:
        c_oids = []
        for s_doc in students:
            raw = s_doc.get("class_id")
            if isinstance(raw, ObjectId):
                c_oids.append(raw)
            elif isinstance(raw, str):
                try:
                    c_oids.append(ObjectId(raw))
                except (InvalidId, TypeError):
                    pass
        if c_oids:
            for cl in database["classes"].find({"_id": {"$in": c_oids}}):
                class_names[str(cl["_id"])] = str(cl.get("class_name") or "")
    except Exception:
        pass

    active_sids = [_sid(s_doc) for s_doc in students if _sid(s_doc)]
    active_set = set(active_sids)
    if active_set:
        progress_docs = list(database["python_practice_progress"].find(
            {"student_id": {"$in": list(active_set)}}))
    else:
        progress_docs = []

    try:
        days_n = max(1, min(int(days or 30), 365))
    except (TypeError, ValueError):
        days_n = 30
    since = datetime.now() - timedelta(days=days_n)
    if active_set:
        a_filter: dict = {"student_id": {"$in": list(active_set)}, "created_at": {"$gte": since}}
        try:
            attempts_count = database["python_practice_attempts"].count_documents(a_filter)
            recent_attempts = list(database["python_practice_attempts"].find(a_filter).sort(
                "created_at", DESCENDING).limit(30))
        except Exception:
            attempts_count = 0
            recent_attempts = []
    else:
        attempts_count = 0
        recent_attempts = []

    qmeta = {str(q.get("id")): meta.enrich_question(q) for q in questions}
    q_prog = defaultdict(list)
    kp_prog = defaultdict(list)
    stu_prog = defaultdict(list)
    for doc in progress_docs:
        qid = str(doc.get("question_id") or "")
        q_prog[qid].append(doc)
        stu_prog[str(doc.get("student_id") or "")].append(doc)
        for kp in (doc.get("knowledge_points") or []):
            kp_prog[str(kp)].append(doc)

    total_students = len(students)
    active_students = len(active_set)
    mastered_records = sum(1 for d in progress_docs if d.get("mastered"))
    wrong_records = sum(1 for d in progress_docs if not d.get("mastered") and d.get("status") == "wrong")

    question_stats = []
    for qid, e in qmeta.items():
        rows = q_prog.get(qid) or []
        if not rows:
            continue
        mastered = sum(1 for d in rows if d.get("mastered"))
        wrong = sum(1 for d in rows if not d.get("mastered") and d.get("status") == "wrong")
        attempts_sum = sum(int(d.get("run_count") or 0) + int(d.get("check_count") or 0)
                           + int(d.get("view_answer_count") or 0) for d in rows)
        question_stats.append({
            **meta.question_meta(next(q for q in questions if str(q.get("id")) == qid)),
            "students": len(rows),
            "mastered": mastered,
            "wrong": wrong,
            "attempts": attempts_sum,
            "pass_rate": round(mastered / len(rows) * 100, 1) if rows else 0.0,
        })
    question_stats.sort(key=lambda it: (-it["wrong"], -it["students"], it["id"]))

    kp_stats = []
    for node in meta.graph_nodes():
        nid = str(node.get("id"))
        rows = kp_prog.get(nid) or []
        mastered = sum(1 for d in rows if d.get("mastered"))
        wrong = sum(1 for d in rows if not d.get("mastered") and d.get("status") == "wrong")
        learners = len({str(d.get("student_id") or "") for d in rows})
        kp_stats.append({
            "id": nid,
            "name": node.get("name") or nid,
            "category": node.get("category", ""),
            "difficulty": node.get("difficulty", 1),
            "students": learners,
            "mastered": mastered,
            "wrong": wrong,
            "records": len(rows),
            "mastery_percent": round(mastered / len(rows) * 100, 1) if rows else 0.0,
        })

    diff_stats = []
    labels = meta.difficulty_labels()
    for d in (1, 2, 3):
        qs_d = [qid for qid, e in qmeta.items() if e.get("difficulty") == d]
        rows = [doc for qid in qs_d for doc in (q_prog.get(qid) or [])]
        m = sum(1 for x in rows if x.get("mastered"))
        w = sum(1 for x in rows if not x.get("mastered") and x.get("status") == "wrong")
        info = labels.get(str(d)) or {"label": str(d), "stars": "", "color": "#64748b"}
        diff_stats.append({
            "value": d, "label": info.get("label", str(d)),
            "stars": info.get("stars", ""), "color": info.get("color", "#64748b"),
            "questions": len(qs_d), "records": len(rows), "mastered": m, "wrong": w,
            "mastery_percent": round(m / len(rows) * 100, 1) if rows else 0.0,
        })

    student_rows = []
    for stu in students:
        sid = _sid(stu)
        rows = stu_prog.get(sid) or []
        attempts_sum = sum(int(d.get("run_count") or 0) + int(d.get("check_count") or 0)
                           + int(d.get("view_answer_count") or 0) for d in rows)
        last = max((d.get("last_attempt_at") for d in rows if d.get("last_attempt_at")), default=None)
        cid_str = str(stu.get("class_id") or "")
        student_rows.append({
            "student_id": sid,
            "student_no": str(stu.get("student_id") or ""),
            "name": str(stu.get("name") or ""),
            "class_id": cid_str,
            "class_name": str(stu.get("class_name") or class_names.get(cid_str, "")),
            "attempted": len(rows),
            "mastered": sum(1 for d in rows if d.get("mastered")),
            "wrong": sum(1 for d in rows if not d.get("mastered") and d.get("status") == "wrong"),
            "attempts": attempts_sum,
            "last_attempt_at": _iso(last),
        })
    student_rows.sort(key=lambda it: (-it["wrong"], -it["mastered"], it["student_no"]))

    total_q = len(questions)
    return {
        "summary": {
            "total_students": total_students,
            "active_students": active_students,
            "mastered_records": mastered_records,
            "wrong_records": wrong_records,
            "attempts": attempts_count,
            "mastery_percent": round(mastered_records / (total_students * total_q) * 100, 1)
            if total_students and total_q else 0.0,
            "days": days_n,
            "total_questions": total_q,
        },
        "difficulty": diff_stats,
        "knowledge_nodes": kp_stats,
        "knowledge_edges": meta.graph_edges(),
        "questions": question_stats,
        "students": student_rows,
        "recent_attempts": [_attempt_public(d, student={"id": d.get("student_id")}) for d in recent_attempts],
    }
