# -*- coding: utf-8 -*-
"""V6.4 Python 题库：知识图谱/难度分层、练习留痕、错题本、学情分析与 AI 辅助流程图测试。"""
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from bson import ObjectId

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from services import python_bank_meta as meta  # noqa: E402
from services import python_practice as practice  # noqa: E402
from services import ai_flowchart  # noqa: E402

MARKERS = "①②③④⑤⑥⑦⑧⑨⑩"


def _bank():
    return json.loads((BACKEND / "assets" / "python_bank" / "questions.json").read_text(encoding="utf-8"))["questions"]


def _code(q):
    code = q["template"]
    for i, b in enumerate(q.get("blanks") or []):
        if i < len(MARKERS):
            code = code.replace(MARKERS[i], str((b.get("answers") or ["____"])[0]), 1)
    return code


# ── 数据与知识图谱 ────────────────────────────────────────────────────────

def test_questions_have_difficulty_and_knowledge_points():
    graph = meta.load_knowledge_graph()
    node_ids = {n["id"] for n in graph["nodes"]}
    assert len(node_ids) >= 12
    questions = _bank()
    dist = {1: 0, 2: 0, 3: 0}
    for q in questions:
        assert q["difficulty"] in (1, 2, 3), q["id"]
        dist[q["difficulty"]] += 1
        pts = q.get("knowledge_points")
        assert isinstance(pts, list) and pts, q["id"]
        assert all(p in node_ids for p in pts), (q["id"], pts)
    # 三个难度层都要有题目（基础/进阶/挑战）
    assert dist[1] > 10 and dist[2] > 10 and dist[3] > 0, dist
    for n in graph["nodes"]:
        for pre in n.get("prerequisites") or []:
            assert pre in node_ids, (n["id"], pre)
    # q3（C2-13 列表+双循环）属于挑战；简单输入输出题不应为挑战
    q3 = next(q for q in questions if q["id"] == "q3")
    assert q3["difficulty"] == 3
    assert "list" in q3["knowledge_points"]
    assert meta.difficulty_info(1)["label"] == "基础"
    assert meta.difficulty_info(3)["stars"] == "★★★"


def test_public_list_detail_include_meta():
    from routers.student_python_bank import list_python_bank, get_python_question
    listing = list_python_bank(_=None)
    assert listing["count"] == len(_bank())
    sample = listing["items"][0]
    for k in ("difficulty", "difficulty_label", "difficulty_stars", "knowledge_points", "knowledge_names"):
        assert k in sample
    basic = list_python_bank(_=None, difficulty=1)
    assert basic["count"] > 10 and all(it["difficulty"] == 1 for it in basic["items"])
    kp = list_python_bank(_=None, knowledge="list")
    assert kp["count"] >= 1 and all("list" in it["knowledge_points"] for it in kp["items"])
    detail = get_python_question("q98", _=None)
    assert detail["difficulty"] in (1, 2, 3) and detail["knowledge_names"]


# ── 自测判分 ──────────────────────────────────────────────────────────────

def test_grade_python_question_correct_wrong_and_empty():
    q3 = next(q for q in _bank() if q["id"] == "q3")
    good = practice.grade_python_question(q3, _code(q3))
    assert good["ok"] and good["passed"] is True
    assert good["score"] == 100.0 and good["correct_blanks"] == 3
    assert all(b["is_correct"] for b in good["blanks"])
    # 未替换占位符 → 全部未作答
    empty = practice.grade_python_question(q3, q3["template"])
    assert empty["passed"] is False and empty["correct_blanks"] == 0
    assert all(b["status"] == "empty" for b in empty["blanks"])
    # 改错一个空：只错该空，且不泄露参考答案
    wrong_code = _code(q3).replace("score.append(   a   )", "score.append(1)")
    wrong = practice.grade_python_question(q3, wrong_code)
    assert wrong["passed"] is False and wrong["correct_blanks"] == 2
    assert wrong["blanks"][1]["is_correct"] is False
    assert "answers" not in wrong and "accepted" not in wrong


def test_grade_tolerates_comment_and_blank_line_edits():
    q100 = next(q for q in _bank() if q["id"] == "q100")
    good = _code(q100)
    edited = "# 我的注释\n\n" + good.replace("  # ", "  # 改过的注释 ")
    r = practice.grade_python_question(q100, edited)
    assert r["ok"] and r["passed"] is True, r
    # 顶部额外加 3 行学生辅助代码，仍应按行结构对齐正确判分（原实现仅 ±2 行会全部误判未作答）
    q2 = next(q for q in _bank() if q["id"] == "q2")
    r2 = practice.grade_python_question(q2, "a = 1\nb = 2\nc = a + b\n" + _code(q2))
    assert r2["ok"] and r2["passed"] is True, r2


def test_grade_accepts_python_equivalent_answers():
    bank = {q["id"]: q for q in _bank()}
    q2 = bank["q2"]
    # 保留模板结构/空白，只把空白内答案改写成学生常见等价写法
    good = _code(q2).replace("   s-3   ", "   (s - 3)   ")
    good = good.replace("   s>10   ", "   10<s   ")
    r = practice.grade_python_question(q2, good)
    assert r["ok"] and r["passed"] is True, r
    q231 = bank["q231"]
    good231 = _code(q231).replace('"#"', "'#'")
    r2 = practice.grade_python_question(q231, good231)
    assert r2["ok"] and r2["passed"] is True, r2


def test_every_bank_question_reference_code_scores_full():
    """全 123 题参考答案代码替换后自测必须 100 分（防止题库数据/判分回归）。"""
    failures = []
    for q in _bank():
        r = practice.grade_python_question(q, _code(q))
        if not r.get("ok") or not r.get("passed") or r.get("score") != 100.0:
            failures.append((q["id"], r.get("score"), r.get("correct_blanks"), r.get("total_blanks")))
    assert not failures, failures[:10]


# ── 练习留痕 / 错题本 / 学情分析（真实 MongoDB 测试库） ────────────────────

def _mongo_available():
    try:
        from database import get_client
        get_client().admin.command("ping")
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _mongo_available(), reason="MongoDB 不可用")
def test_practice_tracking_wrong_book_and_analytics():
    from database import get_db
    db = get_db()
    questions = _bank()
    q3 = next(q for q in questions if q["id"] == "q3")
    q98 = next(q for q in questions if q["id"] == "q98")

    cid = ObjectId()
    sid = ObjectId()
    tag = f"v64test_{sid}"
    student_id = str(sid)
    student_no = tag
    student = {
        "id": student_id, "student_id": student_no, "name": "练习测试同学",
        "class_id": str(cid), "class_name": "V64测试班",
    }
    try:
        db["classes"].insert_one({"_id": cid, "class_name": "V64测试班", "grade": "测试", "is_active": True})
        db["students"].insert_one({
            "_id": sid, "student_id": student_no, "name": "练习测试同学",
            "class_id": cid, "invite_code": "INV-V64-TEST", "is_active": True, "token_version": 0,
        })
        # 1) 运行留痕
        r = practice.record_attempt(db, student, q98, "run", code=_code(q98),
                                    run_result={"stdout": "ok", "returncode": 0})
        assert r and r["status"] == "attempted" and r["run_count"] == 1
        # 2) 自测错误 → 进入错题本
        bad_code = _code(q3).replace("score.append(   a   )", "score.append(1)")
        grade_bad = practice.grade_python_question(q3, bad_code)
        r2 = practice.record_attempt(db, student, q3, "check", code=bad_code, grade=grade_bad)
        assert r2["status"] == "wrong" and r2["wrong_count"] == 1 and r2["mastered"] is False
        dash = practice.get_student_dashboard(db, student, questions)
        assert dash["summary"]["total_questions"] == len(questions)
        assert dash["summary"]["wrong"] == 1
        assert any(it["id"] == "q3" for it in dash["wrong_book"])
        assert any(it["id"] == "q3" for it in dash["wrong_book"] if it["status"] == "wrong")
        assert len(dash["knowledge_nodes"]) >= 12
        assert any(n["id"] == "list" for n in dash["knowledge_nodes"])
        assert dash["knowledge_edges"]
        assert dash["recent_attempts"] and dash["recent_attempts"][0]["action"] == "check"
        # 3) 查看答案 → 状态 viewed（不直接算掌握）
        r3 = practice.record_attempt(db, student, q98, "view_answer")
        assert r3["status"] == "viewed" and r3["mastered"] is False
        # 4) 自测全对 → 掌握并从错题本移除
        grade_ok = practice.grade_python_question(q3, _code(q3))
        r4 = practice.record_attempt(db, student, q3, "check", code=_code(q3), grade=grade_ok)
        assert r4["status"] == "mastered" and r4["mastered"] is True
        dash2 = practice.get_student_dashboard(db, student, questions)
        assert dash2["summary"]["mastered"] == 1
        assert all(it["id"] != "q3" for it in dash2["wrong_book"])
        assert any(it["id"] == "q3" for it in dash2["mastered_questions"])
        assert dash2["progress"]["q3"]["mastered"] is True
        # q98 仅看过答案 → 仍在待订正列表
        assert any(it["id"] == "q98" for it in dash2["wrong_book"])
        # 4.5) 已掌握后再次答错 → 回退错题本；重新全对恢复掌握
        r5 = practice.record_attempt(db, student, q3, "check", code=bad_code, grade=grade_bad)
        assert r5["status"] == "wrong" and r5["mastered"] is False
        assert any(it["id"] == "q3" for it in practice.get_student_dashboard(db, student, questions)["wrong_book"])
        r6 = practice.record_attempt(db, student, q3, "check", code=_code(q3), grade=grade_ok)
        assert r6["status"] == "mastered" and r6["mastered"] is True
        # 看过答案后通过 → passed_after_view 标记
        g98 = practice.grade_python_question(q98, _code(q98))
        r7 = practice.record_attempt(db, student, q98, "check", code=_code(q98), grade=g98)
        assert r7["mastered"] is True
        d98 = practice.get_student_dashboard(db, student, questions)["progress"]["q98"]
        assert d98["passed_after_view"] is True
        # 5) 教师学情分析
        an = practice.get_teacher_analytics(db, questions, class_id=str(cid), days=30)
        assert an["summary"]["total_students"] >= 1
        assert an["summary"]["active_students"] >= 1
        assert an["summary"]["mastered_records"] >= 1
        assert any(q["id"] == "q3" for q in an["questions"])
        stu_row = next((x for x in an["students"] if x["student_id"] == student_id), None)
        assert stu_row and stu_row["mastered"] >= 2 and stu_row["class_name"] == "V64测试班"
        assert len(an["knowledge_nodes"]) >= 12
        # 6) 另一学生的数据不能串到本学生
        other = {"id": "v64-other-sid", "student_id": "v64-other", "name": "其他", "class_id": str(cid)}
        dash3 = practice.get_student_dashboard(db, other, questions)
        assert dash3["summary"]["mastered"] == 0 and dash3["summary"]["attempted"] == 0
    finally:
        db["python_practice_attempts"].delete_many({"student_id": {"$in": [student_id, "v64-other-sid"]}})
        db["python_practice_progress"].delete_many({"student_id": {"$in": [student_id, "v64-other-sid"]}})
        db["students"].delete_one({"_id": sid})
        db["classes"].delete_one({"_id": cid})


# ── AI 辅助流程图 ─────────────────────────────────────────────────────────

def test_sanitize_ai_flowchart_and_layout():
    raw = {
        "title": "测试",
        "nodes": [
            {"id": "a", "shape": "startend", "label": "开始"},
            {"id": "b", "shape": "io", "label": "输入 n"},
            {"id": "c", "shape": "decision", "label": "n > 0 ?"},
            {"id": "d", "shape": "process", "label": "输出 n"},
            {"id": "e", "shape": "startend", "label": "结束"},
            {"id": "bad", "shape": "danger", "label": "未知形状"},
        ],
        "edges": [
            {"from": "a", "to": "b"}, {"from": "b", "to": "c"},
            {"from": "c", "to": "d", "label": "是"}, {"from": "c", "to": "e", "label": "否"},
            {"from": "d", "to": "c", "label": "循环"},
            {"from": "a", "to": "不存在"},
        ],
    }
    doc = ai_flowchart.sanitize_ai_flowchart(raw, model_name="m")
    assert doc["ok"] and doc["ai_generated"] is True and doc["ai_model"] == "m"
    ids = {n["id"] for n in doc["nodes"]}
    assert len(ids) == len(doc["nodes"])
    # 模型返回的保留 id `_ai_start` 不能与自动补全的开始节点冲突
    clash = ai_flowchart.sanitize_ai_flowchart({
        "nodes": [{"id": "_ai_start", "shape": "process", "label": "步骤"}, {"label": "结束"}],
    })
    assert clash["ok"] and len({n["id"] for n in clash["nodes"]}) == len(clash["nodes"])
    for n in doc["nodes"]:
        for k in ("shape", "label", "lines", "x", "y", "w", "h"):
            assert k in n
        assert n["shape"] in ai_flowchart.VALID_SHAPES
        assert n["label"] and n["w"] > 0 and n["h"] > 0
    assert all(e["from"] in ids and e["to"] in ids for e in doc["edges"])
    assert any(e.get("kind") == "back" for e in doc["edges"]), "回边应被标记为 back"


def test_sanitize_ai_flowchart_auto_start_end_and_chain():
    doc = ai_flowchart.sanitize_ai_flowchart({"nodes": [{"label": "x = 1"}, {"label": "print(x)"}]})
    assert doc["ok"]
    shapes = [n["shape"] for n in doc["nodes"]]
    assert shapes[0] == "startend" and shapes[-1] == "startend"
    assert len(doc["nodes"]) == 4 and len(doc["edges"]) == 3
    bad = ai_flowchart.sanitize_ai_flowchart({"nodes": []})
    assert bad["ok"] is False
    bad2 = ai_flowchart.sanitize_ai_flowchart("not json")
    assert bad2["ok"] is False


def test_generate_ai_flowchart_with_mock_upstream(monkeypatch):
    cfg = {
        "model_id": "mock-chat", "model_type": "chat", "api_format": "openai",
        "api_url": "https://1.2.3.4/v1", "api_key": "k",
    }
    monkeypatch.setattr(ai_flowchart, "pick_model", lambda db: cfg)
    content = json.dumps({
        "nodes": [
            {"id": "n1", "shape": "startend", "label": "开始"},
            {"id": "n2", "shape": "io", "label": "输入 a"},
            {"id": "n3", "shape": "startend", "label": "结束"},
        ],
        "edges": [{"from": "n1", "to": "n2"}, {"from": "n2", "to": "n3"}],
    }, ensure_ascii=False)
    saved = {}

    class _Resp:
        status_code = 200
        headers = {}

        def iter_bytes(self):
            yield json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False).encode("utf-8")

        def close(self):
            pass

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def build_request(self, method, url, json=None, headers=None):
            saved["url"] = url
            saved["body"] = json
            return {"url": url}

        def send(self, req, stream=True):
            return _Resp()

    monkeypatch.setattr(ai_flowchart.httpx, "Client", _FakeClient)
    res = ai_flowchart.generate_ai_flowchart(None, "n = int(input())", error="语法错误",
                                             description="输入 n 后输出", question_title="测试题")
    assert res["ok"] is True
    assert res["flowchart"]["ai_generated"] is True
    assert res["flowchart"]["nodes"]
    assert saved["url"].endswith("/v1/chat/completions")
    assert "测试题" in saved["body"]["messages"][0]["content"]
    # 没有可用模型时给出友好错误
    monkeypatch.setattr(ai_flowchart, "pick_model", lambda db: None)
    res2 = ai_flowchart.generate_ai_flowchart(None, "x = 1")
    assert res2["ok"] is False and "没有可用" in res2["error"]


def test_v64_frontend_and_readme_wired():
    project = BACKEND.parent
    appjs = (project / "frontend/app.js").read_text(encoding="utf-8")
    modal_js = (project / "frontend/lib/flowchart-modal.js").read_text(encoding="utf-8")
    for name in ("renderPbDashboard", "renderPbGraphSvg", "checkPythonBankCode",
                 "aiAssistFlowchart", "tabPythonStats", "showPbStudentDetail",
                 "practice_qid", "/student/python-bank/ai-flowchart"):
        assert name in appjs, name
    assert "aiGenerated" in modal_js and "AI 根据代码与题意辅助绘制" in modal_js
    readme = (project / "README.md").read_text(encoding="utf-8")
    for kw in ("这个平台解决什么问题", "安装前准备", "安装平台", "第一次配置", "错题本", "知识点图谱", "AI 辅助绘制"):
        assert kw in readme, kw


def test_ai_flowchart_rejects_placeholder_or_incomplete_without_model_call(monkeypatch):
    called = []
    def fake_pick(db):
        called.append(1)
        return {"model_id": "x", "model_type": "chat", "api_format": "openai",
                "api_url": "https://1.2.3.4/v1", "api_key": "k"}
    monkeypatch.setattr(ai_flowchart, "pick_model", fake_pick)
    # 模板占位符（含 ①②③）→ 直接拒绝，不调用模型
    r = ai_flowchart.generate_ai_flowchart(None, "x = ①" + chr(10) + "print(x)", question_title="测试")
    assert r["ok"] is False and "占位符" in r["error"] and not called
    # 语法不完整（缺少缩进/括号等）→ 直接拒绝，不调用模型
    r2 = ai_flowchart.generate_ai_flowchart(None, "if True:" + chr(10) + "print(1)")
    assert r2["ok"] is False and "语法错误" in r2["error"] and not called
    r3 = ai_flowchart.generate_ai_flowchart(None, "   ")
    assert r3["ok"] is False and not called
    # 下划线占位符 / 只有注释 / 合法代码内双下划线均正确判定
    r4 = ai_flowchart.generate_ai_flowchart(None, "x = ____" + chr(10) + "print(x)")
    assert r4["ok"] is False and "占位符" in r4["error"] and not called
    r5 = ai_flowchart.generate_ai_flowchart(None, "# 只有注释" + chr(10) + "  ")
    assert r5["ok"] is False and not called
    assert ai_flowchart.validate_ai_flowchart_code("class A:" + chr(10) + "    def __init__(self):" + chr(10) + "        self.__x__ = 1") is None
    # 合法完整代码才允许进入模型调用（pick_model 会被调用）
    assert ai_flowchart.validate_ai_flowchart_code("x = 1" + chr(10) + "print(x)") is None
    assert ai_flowchart.validate_ai_flowchart_code("x = ①") is not None
    front = (BACKEND.parent / "frontend/app.js").read_text(encoding="utf-8")
    assert "_aiFlowBlockReason" in front and "不会调用 AI 辅助绘制" in front


def test_practice_rate_limit_bucket():
    from fastapi import HTTPException
    from routers import student_python_bank as spb
    sid = f"rl-test-{time.time_ns()}"
    spb._sync_rate_limit(sid, "python_check", 2)
    spb._sync_rate_limit(sid, "python_check", 2)
    with pytest.raises(HTTPException) as ei:
        spb._sync_rate_limit(sid, "python_check", 2)
    assert ei.value.status_code == 429


def test_legacy_answer_route_records_view(monkeypatch):
    from routers import student_python_bank as spb
    called = []
    monkeypatch.setattr(spb.practice, "record_attempt",
                        lambda db, s, q, action, **kw: (called.append(action), {"status": "viewed"})[1])
    out = spb.get_python_answer("q98", s={"id": f"legacy-{time.time_ns()}"}, database=None)
    assert out["answer_code"] and out["progress"]["status"] == "viewed"
    assert called == ["view_answer"]


def test_ai_flow_endpoint_guard_and_quota_rollback(monkeypatch):
    from fastapi import HTTPException
    from routers import student_python_bank as spb
    import routers.proxy_common as pc
    events = []

    async def fake_minute(database, sid, max_rpm=None, kind="proxy"):
        events.append(("minute", kind))
        return "mk1"

    async def fake_hour(database, sid, kind="proxy"):
        events.append(("hour", kind))
        return "hk1"

    async def fake_rb(database, sid, minute_key, kind="proxy"):
        events.append(("rb_min", minute_key))

    async def fake_rbh(database, sid, hour_key, kind="proxy"):
        events.append(("rb_hour", hour_key))

    monkeypatch.setattr(pc, "_check_rate_limit", fake_minute)
    monkeypatch.setattr(pc, "_check_hourly_limit", fake_hour)
    monkeypatch.setattr(pc, "_rollback_rate_limit", fake_rb)
    monkeypatch.setattr(pc, "_rollback_hourly_limit", fake_rbh)
    s = {"id": f"ai-ep-{time.time_ns()}", "_id": "x"}
    db = {}
    # 占位符在限流/调用模型前直接拒绝
    with pytest.raises(HTTPException) as ei:
        asyncio.run(spb.ai_assisted_flowchart({"code": "x = ①"}, s=s, database=db))
    assert ei.value.status_code == 400 and not events
    # 静态可绘制的合法代码（无客户端 error）不得调用 AI
    with pytest.raises(HTTPException) as ei2:
        asyncio.run(spb.ai_assisted_flowchart({"code": "x = 1" + chr(10) + "print(x)"}, s=s, database=db))
    assert ei2.value.status_code == 400 and not events
    # 上游失败：已消耗配额，不回滚
    monkeypatch.setattr(ai_flowchart, "generate_ai_flowchart",
                        lambda *a, **k: {"ok": False, "error": "AI 服务暂时不可用，请稍后重试"})
    with pytest.raises(HTTPException) as ei3:
        asyncio.run(spb.ai_assisted_flowchart(
            {"code": "x = 1" + chr(10) + "print(x)", "error": "静态分析失败"}, s=s, database=db))
    assert ei3.value.status_code == 503
    assert ("minute", "ai_flow") in events and ("hour", "ai_flow") in events
    assert not any(e[0].startswith("rb_") for e in events)
    # 没有可用模型：属于未发生模型调用，归还配额
    events.clear()
    monkeypatch.setattr(ai_flowchart, "generate_ai_flowchart",
                        lambda *a, **k: {"ok": False, "error": "后台没有可用的对话/编程模型，请老师先配置"})
    with pytest.raises(HTTPException) as ei4:
        asyncio.run(spb.ai_assisted_flowchart(
            {"code": "x = 1" + chr(10) + "print(x)", "error": "静态分析失败"}, s=s, database=db))
    assert ei4.value.status_code == 503
    assert ("rb_min", "mk1") in events and ("rb_hour", "hk1") in events
