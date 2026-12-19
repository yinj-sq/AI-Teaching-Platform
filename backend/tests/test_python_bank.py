"""Python 练习题库数据与接口自检（V6.1）。"""
import json
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from routers.student_python_bank import (  # noqa: E402
    get_python_answer, get_python_question, list_python_bank,
)

MARKERS = "①②③④⑤⑥⑦⑧⑨⑩"


def _bank():
    return json.loads((BACKEND / "assets" / "python_bank" / "questions.json").read_text(encoding="utf-8"))


def test_bank_has_questions_and_files():
    data = _bank()
    questions = data.get("questions") or []
    assert len(questions) >= 100
    for q in questions:
        assert q.get("id") and q.get("folder") and q.get("template")
        assert q.get("blanks"), q.get("id")


def test_bank_answer_code_compiles():
    for q in _bank()["questions"]:
        code = q["template"]
        for i, b in enumerate(q.get("blanks") or []):
            if i >= len(MARKERS):
                break
            variants = b.get("answers") or []
            code = code.replace(MARKERS[i], str(variants[0]) if variants else "____")
        compile(code, q["id"], "exec")


def test_bank_marker_count_matches_answer_count():
    for q in _bank()["questions"]:
        distinct = len(set(re.findall(r"[①②③④⑤⑥⑦⑧⑨⑩]", q["template"])))
        assert distinct == len(q.get("blanks") or []), q["id"]


def test_bank_api_shape_and_images():
    listing = list_python_bank(_=None)
    assert listing["count"] == len(listing["items"])
    detail = get_python_question("q98", _=None)
    assert detail["images"] and detail["images"][0].startswith("data:image/png;base64,")
    assert "answer_code" not in detail
    answer = get_python_answer("q98", s={"id": "test-sid", "_id": "test-sid"}, database=None)
    assert answer["answer_code"] and "answer_code" in answer


def test_bank_formula_images_and_tables():
    """V6.1.1：Word 公式编辑器/表格不能丢——9 个内嵌公式、5 个表格。"""
    questions = {q["folder"]: q for q in _bank()["questions"]}
    for folder in ("103", "105", "106", "114", "128", "151", "210", "367", "369"):
        assert questions[folder]["images"], f"q{folder} 缺少公式图片"
    for folder in ("100", "102", "204", "227", "381"):
        assert "| --- |" in questions[folder]["description"], f"q{folder} 缺少 Markdown 表格"
    for q in questions.values():
        assert "\x01" not in q["description"], q["id"]
        assert "\x07" not in q["description"], q["id"]


def test_default_score_scheme():
    """V6.2.1：从题库布置作业的默认分值方案。"""
    from routers.admin_python_bank import default_scores
    assert default_scores(2) == [5.0, 5.0]
    assert default_scores(3) == [3.0, 3.0, 4.0]
    assert default_scores(4) == [2.5, 2.5, 2.5, 2.5]
    for n in (1, 5, 6, 7):
        assert round(sum(default_scores(n)), 2) == 10.0

