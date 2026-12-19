"""Python 源码 → 流程图（AST 静态分析）。

学生题库/编程练习的「运行流程图」功能后端：
- 不执行代码、不使用 eval，仅用标准库 ast 做静态分析；
- 支持赋值、输入输出、if/elif/else、for/while、函数定义（函数体单独绘制）、
  break/continue/return 等常见结构；
- 每个节点带有 line / end_line，前端用沙箱 sys.settrace 的真实行号轨迹回放高亮；
- 对 try/with/class/match 等复杂语句折叠为一个步骤框（真实轨迹仍可定位），
  代码过长时省略后续节点并提示，保证任何可编译代码都能得到一张可读的流程图。
"""
from __future__ import annotations

import ast
import re
import unicodedata
from typing import Any

MAX_NODES = 120
MAX_LABEL_CHARS = 180
MAX_DEPTH = 28

GAP = 34
BRANCH_GAP = 36
MSG_TRUNCATED = "…代码较长，后续步骤已省略"


def _units(ch: str) -> int:
    if ord(ch) > 0x2E7F or unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _wrap_text(label: str, max_units: int, max_lines: int = 6) -> list[str]:
    s = re.sub(r"\s+", " ", str(label or "")).strip()
    if len(s) > MAX_LABEL_CHARS:
        s = s[: MAX_LABEL_CHARS - 1] + "…"
    lines: list[str] = []
    cur = ""
    used = 0
    for ch in s:
        cu = _units(ch)
        if used + cu > max_units and cur:
            lines.append(cur)
            cur = ""
            used = 0
        cur += ch
        used += cu
    if cur or not lines:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][:-1] + "…"
    return lines


def _unparse(node: ast.AST, fallback: str = "") -> str:
    try:
        return str(ast.unparse(node)).strip()
    except Exception:
        return fallback


def _contains_call(node: ast.AST, names: set[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            if isinstance(fn, ast.Name) and fn.id in names:
                return True
    return False


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _end_line(node: ast.AST) -> int:
    return int(getattr(node, "end_lineno", None) or getattr(node, "lineno", 0) or 0)


class _Builder:
    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = []
        self.edges: list[dict[str, Any]] = []
        self._nid = 0
        self._pending_functions: list[tuple[dict[str, Any], ast.AST]] = []
        self._budget_noted = False
        self._stopped = False

    # ── nodes / edges ───────────────────────────────────────────────────
    def _make_node(
        self,
        shape: str,
        label: str,
        *,
        line: int | None = None,
        end_line: int | None = None,
        kind: str | None = None,
        func_name: str | None = None,
    ) -> dict[str, Any]:
        self._nid += 1
        nid = f"n{self._nid}"
        raw = str(label or "")
        if shape == "dot":
            lines: list[str] = []
            w, h = 24, 24
        else:
            if len(raw) > MAX_LABEL_CHARS:
                raw = raw[: MAX_LABEL_CHARS - 1] + "…"
            if shape == "decision":
                lines = _wrap_text(raw, 28)
                w = 300
                h = max(84, 44 + len(lines) * 18)
            elif shape == "startend":
                lines = _wrap_text(raw, 16)
                w = 132
                h = 46
            elif shape == "jump":
                lines = _wrap_text(raw, 30)
                w = 240
                h = max(48, 26 + len(lines) * 18)
            elif shape == "note":
                lines = _wrap_text(raw, 30)
                w = 260
                h = max(46, 24 + len(lines) * 18)
            else:
                lines = _wrap_text(raw, 44)
                w = 300
                h = max(50, 26 + len(lines) * 18)
        node: dict[str, Any] = {
            "id": nid,
            "shape": shape,
            "label": raw,
            "lines": lines,
            "line": int(line) if line else 0,
            "end_line": int(end_line or line or 0),
            "x": 0,
            "y": 0,
            "w": w,
            "h": h,
        }
        if kind:
            node["kind"] = kind
        if func_name:
            node["func"] = func_name
        return node

    def _add(self, node: dict[str, Any], cx: float, y: float) -> dict[str, Any]:
        node["x"] = int(round(cx - node["w"] / 2))
        node["y"] = int(round(y))
        self.nodes.append(node)
        return node

    def _edge(
        self,
        a: dict[str, Any],
        b: dict[str, Any],
        from_side: str = "b",
        to_side: str = "t",
        label: str = "",
        kind: str = "normal",
    ) -> None:
        self.edges.append(
            {
                "from": a["id"],
                "to": b["id"],
                "from_side": from_side,
                "to_side": to_side,
                "label": label or "",
                "kind": kind,
            }
        )

    def _connect(self, exits: list[dict[str, Any]], node: dict[str, Any]) -> None:
        for ex in exits:
            self._edge(
                ex["node"],
                node,
                ex.get("side", "b"),
                "t",
                ex.get("label", ""),
                ex.get("kind", "normal"),
            )

    # ── statement specs ─────────────────────────────────────────────────
    def _simple_spec(self, st: ast.stmt) -> dict[str, Any] | None:
        if isinstance(st, ast.Pass):
            return None
        if _is_docstring(st):
            return None
        line = int(getattr(st, "lineno", 0) or 0)
        end_line = _end_line(st) or line

        if isinstance(st, ast.Break):
            return self._make_node("jump", "break", line=line, end_line=end_line, kind="break")
        if isinstance(st, ast.Continue):
            return self._make_node("jump", "continue", line=line, end_line=end_line, kind="continue")
        if isinstance(st, ast.Return):
            label = _unparse(st, "return")
            return self._make_node("jump", label, line=line, end_line=end_line, kind="return")
        if isinstance(st, ast.Raise):
            return self._make_node("jump", _unparse(st, "raise"), line=line, end_line=end_line, kind="raise")

        if isinstance(st, (ast.Import, ast.ImportFrom)):
            return self._make_node("process", _unparse(st, "import"), line=line, end_line=end_line, kind="import")

        if isinstance(st, ast.Assign):
            src = _unparse(st, "赋值")
            shape = "io" if _contains_call(st.value, {"input"}) else "process"
            return self._make_node(shape, src, line=line, end_line=end_line, kind="assign")
        if isinstance(st, ast.AnnAssign):
            src = _unparse(st, "赋值")
            shape = "io" if st.value is not None and _contains_call(st.value, {"input"}) else "process"
            return self._make_node(shape, src, line=line, end_line=end_line, kind="assign")
        if isinstance(st, ast.AugAssign):
            return self._make_node("process", _unparse(st, "赋值"), line=line, end_line=end_line, kind="assign")

        if isinstance(st, ast.Expr):
            src = _unparse(st, "语句")
            if isinstance(st.value, ast.Call) and _contains_call(st.value, {"input", "print"}):
                shape = "io"
            else:
                shape = "process"
            return self._make_node(shape, src, line=line, end_line=end_line, kind="expr")

        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = _unparse(st.args, "")
            name = getattr(st, "name", "?")
            prefix = "async def" if isinstance(st, ast.AsyncFunctionDef) else "def"
            label = f"{prefix} {name}({args}):" if args else f"{prefix} {name}():"
            return self._make_node(
                "def", label, line=line, end_line=line, kind="def", func_name=name
            )

        # try / with / class / match / 其他语句：折叠为一个步骤框，真实轨迹仍按行号定位
        src = _unparse(st, type(st).__name__)
        if len(src) > MAX_LABEL_CHARS - 12:
            src = src[: MAX_LABEL_CHARS - 13] + "…"
        if "\n" in src:
            first = src.split("\n", 1)[0]
            label = f"{first} …（共 {max(1, end_line - line + 1)} 行）"
        else:
            label = src
        return self._make_node("process", label, line=line, end_line=end_line, kind="block")

    def _decision_spec(
        self, label: str, st: ast.AST, header: ast.AST, kind: str
    ) -> dict[str, Any]:
        line = int(getattr(st, "lineno", 0) or 0)
        end_line = int(getattr(header, "end_lineno", None) or line)
        if end_line < line:
            end_line = line
        return self._make_node("decision", label, line=line, end_line=end_line, kind=kind)

    # ── width estimation (for branch placement) ─────────────────────────
    def _estimate_width(self, stmts: list[ast.stmt], depth: int = 0) -> float:
        if depth > 10:
            return 300.0
        width = 260.0
        for st in stmts:
            if isinstance(st, ast.Pass) or _is_docstring(st):
                continue
            if isinstance(st, ast.If):
                yw = self._estimate_width(st.body, depth + 1)
                ow = self._estimate_width(st.orelse, depth + 1)
                width = max(width, 300.0, yw + ow + 2 * BRANCH_GAP + 40.0)
            elif isinstance(st, (ast.For, ast.While, ast.AsyncFor)):
                bw = self._estimate_width(st.body, depth + 1)
                width = max(width, 300.0, bw + 60.0)
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                width = max(width, 300.0)
            else:
                width = max(width, 326.0)
        return width

    # ── layout ──────────────────────────────────────────────────────────
    def _layout_block(
        self,
        stmts: list[ast.stmt],
        cx: float,
        y: float,
        exits: list[dict[str, Any]],
        ctx: dict[str, Any],
        depth: int = 0,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], float]:
        entry: dict[str, Any] | None = None
        bottom = y
        if depth > MAX_DEPTH:
            if not self._budget_noted:
                self._budget_noted = True
                note = self._add(self._make_node("note", "…嵌套过深，后续步骤已省略"), cx, y)
                self._connect(exits, note)
                return note, [{"node": note, "side": "b"}], note["y"] + note["h"]
            return None, [], y
        for st in stmts:
            if isinstance(st, ast.Pass) or _is_docstring(st):
                continue
            if len(self.nodes) >= MAX_NODES or self._stopped:
                if not self._budget_noted:
                    self._budget_noted = True
                    self._stopped = True
                    note = self._add(self._make_node("note", MSG_TRUNCATED), cx, y)
                    if entry is None:
                        entry = note
                    self._connect(exits, note)
                    exits = [{"node": note, "side": "b"}]
                    bottom = note["y"] + note["h"]
                break
            if isinstance(st, ast.If):
                entry_sub, exits, bottom = self._layout_if(st, cx, y, exits, ctx, depth)
                if entry is None:
                    entry = entry_sub
                y = bottom + GAP
                continue
            if isinstance(st, (ast.For, ast.While, ast.AsyncFor)):
                entry_sub, exits, bottom = self._layout_loop(st, cx, y, exits, ctx, depth)
                if entry is None:
                    entry = entry_sub
                y = bottom + GAP
                continue
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                spec = self._simple_spec(st)
                if spec is None:
                    continue
                defn = self._add(spec, cx, y)
                if entry is None:
                    entry = defn
                self._connect(exits, defn)
                self._pending_functions.append((defn, st))
                exits = [{"node": defn, "side": "b"}]
                bottom = defn["y"] + defn["h"]
                y = bottom + GAP
                continue
            spec = self._simple_spec(st)
            if spec is None:
                continue
            n = self._add(spec, cx, y)
            if entry is None:
                entry = n
            self._connect(exits, n)
            bottom = n["y"] + n["h"]
            y = bottom + GAP
            if isinstance(st, ast.Break):
                if ctx.get("loop_stack"):
                    ctx["loop_stack"][-1]["breaks"].append(n)
                exits = []
            elif isinstance(st, ast.Continue):
                if ctx.get("loop_stack"):
                    ctx["loop_stack"][-1]["continues"].append(n)
                exits = []
            elif isinstance(st, ast.Return):
                if isinstance(ctx.get("returns"), list):
                    ctx["returns"].append(n)
                exits = []
            else:
                exits = [{"node": n, "side": "b"}]
        return entry, exits, bottom

    def _layout_if(
        self,
        st: ast.If,
        cx: float,
        y: float,
        exits: list[dict[str, Any]],
        ctx: dict[str, Any],
        depth: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        cond = _unparse(st.test, "条件")
        spec = self._decision_spec(f"{cond} ?", st, st.test, "if")
        n = self._add(spec, cx, y)
        self._connect(exits, n)
        top = n["y"] + n["h"] + GAP
        yw = self._estimate_width(st.body, depth + 1)
        ow = self._estimate_width(st.orelse, depth + 1)
        yes_cx = cx - 28 - yw / 2
        no_cx = cx + 28 + ow / 2
        yes_entry, yes_exits, yes_bottom = self._layout_block(
            st.body, yes_cx, top, [], ctx, depth + 1
        )
        no_entry, no_exits, no_bottom = self._layout_block(
            st.orelse, no_cx, top, [], ctx, depth + 1
        )
        new_exits: list[dict[str, Any]] = []
        if yes_entry:
            self._edge(n, yes_entry, "l", "t", "是")
            new_exits.extend(yes_exits)
        else:
            new_exits.append({"node": n, "side": "l", "label": "是"})
        if no_entry:
            self._edge(n, no_entry, "r", "t", "否")
            new_exits.extend(no_exits)
        else:
            new_exits.append({"node": n, "side": "r", "label": "否"})
        bottom = max(
            n["y"] + n["h"],
            yes_bottom if yes_entry else 0.0,
            no_bottom if no_entry else 0.0,
        )
        return n, new_exits, bottom

    def _layout_loop(
        self,
        st: ast.stmt,
        cx: float,
        y: float,
        exits: list[dict[str, Any]],
        ctx: dict[str, Any],
        depth: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], float]:
        if isinstance(st, ast.For):
            target = _unparse(st.target, "i")
            it = _unparse(st.iter, "range(...)")
            label = f"for {target} in {it}:"
            header = st.iter
            kind = "for"
        else:
            cond = _unparse(getattr(st, "test", None), "条件")
            label = f"while {cond}:"
            header = getattr(st, "test", st)
            kind = "while"
        spec = self._decision_spec(label, st, header, kind)
        n = self._add(spec, cx, y)
        self._connect(exits, n)
        body_top = n["y"] + n["h"] + GAP
        frame: dict[str, Any] = {"breaks": [], "continues": []}
        loop_stack = ctx.setdefault("loop_stack", [])
        loop_stack.append(frame)
        body_entry, body_exits, body_bottom = self._layout_block(
            getattr(st, "body", []), cx, body_top, [], ctx, depth + 1
        )
        loop_stack.pop()
        if body_entry:
            self._edge(n, body_entry, "b", "t", "是")
        else:
            body_bottom = n["y"] + n["h"]
        for ex in body_exits:
            self._edge(ex["node"], n, ex.get("side", "b"), "l", ex.get("label", ""), "back")
        for cn in frame["continues"]:
            self._edge(cn, n, "l", "l", "", "back")
        dot_y = max(body_bottom, n["y"] + n["h"]) + GAP
        dot = self._add(self._make_node("dot", "", kind="loop_exit"), cx, dot_y)
        self._edge(n, dot, "r", "t", "否")
        for bn in frame["breaks"]:
            self._edge(bn, dot, "r", "t", "", "dashed")
        new_exits = [{"node": dot, "side": "b"}]
        bottom = dot["y"] + dot["h"]
        orelse = getattr(st, "orelse", None)
        if orelse:
            oe, oexits, obottom = self._layout_block(
                orelse, cx, bottom + GAP, new_exits, ctx, depth + 1
            )
            if oe:
                new_exits = oexits
                bottom = obottom
        return n, new_exits, bottom

    def _layout_functions(self, start_x: float, start_y: float) -> None:
        cur_y = start_y
        idx = 0
        while idx < len(self._pending_functions):
            defn, st = self._pending_functions[idx]
            idx += 1
            body = getattr(st, "body", []) or []
            if not any(not isinstance(x, ast.Pass) and not _is_docstring(x) for x in body):
                continue
            fw = self._estimate_width(body, 0)
            fn_cx = start_x + max(140.0, fw / 2)
            ctx: dict[str, Any] = {"loop_stack": [], "returns": []}
            entry, exits, bottom = self._layout_block(body, fn_cx, cur_y, [], ctx, 0)
            if entry:
                self._edge(defn, entry, "r", "t", "函数体", "dashed")
            dot_y = (bottom if entry else cur_y) + GAP
            dot = self._add(self._make_node("dot", "", kind="func_end"), fn_cx, dot_y)
            if entry:
                for ex in exits:
                    self._edge(ex["node"], dot, ex.get("side", "b"), "t")
            for rn in ctx.get("returns", []):
                self._edge(rn, dot, "b", "t", "", "dashed")
            cur_y = dot["y"] + dot["h"] + 70

    def build(self, tree: ast.Module) -> dict[str, Any]:
        root_cx = 420.0
        start = self._add(self._make_node("startend", "开始", kind="start"), root_cx, 20)
        ctx: dict[str, Any] = {"loop_stack": [], "returns": None}
        entry, exits, bottom = self._layout_block(
            list(tree.body), root_cx, start["y"] + start["h"] + GAP, [{"node": start, "side": "b"}], ctx, 0
        )
        end_y = (bottom if entry else start["y"] + start["h"]) + GAP
        end = self._add(self._make_node("startend", "结束", kind="end"), root_cx, end_y)
        if entry:
            self._connect(exits, end)
        else:
            self._edge(start, end, "b", "t")
        if self._pending_functions:
            main_right = max(n["x"] + n["w"] for n in self.nodes)
            self._layout_functions(main_right + 150.0, 30.0)
        # 归一化坐标，避免负坐标
        min_x = min((n["x"] for n in self.nodes), default=0)
        min_y = min((n["y"] for n in self.nodes), default=0)
        if min_x < 24 or min_y < 24:
            dx = 24 - min_x if min_x < 24 else 0
            dy = 24 - min_y if min_y < 24 else 0
            for n in self.nodes:
                n["x"] += dx
                n["y"] += dy
        return {
            "ok": True,
            "nodes": self.nodes,
            "edges": self.edges,
            "stats": {"node_count": len(self.nodes), "edge_count": len(self.edges)},
        }


def build_flowchart(code: str) -> dict[str, Any]:
    """将 Python 代码转换为前端可渲染的流程图 JSON。

    返回：
      {"ok": True, "nodes": [...], "edges": [...], "stats": {...}}
      或 {"ok": False, "error": "...", "line": 可选行号}
    """
    if not isinstance(code, str):
        return {"ok": False, "error": "代码必须为字符串"}
    src = code.replace("\r\n", "\n").replace("\r", "\n")
    if not src.strip():
        return {"ok": False, "error": "代码为空"}
    try:
        tree = ast.parse(src, filename="<student-code>")
    except SyntaxError as exc:
        lineno = exc.lineno
        msg = exc.msg or "语法错误"
        return {
            "ok": False,
            "error": f"第 {lineno} 行语法错误：{msg}" if lineno else f"语法错误：{msg}",
            "line": lineno,
        }
    except (RecursionError, MemoryError, ValueError):
        return {"ok": False, "error": "代码结构过于复杂，无法生成流程图"}
    try:
        return _Builder().build(tree)
    except Exception:
        return {"ok": False, "error": "流程图生成失败（代码结构暂不支持）"}
