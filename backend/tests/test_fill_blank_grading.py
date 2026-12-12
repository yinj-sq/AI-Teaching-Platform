"""作业填空题规则化自动批改测试（纯函数 + 接口回归）。

参照 test_admin_collab.py 的 FakeDb/FakeCollection 模式，不依赖真实 MongoDB。
"""
import sys
from pathlib import Path

import pytest
from bson import ObjectId
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from services import fill_blank_grading as fbg
from routers.admin_assignments_grading import _ai_do_grade, ai_grade_submission
from routers.admin_assignments_export import export_excellent, export_gradings
from routers.admin_assignments_common import _calc_excellent_threshold


# ── 答案编码解析 ─────────────────────────────────────────────────────────

def test_parse_pipe_variants():
    assert fbg._parse_acceptable_answers("True|False") == ["True", "False"]


def test_parse_equiv_answers():
    assert fbg._parse_acceptable_answers("s+=1//s=s+1") == ["s+=1", "s=s+1"]


def test_parse_integer_division_not_split():
    # `a//b` 是整数除法，不得拆分为等价答案
    assert fbg._parse_acceptable_answers("a//b") == ["a//b"]


def test_parse_spaced_division_is_integer_division():
    # 带空格的 `a // b` 是整数除法（文档 §11 回归表：照写得分），不拆分为分隔符
    assert fbg._parse_acceptable_answers("a // b") == ["a // b"]


def test_parse_division_in_assignment_is_separator():
    # 赋值等价模式（// 之后含 =）仍按分隔拆分（文档 §3.2 等价形式优先）
    assert fbg._parse_acceptable_answers("s += 1 // s = s + 1") == ["s += 1", "s = s + 1"]


def test_parse_combined_precedence():
    # `|` 优先于 `//`：先按 | 分组，组内按 // 拆
    assert fbg._parse_acceptable_answers("s+=1//s=s+1|sum+=1") == ["s+=1", "s=s+1", "sum+=1"]


def test_parse_empty_answer_returns_empty():
    assert fbg._parse_acceptable_answers("") == []
    assert fbg._parse_acceptable_answers(None) == []
    assert fbg._parse_acceptable_answers("   ") == []


# ── 模板标记扫描 ─────────────────────────────────────────────────────────

def test_scan_markers_unicode():
    lines = ["x = ①", "print(x)", "y = ②"]
    assert fbg._scan_markers(lines) == {1: 0, 2: 2}


def test_scan_markers_ascii():
    lines = ["x = [1]", "y = [2]"]
    assert fbg._scan_markers(lines) == {1: 0, 2: 1}


def test_scan_markers_first_occurrence_wins():
    lines = ["a = ①", "b = ①"]
    assert fbg._scan_markers(lines) == {1: 0}


def test_scan_markers_none():
    assert fbg._scan_markers(["x = 1", "y = 2"]) == {}


# ── 答案提取 ─────────────────────────────────────────────────────────────

def test_extract_unchanged_line_is_none():
    line = "s = 0"
    assert fbg._extract_answer_from_line(line, line, 1) is None


def test_extract_replaced_marker():
    template = "x = ①"
    student = "x = 6"
    assert fbg._extract_answer_from_line(student, template, 1) == "6"


def test_extract_unreplaced_marker_is_none():
    template = "x = ①"
    student = "x = ①"
    assert fbg._extract_answer_from_line(student, template, 1) is None


def test_extract_marker_with_surrounding_code():
    template = "for i in range(①):"
    student = "for i in range(10):"
    assert fbg._extract_answer_from_line(student, template, 1) == "10"


def test_extract_returns_none_when_block_keeps_marker():
    template = "x = ① + ②"
    student = "x = ① + ②"  # 两个标记都未替换
    assert fbg._extract_answer_from_line(student, template, 1) is None


def test_scan_markers_supports_multiple_blanks_on_one_line():
    """V6.1：同一行多个空（print(②, ③)）此前只认第一个，第二个空永远判未作答。"""
    lines = ['print("大数是",②,"小数是",③)']
    assert fbg._scan_markers(lines) == {2: 0, 3: 0}
    template = lines[0]
    student = 'print("大数是",b,"小数是",a)'
    assert fbg._extract_answer_from_line(student, template, 2) == "b"
    assert fbg._extract_answer_from_line(student, template, 3) == "a"


def test_extract_keeps_closing_paren_after_marker():
    """V6.1：标记后紧跟的 ) 不应被 difflib 吃掉（f(a,b) 曾被截成 f(a,b）。"""
    template = "print(③)"
    student = "print(f(a,b))"
    assert fbg._extract_answer_from_line(student, template, 3) == "f(a,b)"


def test_extract_allows_marker_in_trailing_comment():
    """V6.1：行尾注释里重复出现的 ② 不应影响代码区空位的提取。"""
    template = "for i  ①  range( ② ):    # ②处只需填一个数"
    student = "for i  in  range( 5 ):    # ②处只需填一个数"
    assert fbg._extract_answer_from_line(student, template, 1) == "in"
    assert fbg._extract_answer_from_line(student, template, 2) == "5"


# ── 顶层评分入口 ─────────────────────────────────────────────────────────

def _mk_assignment(fb_items, template_content="x = ①\ny = ②\nz = ③\n", template_name="answer.py"):
    return {
        "_id": ObjectId(),
        "assignment_type": "fill_blank",
        "title": "测试填空",
        "fill_blank_items": fb_items,
        "template_files": [{"name": template_name, "content": template_content}],
        "excellent_threshold": 80,
    }


def _mk_submission(student_content, files=None, template_name="answer.py"):
    sub_files = [{"name": template_name, "content": student_content}]
    if files:
        sub_files = files
    return {
        "_id": ObjectId(),
        "assignment_id": str(ObjectId()),
        "student_id": "stu-1",
        "files": sub_files,
        "submit_count": 1,
        "status": "submitted",
    }


FB_3 = [
    {"key": "blank_1", "answer": "6", "score": 3, "alt_answers": []},
    {"key": "blank_2", "answer": "money", "score": 3, "alt_answers": []},
    {"key": "blank_3", "answer": "money", "score": 4, "alt_answers": []},
]


def test_grade_all_correct():
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3),
        _mk_submission("x = 6\ny = money\nz = money\n"),
    )
    assert r["ok"] is True
    assert r["score"] == 10
    assert r["ai_rubric"]["blank_1"]["is_correct"] is True
    assert r["ai_rubric"]["blank_2"]["is_correct"] is True
    assert r["ai_rubric"]["blank_3"]["is_correct"] is True


def test_grade_two_of_three():
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3),
        _mk_submission("x = 6\ny = money\nz = ①\n"),  # 空③未替换
    )
    assert r["ok"] is True
    assert r["score"] == 6


def test_grade_only_third_blank():
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3),
        _mk_submission("x = 9\ny = 2\nz = money\n"),
    )
    assert r["ok"] is True
    assert r["score"] == 4


def test_blank_no_score_when_no_score_configured():
    fb = [{"key": "blank_1", "answer": "6", "score": 0, "alt_answers": []}]
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\n"),
        _mk_submission("x = 6\n"),
    )
    assert r["score"] == 0


def test_empty_standard_answer_never_scores():
    """文档 §6 空答案防护：标准答案为空 → 该空不计分，白卷不得满分。"""
    fb = [{"key": "blank_1", "answer": "", "score": 10, "alt_answers": []}]
    # 学生留空（原样模板）→ 0 分
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\n"),
        _mk_submission("x = ①\n"),
    )
    assert r["ok"] is True
    assert r["score"] == 0
    # 学生写空字符串（difflib 差异为空）也不得命中
    r2 = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\n"),
        _mk_submission("x = \n"),
    )
    assert r2["score"] == 0


def test_unchanged_template_scores_zero():
    """未修改模板原样上传 → 全 0 分（无满分漏洞）。"""
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3),
        _mk_submission("x = ①\ny = ②\nz = ③\n"),
    )
    assert r["ok"] is True
    assert r["score"] == 0
    assert r["ai_rubric"]["blank_1"]["comment"] == "未作答"


def test_multi_answer_any_match():
    fb = [{"key": "blank_1", "answer": "6|7", "score": 10, "alt_answers": []}]
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\n"),
        _mk_submission("x = 7\n"),
    )
    assert r["score"] == 10


def test_space_normalization_match():
    """内部空格归一化：`s = s + 1` 命中标准答案 `s+=1//s=s+1`。"""
    fb = [{"key": "blank_1", "answer": "s+=1//s=s+1", "score": 10, "alt_answers": []}]
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\n"),
        _mk_submission("x = s = s + 1\n"),
    )
    assert r["ok"] is True
    assert r["score"] == 10


def test_trim_whitespace_match():
    fb = [{"key": "blank_1", "answer": "money", "score": 10, "alt_answers": []}]
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="y = ①\n"),
        _mk_submission("y =   money   \n"),
    )
    assert r["score"] == 10


def test_integer_division_answer_as_written():
    fb = [{"key": "blank_1", "answer": "a//b", "score": 10, "alt_answers": []}]
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\n"),
        _mk_submission("x = a//b\n"),
    )
    assert r["ok"] is True
    assert r["score"] == 10


def test_pick_student_file_by_name():
    files = [
        {"name": "other.py", "content": "x = 1"},
        {"name": "answer.py", "content": "x = 6\n"},
    ]
    assert fbg._pick_student_file(files, "answer.py")["content"] == "x = 6\n"
    # 忽略大小写
    assert fbg._pick_student_file(files, "Answer.PY")["content"] == "x = 6\n"
    assert fbg._pick_student_file(files, "missing.py") is None


def test_student_lines_shorter_than_template():
    """学生行数少于模板行 → 越界空 0 分，不崩溃。"""
    template = "x = ①\ny = ②\nz = ③\n"
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3, template_content=template),
        _mk_submission("x = 6\n"),  # 只有 1 行
    )
    assert r["ok"] is True
    assert r["score"] == 3  # 空① 答对，空②③ 行越界 0 分


def test_non_string_content_defensive():
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3),
        _mk_submission("", files=[{"name": "answer.py", "content": 12345}]),
    )
    assert r["ok"] is True
    assert r["score"] == 0


def test_no_template_error():
    assignment = _mk_assignment(FB_3)
    assignment["template_files"] = []
    r = fbg.grade_fill_blank_assignment(assignment, _mk_submission("x = 6\n"))
    assert r["ok"] is False
    assert "模板" in r["error"]


def test_template_without_markers_error():
    assignment = _mk_assignment(FB_3, template_content="x = 1\ny = 2\nz = 3\n")
    r = fbg.grade_fill_blank_assignment(assignment, _mk_submission("x = 6\n"))
    assert r["ok"] is False
    assert "标记" in r["error"]


def test_no_fill_items_error():
    r = fbg.grade_fill_blank_assignment(_mk_assignment([]), _mk_submission("x = 6\n"))
    assert r["ok"] is False
    assert "填空答案" in r["error"]


def test_no_matching_student_file_error():
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(FB_3),
        _mk_submission("x = 6\n", files=[{"name": "other.py", "content": "x = 6\n"}]),
    )
    assert r["ok"] is False
    assert "未找到与模板同名" in r["error"]


def test_score_rounding():
    fb = [
        {"key": "blank_1", "answer": "a", "score": 3.33, "alt_answers": []},
        {"key": "blank_2", "answer": "b", "score": 3.33, "alt_answers": []},
        {"key": "blank_3", "answer": "c", "score": 3.34, "alt_answers": []},
    ]
    r = fbg.grade_fill_blank_assignment(
        _mk_assignment(fb, template_content="x = ①\ny = ②\nz = ③\n"),
        _mk_submission("x = a\ny = b\nz = c\n"),
    )
    assert r["score"] == 10.0


# ── 接口层回归（FakeDb + _ai_do_grade / ai_grade_submission）────────────

class _Cursor(list):
    """简易游标：支持 .sort()/.limit() 链式调用（export_gradings 使用）。
    注：终审 P2-4 修复后 export_gradings 带 10000 行上限（.limit + count_documents），
    游标与集合模拟同步补齐这两个接口。"""

    def sort(self, key_or_list, direction=None):
        return self

    def limit(self, n):
        return _Cursor(self[:n])


def _match_doc(d: dict, query: dict) -> bool:
    """简易查询匹配：支持等值比较与 $in。"""
    for k, v in query.items():
        if isinstance(v, dict) and "$in" in v:
            if not any(d.get(k) == x or str(d.get(k)) == str(x) for x in v["$in"]):
                return False
        elif isinstance(v, dict) and "$ne" in v:
            if d.get(k) == v["$ne"] or str(d.get(k)) == str(v["$ne"]):
                return False
        elif d.get(k) != v and str(d.get(k)) != str(v):
            return False
    return True


class FakeCollection:
    def __init__(self):
        self.docs = []
        self.queries = []

    def find_one(self, query, projection=None):
        self.queries.append(query)
        for d in self.docs:
            if _match_doc(d, query):
                if projection is not None:
                    # 简易 projection 模拟：仅返回请求的字段
                    return {k: d[k] for k in projection if k in d}
                return dict(d)
        return None

    def find(self, query, projection=None):
        out = _Cursor()
        for d in self.docs:
            if _match_doc(d, query):
                out.append(dict(d))
        return out

    def insert_one(self, doc):
        self.docs.append(doc)
        return type("R", (), {"inserted_id": doc.get("_id")})()

    def count_documents(self, query):
        """简易计数（终审 P2-4：export_gradings 行数上限判定使用）。"""
        return sum(1 for d in self.docs if _match_doc(d, query))

    def update_one(self, query, update, upsert=False):
        if "$set" in update and "$setOnInsert" in update:
            conflicts = set(update["$set"]) & set(update["$setOnInsert"])
            assert not conflicts, f"conflicting update paths: {sorted(conflicts)}"
        target = self.find_one(query)
        if target is None and upsert:
            doc = {k: v for k, v in query.items()}
            doc.update(update.get("$setOnInsert", {}))
            doc.update(update.get("$set", {}))
            self.docs.append(doc)
        elif target is not None:
            for i, d in enumerate(self.docs):
                if all(d.get(k) == v or str(d.get(k)) == str(v) for k, v in query.items()):
                    d.update(update.get("$set", {}))
                    for k in update.get("$unset", {}):
                        d.pop(k, None)
                    break
        return type("R", (), {"modified_count": 1})()


class FakeDb:
    def __init__(self):
        self.collections = {
            "submissions": FakeCollection(),
            "gradings": FakeCollection(),
            "assignments": FakeCollection(),
            "students": FakeCollection(),
            "model_configs": FakeCollection(),
            "classes": FakeCollection(),
        }

    def __getitem__(self, name):
        if name not in self.collections:
            raise KeyError(name)
        return self.collections[name]


def _seed(db, sub, assignment, grading=None):
    sub["assignment_id"] = str(assignment["_id"])  # 提交关联到该作业
    db["submissions"].docs.append(sub)
    db["assignments"].docs.append(assignment)
    if grading:
        db["gradings"].docs.append(grading)
    return sub, assignment


def _fill_submission(content="x = 6\ny = money\nz = money\n"):
    return {
        "_id": ObjectId(),
        "assignment_id": str(ObjectId()),
        "student_id": str(ObjectId()),
        "files": [{"name": "answer.py", "content": content}],
        "submit_count": 1,
        "status": "submitted",
    }


def test_ai_do_grade_fill_blank_writes_auto_grading():
    db = FakeDb()
    sub = _fill_submission()
    assignment = _mk_assignment(FB_3)
    _seed(db, sub, assignment)

    r = _ai_do_grade(sub, assignment, db)

    assert r["ok"] is True
    assert r["score"] == 10
    g = db["gradings"].find_one({"submission_id": str(sub["_id"])})
    assert g["graded_by"] == "auto"
    assert g["is_ai_assisted"] is True
    assert g["ai_score"] == 10
    assert "blank_1" in g["ai_rubric"]
    assert g["ai_suggestions"]
    # 修复回归：新批改必须带 assignment_id / student_id（打包优秀作业按 assignment_id 查询）
    assert g["assignment_id"] == str(assignment["_id"])
    assert g["student_id"] == sub["student_id"]
    assert db["submissions"].find_one({"_id": sub["_id"]})["status"] == "graded"


def test_ai_do_grade_is_excellent_threshold_scaling():
    db = FakeDb()
    sub = _fill_submission(content="x = 6\ny = money\nz = ①\n")  # 6 分
    assignment = _mk_assignment(FB_3)  # 满分 10，threshold 80 → 8 分才优秀
    _seed(db, sub, assignment)

    r = _ai_do_grade(sub, assignment, db)
    g = db["gradings"].find_one({"submission_id": str(sub["_id"])})
    assert r["score"] == 6
    assert g["is_excellent"] is False

    sub2 = _fill_submission()  # 满分
    assignment2 = _mk_assignment(FB_3)
    _seed(db, sub2, assignment2)
    _ai_do_grade(sub2, assignment2, db)
    g2 = db["gradings"].find_one({"submission_id": str(sub2["_id"])})
    assert g2["is_excellent"] is True


def test_ai_do_grade_resubmit_race_skips_write():
    db = FakeDb()
    sub = _fill_submission()
    assignment = _mk_assignment(FB_3)
    _seed(db, sub, assignment)

    r = _ai_do_grade(sub, assignment, db, expected_submit_count=999)  # 与快照不一致

    assert r["ok"] is False
    assert db["gradings"].docs == []  # 未写库
    assert db["submissions"].find_one({"_id": sub["_id"]})["status"] == "submitted"


def test_ai_do_grade_clears_superseded():
    db = FakeDb()
    sub = _fill_submission()
    assignment = _mk_assignment(FB_3)
    grading = {
        "submission_id": str(sub["_id"]),
        "score": 3,
        "graded_by": "ai",
        "superseded": True,
        "superseded_at": "old",
    }
    _seed(db, sub, assignment, grading=grading)

    _ai_do_grade(sub, assignment, db)
    g = db["gradings"].find_one({"submission_id": str(sub["_id"])})
    assert g.get("superseded", False) is False  # $unset 已清除
    assert "superseded_at" not in g


def test_ai_do_grade_no_template_returns_error_no_write():
    db = FakeDb()
    sub = _fill_submission()
    assignment = _mk_assignment(FB_3)
    assignment["template_files"] = []
    _seed(db, sub, assignment)

    r = _ai_do_grade(sub, assignment, db)

    assert r["ok"] is False
    assert "模板" in r["error"]
    assert db["gradings"].docs == []


def test_ai_grade_submission_fill_blank_success():
    db = FakeDb()
    sub = _fill_submission()
    assignment = _mk_assignment(FB_3)
    _seed(db, sub, assignment)

    resp = ai_grade_submission(str(assignment["_id"]), str(sub["_id"]), body={}, database=db, _={})

    assert "blank_1" in resp["ai_grade"]
    assert resp["ai_grade"]["score"] == 10


def test_ai_grade_submission_fill_blank_error_is_400():
    db = FakeDb()
    sub = _fill_submission()
    assignment = _mk_assignment(FB_3)
    assignment["template_files"] = []
    _seed(db, sub, assignment)

    with pytest.raises(HTTPException) as exc:
        ai_grade_submission(str(assignment["_id"]), str(sub["_id"]), body={}, database=db, _={})

    assert exc.value.status_code == 400
    assert "模板" in exc.value.detail


def test_ai_do_grade_programming_still_uses_ai(monkeypatch):
    """主观题回归：分流不得误伤——仍走 AI 路径，graded_by='ai'。"""
    db = FakeDb()
    sub = {
        "_id": ObjectId(),
        "assignment_id": str(ObjectId()),
        "student_id": "stu-1",
        "files": [{"name": "main.py", "content": "print('hello')\n"}],
        "submit_count": 1,
        "status": "submitted",
    }
    assignment = {
        "_id": ObjectId(),
        "assignment_type": "programming",
        "title": "主观题",
        "description": "写一个程序",
        "reference_solution": "",
        "excellent_threshold": 80,
        "max_score": 100,
    }
    _seed(db, sub, assignment)
    db["model_configs"].docs.append({
        "model_id": "m1", "model_type": "chat", "is_active": True,
        "api_format": "openai",
    })

    import httpx

    class FakeResp:
        # V4.4.7：AI 批改改走 _post_ai_limited（Client.send + stream 流式读取，
        # 4MB 上限）——mock 须提供 headers/iter_bytes/close 契约
        status_code = 200
        headers = {"content-length": "128"}

        def json(self):
            return {
                "choices": [{"message": {"content": (
                    '{"score": 80, "correctness": {"score": 32, "comment": "ok"},'
                    '"suggestions": ["建议"], "comment": "总体"}'
                )}}]
            }

        def iter_bytes(self):
            return iter([b"{}"])

        def close(self):
            pass

        @property
        def content(self):
            return b"{}"

    calls = []

    def fake_send(self, req, *a, **k):
        calls.append(str(req.url))
        return FakeResp()

    monkeypatch.setattr(httpx.Client, "send", fake_send)

    r = _ai_do_grade(sub, assignment, db)

    assert len(calls) == 1  # 确实走了上游 AI 调用
    assert r["ok"] is True
    assert r["score"] == 80
    g = db["gradings"].find_one({"submission_id": str(sub["_id"])})
    assert g["graded_by"] == "ai"
    assert g["is_ai_assisted"] is True


# ── 导出功能（优秀作业打包 / 评分结果 Excel）适配填空题 ──────────────────

def _mk_export_data(db, score=10, graded_by="auto", threshold=80):
    """构造一份完整数据：作业（满分10，3/3/4）+ 提交 + 批改 + 学生 + 班级。"""
    import datetime as _dt
    assignment = _mk_assignment(FB_3)
    assignment["_id"] = ObjectId()
    assignment["excellent_threshold"] = threshold
    sub = {
        "_id": ObjectId(),
        "assignment_id": str(assignment["_id"]),
        "student_id": str(ObjectId()),
        "class_id": str(ObjectId()),
        "files": [{"name": "answer.py", "content": "x = 6\ny = money\nz = money\n"}],
        "submit_count": 1,
        "status": "graded",
    }
    student = {"_id": ObjectId(sub["student_id"]), "name": "张三",
               "student_id": "2023001", "class_id": sub["class_id"]}
    class_obj = {"_id": ObjectId(sub["class_id"]), "class_name": "计算机2301"}
    is_auto = graded_by == "auto"
    has_ai = graded_by in ("ai", "auto")
    grading = {
        "submission_id": str(sub["_id"]),
        "assignment_id": str(assignment["_id"]),
        "student_id": sub["student_id"],
        "score": score,
        "ai_score": score if has_ai else None,
        "graded_by": graded_by,
        "is_ai_assisted": has_ai,
        "comment": "评语",
        "ai_comment": "自动批改评语",
        "graded_at": _dt.datetime(2026, 8, 15, 10, 0),
        "is_excellent": False,
    }
    if is_auto:
        grading["ai_rubric"] = {
            "blank_1": {"label": "空①", "student_answer": "6", "is_correct": score >= 3,
                        "score": 3 if score >= 3 else 0, "max_score": 3},
            "blank_2": {"label": "空②", "student_answer": "money", "is_correct": score >= 6,
                        "score": 3 if score >= 6 else 0, "max_score": 3},
            "blank_3": {"label": "空③", "student_answer": "money", "is_correct": score >= 10,
                        "score": 4 if score >= 10 else 0, "max_score": 4},
        }
    db["submissions"].docs.append(sub)
    db["assignments"].docs.append(assignment)
    db["gradings"].docs.append(grading)
    db["students"].docs.append(student)
    db["classes"].docs.append(class_obj)
    return sub, assignment


def test_export_excellent_threshold_scaled_for_fill_blank():
    """满分 10 的填空题：人工批改 8 分（≥10×80%）未勾选优秀也应入选优秀打包。"""
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=8, graded_by="admin")

    resp = export_excellent(str(assignment["_id"]), database=db, _={})

    assert resp.status_code == 200
    import io as _io
    import zipfile as _zf
    # 适配：导出已改为磁盘临时文件 + FileResponse（P2 内存优化）
    _body = resp.body if hasattr(resp, "body") else open(resp.path, "rb").read()
    with _zf.ZipFile(_io.BytesIO(_body)) as zf:
        names = zf.namelist()
    assert any("answer.py" in n for n in names)
    assert any("张三" in n for n in names)


def test_export_excellent_low_score_excluded():
    """6 分 < 阈值 8 → 不入选，返回 404。"""
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=6, graded_by="admin")

    with pytest.raises(HTTPException) as exc:
        export_excellent(str(assignment["_id"]), database=db, _={})
    assert exc.value.status_code == 404


def test_export_excellent_after_ai_do_grade():
    """真实链路：自动批改写库后，打包优秀作业能按 assignment_id 查到该批改。"""
    import io as _io
    import zipfile as _zf
    db = FakeDb()
    sub = _fill_submission()  # 全对 10 分 → 优秀
    assignment = _mk_assignment(FB_3)  # 满分 10，threshold 80% → ≥8 优秀
    _seed(db, sub, assignment)
    # 补学生/班级数据（export_excellent 打包文件前缀需要）
    db["students"].docs.append({"_id": ObjectId(sub["student_id"]), "name": "张三",
                                "student_id": "2023001", "class_id": str(ObjectId())})

    r = _ai_do_grade(sub, assignment, db)
    assert r["ok"] is True and r["score"] == 10

    resp = export_excellent(str(assignment["_id"]), database=db, _={})
    assert resp.status_code == 200
    # 适配：导出已改为磁盘临时文件 + FileResponse（P2 内存优化）
    _body = resp.body if hasattr(resp, "body") else open(resp.path, "rb").read()
    with _zf.ZipFile(_io.BytesIO(_body)) as zf:
        assert any("answer.py" in n for n in zf.namelist())


def test_export_excellent_custom_threshold():
    """人工指定优秀分数线：100% → 8 分不入选（404）；50% → 8 分入选。"""
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=8, graded_by="admin")

    # 100%：满分 10 → 阈值 10，8 分不达标
    with pytest.raises(HTTPException) as exc:
        export_excellent(str(assignment["_id"]), threshold=100, database=db, _={})
    assert exc.value.status_code == 404

    # 50%：满分 10 → 阈值 5，8 分达标
    resp = export_excellent(str(assignment["_id"]), threshold=50, database=db, _={})
    assert resp.status_code == 200


def test_export_excellent_invalid_threshold():
    """阈值越界 → 400。"""
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=8, graded_by="admin")

    with pytest.raises(HTTPException) as exc:
        export_excellent(str(assignment["_id"]), threshold=150, database=db, _={})
    assert exc.value.status_code == 400


def test_export_gradings_fill_blank_auto():
    """填空题导出：批改类型显示"自动批改"，Excel 含逐空明细列（空①/空②/空③）。"""
    import io as _io
    from openpyxl import load_workbook
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=10, graded_by="auto")

    resp = export_gradings(str(assignment["_id"]), database=db, _={})

    assert resp.status_code == 200
    wb = load_workbook(_io.BytesIO(resp.body))
    ws = wb.active
    headers = [c.value for c in ws[1]]
    assert u"空①" in headers and u"空③" in headers
    row2 = {headers[i]: c.value for i, c in enumerate(ws[2])}
    assert row2[u"批改类型"] == u"自动批改"
    assert row2[u"评分"] == 10
    assert u"✓" in row2[u"空①"] and u"3/3" in row2[u"空①"]
    assert u"未作答" not in row2[u"空③"]


def test_export_gradings_fill_blank_filter_auto():
    """按批改类型 auto 过滤能筛出自动批改的提交。"""
    import io as _io
    from openpyxl import load_workbook
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=6, graded_by="auto")

    resp = export_gradings(str(assignment["_id"]), grading_type="auto", database=db, _={})
    wb = load_workbook(_io.BytesIO(resp.body))
    ws = wb.active
    assert ws.max_row == 2  # 仅表头 + 1 行数据

    resp2 = export_gradings(str(assignment["_id"]), grading_type="manual", database=db, _={})
    wb2 = load_workbook(_io.BytesIO(resp2.body))
    assert wb2.active.max_row == 1  # 人工批改筛选不到 auto 批改


def test_export_gradings_custom_threshold():
    """人工指定优秀分数线影响「是否优秀」列：100% → 空；50% → 是。"""
    import io as _io
    from openpyxl import load_workbook
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=6, graded_by="auto")

    resp = export_gradings(str(assignment["_id"]), threshold=100, database=db, _={})
    wb = load_workbook(_io.BytesIO(resp.body))
    headers = [c.value for c in wb.active[1]]
    row2 = {headers[i]: c.value for i, c in enumerate(wb.active[2])}
    assert row2[u"是否优秀"] in (None, "")  # 6 分 < 10×100%

    resp2 = export_gradings(str(assignment["_id"]), threshold=50, database=db, _={})
    wb2 = load_workbook(_io.BytesIO(resp2.body))
    headers2 = [c.value for c in wb2.active[1]]
    row2_2 = {headers2[i]: c.value for i, c in enumerate(wb2.active[2])}
    assert row2_2[u"是否优秀"] == u"是"  # 6 分 ≥ 10×50%


def test_calc_excellent_threshold_modes():
    """优秀分数线两种模式：percent 按满分缩放，score 直接为指定分数（裁剪到满分内）。"""
    # percent（默认）：满分 10 × 80% = 8
    assert _calc_excellent_threshold({"excellent_threshold": 80}, 10) == 8.0
    # score：直接指定分数 6
    assert _calc_excellent_threshold({"excellent_threshold": 6, "excellent_threshold_mode": "score"}, 10) == 6.0
    # score 超过满分 → 裁剪到满分
    assert _calc_excellent_threshold({"excellent_threshold": 12, "excellent_threshold_mode": "score"}, 10) == 10.0
    # score 负数 → 裁剪到 0
    assert _calc_excellent_threshold({"excellent_threshold": -3, "excellent_threshold_mode": "score"}, 10) == 0.0
    # 存量数据无 mode 字段 → 默认 percent 行为不变
    assert _calc_excellent_threshold({"excellent_threshold": 60}, 10) == 6.0


def test_ai_do_grade_score_mode_excellent():
    """作业配置指定分数模式：满分 10、优秀线 6 分，得 7 分（空②✓空③✓）→ 优秀。"""
    db = FakeDb()
    sub = _fill_submission(content="x = 9\ny = money\nz = money\n")  # 空①✗ 空②✓ 空③✓ = 7 分
    assignment = _mk_assignment(FB_3)
    assignment["excellent_threshold"] = 6
    assignment["excellent_threshold_mode"] = "score"
    _seed(db, sub, assignment)

    _ai_do_grade(sub, assignment, db)
    g = db["gradings"].find_one({"submission_id": str(sub["_id"])})
    assert g["score"] == 7
    assert g["is_excellent"] is True  # 7 ≥ 6（指定分数模式，不再按 80% 缩放）

    # 同分在 percent 模式下（80% → 8 分阈值）不应判优秀
    sub2 = _fill_submission(content="x = 9\ny = money\nz = money\n")
    assignment2 = _mk_assignment(FB_3)
    assignment2["excellent_threshold"] = 80
    assignment2["excellent_threshold_mode"] = "percent"
    _seed(db, sub2, assignment2)
    _ai_do_grade(sub2, assignment2, db)
    g2 = db["gradings"].find_one({"submission_id": str(sub2["_id"])})
    assert g2["score"] == 7
    assert g2["is_excellent"] is False  # 7 < 8


def test_export_excellent_custom_threshold_score():
    """人工指定分数阈值：9 分 → 8 分不入选（404）；7 分 → 入选。"""
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=8, graded_by="admin")

    with pytest.raises(HTTPException) as exc:
        export_excellent(str(assignment["_id"]), threshold_score=9, database=db, _={})
    assert exc.value.status_code == 404

    resp = export_excellent(str(assignment["_id"]), threshold_score=7, database=db, _={})
    assert resp.status_code == 200


def test_export_excellent_invalid_threshold_score():
    """指定分数超过满分 → 400。"""
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=8, graded_by="admin")

    with pytest.raises(HTTPException) as exc:
        export_excellent(str(assignment["_id"]), threshold_score=99, database=db, _={})
    assert exc.value.status_code == 400


def test_export_gradings_threshold_score():
    """导出评分结果：指定分数阈值影响「是否优秀」列。"""
    import io as _io
    from openpyxl import load_workbook
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=6, graded_by="auto")

    resp = export_gradings(str(assignment["_id"]), threshold_score=7, database=db, _={})
    wb = load_workbook(_io.BytesIO(resp.body))
    headers = [c.value for c in wb.active[1]]
    row2 = {headers[i]: c.value for i, c in enumerate(wb.active[2])}
    assert row2[u"是否优秀"] in (None, "")  # 6 < 7

    resp2 = export_gradings(str(assignment["_id"]), threshold_score=6, database=db, _={})
    wb2 = load_workbook(_io.BytesIO(resp2.body))
    headers2 = [c.value for c in wb2.active[1]]
    row2_2 = {headers2[i]: c.value for i, c in enumerate(wb2.active[2])}
    assert row2_2[u"是否优秀"] == u"是"  # 6 ≥ 6


def test_export_gradings_programming_unchanged():
    """主观题导出：无逐空列，批改类型仍为"AI批改"。"""
    import io as _io
    from openpyxl import load_workbook
    db = FakeDb()
    sub, assignment = _mk_export_data(db, score=80, graded_by="ai")
    assignment["assignment_type"] = "programming"
    assignment["max_score"] = 100

    resp = export_gradings(str(assignment["_id"]), database=db, _={})

    wb = load_workbook(_io.BytesIO(resp.body))
    ws = wb.active
    headers = [c.value for c in ws[1]]
    assert u"空①" not in headers
    row2 = {headers[i]: c.value for i, c in enumerate(ws[2])}
    assert row2[u"批改类型"] == u"AI批改"
