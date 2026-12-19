# -*- coding: utf-8 -*-
"""V6.3 Python 题库运行流程图：AST 生成与沙箱真实轨迹回归测试。"""
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from services.python_flowchart import build_flowchart  # noqa: E402
from utils_sandbox import run_code_isolated  # noqa: E402

MARKERS = "①②③④⑤⑥⑦⑧⑨⑩"


def _answer_code(q):
    code = q["template"]
    for i, b in enumerate(q.get("blanks") or []):
        if i >= len(MARKERS):
            break
        variants = b.get("answers") or []
        code = code.replace(MARKERS[i], str(variants[0]) if variants else "____", 1)
    return code


def _bank():
    return json.loads(
        (BACKEND / "assets" / "python_bank" / "questions.json").read_text(encoding="utf-8")
    )["questions"]


def test_flowchart_generates_for_all_bank_questions():
    """题库 123 题参考答案都能生成结构完整的流程图。"""
    questions = _bank()
    assert len(questions) >= 100
    ok = 0
    for q in questions:
        doc = build_flowchart(_answer_code(q))
        assert doc.get("ok") is True, (q["id"], doc.get("error"))
        ok += 1
        ids = {n["id"] for n in doc["nodes"]}
        assert len(ids) == len(doc["nodes"])
        for n in doc["nodes"]:
            for key in ("id", "shape", "label", "lines", "line", "end_line", "x", "y", "w", "h"):
                assert key in n, (q["id"], key)
            assert n["shape"] in (
                "startend", "process", "decision", "io", "def", "jump", "note", "dot"
            )
        for e in doc["edges"]:
            assert e["from"] in ids and e["to"] in ids, (q["id"], e)
    assert ok == len(questions)


def test_flowchart_q3_c2_13_structure():
    """C2-13：列表 append/sort 等完整语法也由 AST 正常生成。"""
    q3 = next(q for q in _bank() if q["id"] == "q3")
    doc = build_flowchart(_answer_code(q3))
    assert doc["ok"] is True
    labels = " ".join(n["label"] for n in doc["nodes"])
    assert "score.append(a)" in labels
    assert "score.sort()" in labels
    assert "for i in range(n):" in labels
    assert "for j in range(1, n - 1):" in labels
    line_nodes = {n["line"]: n["shape"] for n in doc["nodes"] if n["line"]}
    assert line_nodes[4] == "decision"
    assert line_nodes[6] == "process"
    assert line_nodes[8] == "decision"


def test_flowchart_syntax_error_and_unfilled_template():
    bad = build_flowchart("if True\n    print(1)")
    assert bad["ok"] is False and bad.get("line") == 1
    q3 = next(q for q in _bank() if q["id"] == "q3")
    tpl = build_flowchart(q3["template"])
    assert tpl["ok"] is False and "语法错误" in tpl["error"]


def test_flowchart_function_def_has_body_nodes():
    src = "def add(a, b):\n    return a + b\nx = add(2, 3)\nprint(x)"
    doc = build_flowchart(src)
    assert doc["ok"] is True
    defs = [n for n in doc["nodes"] if n.get("kind") == "def"]
    assert len(defs) == 1 and defs[0]["func"] == "add"
    assert any(n.get("kind") == "return" and n["line"] == 2 for n in doc["nodes"])
    assert any(e["kind"] == "dashed" and e["from"] == defs[0]["id"] for e in doc["edges"])


def test_flowchart_truncates_huge_code():
    src = "\n".join(f"x{i} = {i}" for i in range(400))
    doc = build_flowchart(src)
    assert doc["ok"] is True
    assert len(doc["nodes"]) <= 130
    assert any(n["shape"] == "note" for n in doc["nodes"])


def test_sandbox_trace_records_lines_and_vars():
    code = "n = 3\ns = 0\nfor i in range(n):\n    s = s + i\nprint(s)"
    r = run_code_isolated(code, timeout=20, trace=True)
    assert r["returncode"] == 0
    assert r["stdout"].strip() == "3"
    trace = r["trace"]
    assert r["trace_truncated"] is False
    lines = [st["l"] for st in trace if st["e"] == "line"]
    assert lines[:5] == [1, 2, 3, 4, 3]
    assert any(st.get("v", {}).get("s") == "3" for st in trace if st["e"] == "line")


def test_sandbox_trace_function_calls():
    code = "def add(a, b):\n    return a + b\nx = add(2, 3)\nprint(x)"
    r = run_code_isolated(code, timeout=20, trace=True)
    assert r["stdout"].strip() == "5"
    calls = [st for st in r["trace"] if st["e"] == "call"]
    returns = [st for st in r["trace"] if st["e"] == "return"]
    assert calls and calls[0]["f"] == "add" and calls[0]["d"] == 1
    assert returns and returns[0]["f"] == "add"
    line_events = [st for st in r["trace"] if st["e"] == "line" and st["f"] == "add"]
    assert line_events and line_events[0]["v"] == {"a": "2", "b": "3"}


def test_sandbox_trace_is_truncated_for_long_loop():
    r = run_code_isolated(
        "for i in range(5000):\n    pass\nprint('done')", timeout=20, trace=True
    )
    assert r["stdout"].strip() == "done"
    assert r["trace_truncated"] is True
    assert len(r["trace"]) <= 800


def test_sandbox_without_trace_has_no_extra_fields():
    r = run_code_isolated("print(1 + 1)", timeout=20)
    assert r["stdout"].strip() == "2"
    assert "trace" not in r and "trace_truncated" not in r


def test_sandbox_trace_q3_multiline_stdin():
    q3 = next(q for q in _bank() if q["id"] == "q3")
    code = _answer_code(q3)
    doc = build_flowchart(code)
    r = run_code_isolated(code, stdin_text="3\n80\n90\n70\n", timeout=20, trace=True)
    assert r["returncode"] == 0
    assert "80.0" in r["stdout"]
    assert len(r["trace"]) >= 15 and r["trace_truncated"] is False
    # 所有轨迹行号都能映射到流程图节点（与前端 line_map 同规则）
    line_nodes = {}
    for n in doc["nodes"]:
        if n["shape"] == "dot" or not n["line"]:
            continue
        for line in range(n["line"], max(n["line"], n["end_line"]) + 1):
            line_nodes.setdefault(line, []).append(n)
    for st in r["trace"]:
        assert line_nodes.get(st["l"]), f"轨迹行号 {st['l']} 未映射到节点"


def test_flowchart_frontend_assets_wired():
    """前端题库运行按钮接入流程图弹窗组件（安装包自动打包静态资源）。"""
    project = BACKEND.parent
    html = (project / "frontend" / "index.html").read_text(encoding="utf-8")
    appjs = (project / "frontend" / "app.js").read_text(encoding="utf-8")
    modal_js = (project / "frontend" / "lib" / "flowchart-modal.js").read_text(encoding="utf-8")
    assert "/static/lib/flowchart-modal.js" in html
    assert "FlowchartModal.mount" in appjs and "openFlowchartModalData" in appjs
    assert "flowchart: true" in appjs
    assert "global.FlowchartModal" in modal_js
    assert "nodeForStep" in modal_js and "applyStep" in modal_js
    # 第三阶段：Notebook 代码块与教师批改面板接入
    assert "nb-flow-btn" in appjs and "withFlow" in appjs
    assert "grade-flow" in appjs and "runGradeCode" in appjs
    assert "openOverlay" in modal_js
    assert "fc-export" in modal_js and "toBlob" in modal_js
