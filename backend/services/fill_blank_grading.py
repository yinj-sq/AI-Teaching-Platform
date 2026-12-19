"""作业填空题规则化自动批改（V4.4.6：原设计文档 python_fill_grading_scheme.md 已随文档合并移除，本模块 docstring 即设计说明）。

将填空题批改从"AI 逐空评分"改为纯规则判分：
- 模板文件含填空标记（① ② ③ … 或 ASCII [1] [2] …），学生替换标记后上传同名文件；
- 按模板行号对齐 + difflib 提取学生每空答案（extract_answer_from_line）；
- 答案编码：`|` 多组完全不同答案、`//` 功能等价答案（含整数除法 `a//b` 消歧）；
- 宽松比较：strip 首尾空格 → 内部空格归一化二次比较；
- 空标准答案防护：标准答案为空 → 该空永远不计分（防"空匹配空"白卷满分漏洞）；
- 逐空独立判分、逐空累加，round(total, 2) 统一在返回值处。

本模块为纯函数：只依赖 assignment/submission 数据字典（鸭子类型），
不依赖 FastAPI/Flask/DB 上下文，可直接用 SimpleNamespace/dict 构造做单元测试。
"""
import ast
import difflib
import logging
import math
import re
from collections import defaultdict

logger = logging.getLogger("fill_blank_grading")

# 特殊填空标记：Unicode 带圈数字 ①-⑩（与答案键 1 基序号一一对应）
MARKERS = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"]
_MARKER_SET = frozenset(MARKERS)

# ASCII 兼容标记：`[1]` `[2]` … `[10]`（设计 §4：特殊标记的 ASCII 替代形式）
# 设计取舍（审查 P2 记录）：模板含 Python 代码片段 `a[1]` 等会被误判为
# 空 1 的标记——属已知限制（ASCII 标记本身是"带圈数字不可输入场景"的
# 兼容通道）；模板编写时应避免方括号数字紧邻标识符，或改用 Unicode 标记。
_ASCII_MARKER_PATTERN = re.compile(r"\[(\d{1,2})\]")

# 整数除法消歧正则（设计 §3.2）：`a // b` 前后是编程标识符/括号时，可能为
# 编程表达式中的整数除法，也可能为等价答案分隔符，需结合上下文判定。
_DIV_OR_SEP = re.compile(r"[A-Za-z0-9_\)\]]\s*//\s*[A-Za-z0-9_\(\[]")


# ── 答案编码解析（设计 §3）──────────────────────────────────────────────

def _is_separator(div_match: re.Match, group: str) -> bool:
    """判定一个 `//` 是等价答案分隔符还是整数除法（设计 §3.2 消歧）。

    - 等价形式优先：`//` 之后的同组文本含 `=`（赋值等价，如 `s+=1//s=s+1`）→ 分隔；
    - 其余（`a//b`、`a // b` 等纯表达式）→ 整数除法，不拆分。
    """
    tail = group[div_match.end():]
    return "=" in tail


def _split_group(group: str) -> list[str]:
    """按 `//` 拆分单个 `|` 组，整数除法不拆分（整体保留）。"""
    parts: list[str] = []
    rest = group
    while True:
        m = _DIV_OR_SEP.search(rest)
        if m is None:
            parts.append(rest)
            break
        if _is_separator(m, rest):
            # 匹配中的前导/尾随标识符字符属于答案本身，不能丢弃
            parts.append(rest[:m.start() + 1])
            rest = rest[m.end() - 1:]
        else:
            # 整数除法：从该 // 起整体作为一个可接受答案
            parts.append(rest)
            break
    return parts


def _split_variants(s: str) -> list[str]:
    """按 `|` 先拆（多组完全不同答案），组内再按 `//` 拆（等价答案），
    strip、去重保序（设计 §3.1 优先级；整数除法按 §3.2 消歧）。"""
    out: list[str] = []
    for group in s.split("|"):
        for variant in _split_group(group):
            variant = variant.strip()
            if variant and variant not in out:
                out.append(variant)
    return out


def _parse_acceptable_answers(answer) -> list[str]:
    """解析标准答案为可接受答案列表；空标准答案返回 []（空答案防护前置）。"""
    if answer is None:
        return []
    s = str(answer).strip()
    if not s:
        return []
    return _split_variants(s)


def _normalize_spaces(s: str) -> str:
    """内部空格归一化：删除所有空白，使 `s+=1` 与 `s += 1` 等价（设计 §3.3 意图）。

    仅在精确匹配失败后做二次比较，删除空白不会影响首尾空格处理（strip 在前）。
    """
    return "".join(str(s).split())


_PLAIN_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _canonical_expr(text: str) -> str | None:
    """把 Python 表达式/简单语句转成 AST 结构签名：忽略多余括号、引号风格与空白。

    仅做解析不执行代码；解析失败返回 None。
    """
    src = str(text or "").strip()
    if not src or len(src) > 300:
        return None
    for mode in ("eval", "exec"):
        try:
            tree = ast.parse(src, "<answer>", mode=mode)
        except (SyntaxError, ValueError, TypeError):
            continue
        if not tree.body:
            continue
        return mode + ":" + ast.dump(tree, include_attributes=False)
    return None


def _numeric_equal(a: str, b: str) -> bool:
    if not (_PLAIN_NUMBER_RE.match(a) and _PLAIN_NUMBER_RE.match(b)):
        return False
    try:
        fa, fb = float(a), float(b)
    except (ValueError, OverflowError):
        return False
    return fa == fb and fa == fa and fb == fb


def _answers_match(student_ans: str, accepted: list[str], accepted_norm: list[str]) -> bool:
    """宽松比较：精确 → 去空白 → AST/数值等价（如 (s-3) 与 s-3、'#' 与 "#"、8 与 8.0）。"""
    s = str(student_ans).strip()
    if not s:
        return False
    if s in accepted:
        return True
    s_norm = _normalize_spaces(s)
    if s_norm in accepted_norm:
        return True
    s_key = _canonical_expr(s)
    for i, a in enumerate(accepted):
        a_norm = accepted_norm[i] if i < len(accepted_norm) else _normalize_spaces(a)
        if _numeric_equal(s_norm, a_norm):
            return True
        if s_key:
            a_key = _canonical_expr(a)
            if a_key and a_key == s_key:
                return True
    return False


# ── 模板标记扫描（设计 §4.1）────────────────────────────────────────────

def _line_blank_markers(line: str) -> list[int]:
    """返回行中出现的空序号（1 基，按首次出现顺序去重）。"""
    out: list[int] = []
    for i, ch in enumerate(line):
        if ch in _MARKER_SET:
            n = MARKERS.index(ch) + 1
            if n not in out:
                out.append(n)
    for am in _ASCII_MARKER_PATTERN.finditer(line):
        try:
            n = int(am.group(1))
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 10 and n not in out:
            out.append(n)
    return out


def _marker_occurrences(line: str) -> list[tuple[int, int, int]]:
    """返回行内所有填空标记 (start, end, 空序号)，按位置排序。"""
    occ: list[tuple[int, int, int]] = []
    for i, ch in enumerate(line):
        if ch in _MARKER_SET:
            occ.append((i, i + 1, MARKERS.index(ch) + 1))
    for am in _ASCII_MARKER_PATTERN.finditer(line):
        try:
            n = int(am.group(1))
        except (TypeError, ValueError):
            continue
        if 1 <= n <= 10:
            occ.append((am.start(), am.end(), n))
    occ.sort()
    return occ


def _scan_markers(template_lines: list[str]) -> dict[int, int]:
    """扫描模板各行中的填空标记 → {空序号(1基): 行号(0基)}；每空首次出现位置生效。

    V6.1：一行允许多个空（如 print(②, ③)），原实现只认每行第一个标记，
    导致同一行第二个空永远定位不到、被判“未作答”。
    """
    marker_to_line: dict[int, int] = {}
    for lineno, line in enumerate(template_lines):
        for n in _line_blank_markers(line):
            if n not in marker_to_line:
                marker_to_line[n] = lineno
    return marker_to_line


def _has_marker(s: str) -> bool:
    """字符串是否仍含填空标记字符（Unicode 或 ASCII 形式）。"""
    if any(m in s for m in _MARKER_SET):
        return True
    return _ASCII_MARKER_PATTERN.search(s) is not None


def _marker_chars_for(blank_no: int) -> tuple[str, str]:
    """返回空序号对应的标记字符（Unicode 优先，ASCII 兜底），用于行内定位。"""
    if 1 <= blank_no <= 10:
        return MARKERS[blank_no - 1], f"[{blank_no}]"
    return "", f"[{blank_no}]"


# ── 答案提取（设计 §5.4 extract_answer_from_line）──────────────────────

def _linear_marker_match(literals: list[str], text: str) -> list[str] | None:
    """线性匹配：模板字面量片段之间是任意填空（等价原非贪婪正则，但无回溯风险）。

    literals 长度 = 填空数 + 1：[prefix, mid1, ..., suffix]。
    成功返回每个填空捕获的原始文本列表；失败返回 None。
    """
    if not text.startswith(literals[0]):
        return None
    pos = len(literals[0])
    caps: list[str] = []
    last = len(literals) - 1
    for idx in range(1, len(literals)):
        lit = literals[idx]
        if idx == last:
            if lit:
                if not text.endswith(lit):
                    return None
                end_pos = len(text) - len(lit)
                if end_pos < pos:
                    return None
                caps.append(text[pos:end_pos])
            else:
                caps.append(text[pos:])
            pos = len(text)
        else:
            found = text.find(lit, pos)
            if found < 0:
                return None
            caps.append(text[pos:found])
            pos = found + len(lit)
    return caps


def _extract_answer_from_line(student_line: str, template_line: str, blank_no: int) -> str | None:
    """从学生行中提取第 blank_no 空的学生答案；未作答/未替换标记返回 None。

    优先线性定位（支持一行多个空，天然免疫 ReDoS）；失败再用 difflib 差异块兜底。
    行长超过 _MAX_COMPARE_LINE 时视为无法定位（防止超长单行拖垮批改）。
    """
    _MAX_COMPARE_LINE = 2048
    if not isinstance(student_line, str):
        student_line = str(student_line)
    if student_line == template_line:
        return None
    if len(template_line) > _MAX_COMPARE_LINE or len(student_line) > _MAX_COMPARE_LINE:
        return None

    marker_unicode, marker_ascii = _marker_chars_for(blank_no)
    marker = marker_unicode or marker_ascii

    occ = _marker_occurrences(template_line)
    if occ:
        literals: list[str] = []
        pos = 0
        for start, end, _no in occ:
            literals.append(template_line[pos:start])
            pos = end
        literals.append(template_line[pos:])
        caps = _linear_marker_match(literals, student_line)
        if caps is not None:
            first_idx = next((i for i, (_s, _e, no) in enumerate(occ) if no == blank_no), None)
            if first_idx is None:
                return None
            val = caps[first_idx].strip()
            if not val or _has_marker(val):
                return None
            return val

    if len(template_line) > 1024 or len(student_line) > 1024:
        return None
    sm = difflib.SequenceMatcher(None, template_line, student_line)
    ops = [op for op in sm.get_opcodes() if op[0] != "equal"]

    # 差异块提取：模板侧块含该空标记 → 取同一块学生侧内容
    for tag, i1, i2, j1, j2 in ops:
        tblock = template_line[i1:i2]
        if marker and marker in tblock:
            sblock = student_line[j1:j2]
            if not _has_marker(sblock):
                return sblock.strip() or None
            return None  # 学生未替换标记

    # 上下文提取：标记前后缀定位
    if marker:
        prefix, _, suffix = template_line.partition(marker)
        if prefix or suffix:
            start = student_line.find(prefix) if prefix else 0
            if start >= 0:
                after_prefix = student_line[start + len(prefix):]
                if suffix:
                    end = after_prefix.find(suffix)
                    if end >= 0:
                        ctx = after_prefix[:end]
                    else:
                        ctx = after_prefix
                else:
                    ctx = after_prefix
                if ctx and not _has_marker(ctx):
                    return ctx.strip() or None

    # 兜底：单一差异块直接返回
    if len(ops) == 1:
        _, _, _, j1, j2 = ops[0]
        sblock = student_line[j1:j2]
        if not _has_marker(sblock):
            return sblock.strip() or None

    return None


def _strip_inline_comment(line: str) -> str:
    """去掉行内 # 注释（引号内的 # 保留），用于批改对齐时忽略注释改动。"""
    q = ""
    escaped = False
    for i, ch in enumerate(str(line)):
        if q:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == q:
                q = ""
        elif ch in "'\"":
            q = ch
        elif ch == "#":
            return str(line)[:i]
    return str(line)


def _skeleton_match(template_line: str, student_line: str) -> bool:
    """模板行（忽略空白与行尾注释、标记变通配）是否与学生行结构一致。

    采用去空白 + 线性片段匹配，避免正则回溯（学生可用超长异常行构造 ReDoS）。
    """
    tpl = "".join(_strip_inline_comment(template_line).split())
    stu = "".join(_strip_inline_comment(student_line).split())
    if not tpl or not stu or len(tpl) > 2048 or len(stu) > 2048:
        return False
    occ = _marker_occurrences(tpl)
    if not occ:
        return tpl == stu
    literals: list[str] = []
    pos = 0
    for start, end, _no in occ:
        literals.append(tpl[pos:start])
        pos = end
    literals.append(tpl[pos:])
    return _linear_marker_match(literals, stu) is not None


def _filtered_code_lines(lines: list[str]) -> list[tuple[int, str]]:
    """过滤空行与纯注释行，返回 [(原始行号, 行文本)]，用于容错对齐。"""
    out: list[tuple[int, str]] = []
    for idx, line in enumerate(lines or []):
        text = str(line)
        st = text.strip()
        if not st or st.startswith("#"):
            continue
        out.append((idx, text))
    return out


def _align_student_blank(template_line: str, template_lineno: int, student_lines: list[str],
                         tpl_filtered: list[tuple[int, str]],
                         stu_filtered: list[tuple[int, str]]) -> int | None:
    """把模板中某空所在行对齐到学生文件行号。

    学生增删空行/注释行/额外代码行会导致行号错位：先在相邻 ±64 行内统计
    “行结构匹配”的整体偏移票数，用多数行共同偏移对齐；这样顶部加辅助代码仍
    能对齐，而学生删掉某一行时该空不会被远处相似行误匹配（保持未作答）。
    """
    if not stu_filtered:
        return None
    tpos = next((pos for pos, (orig, _line) in enumerate(tpl_filtered)
                 if orig == template_lineno), None)
    if tpos is None:
        return None
    n_t, n_s = len(tpl_filtered), len(stu_filtered)
    window = 64
    votes: dict[int, int] = defaultdict(int)
    start_i = max(0, tpos - 100)
    end_i = min(n_t, tpos + 101)
    for i in range(start_i, end_i):
        tline = tpl_filtered[i][1]
        lo = max(0, i - window)
        hi = min(n_s, i + window + 1)
        for j in range(lo, hi):
            if _skeleton_match(tline, stu_filtered[j][1]):
                votes[j - i] += 1
    if votes:
        best_off = max(votes.items(), key=lambda kv: (kv[1], -abs(kv[0]), -kv[0]))[0]
        j = tpos + best_off
        if 0 <= j < n_s and _skeleton_match(template_line, stu_filtered[j][1]):
            return stu_filtered[j][0]
    if 0 <= tpos < n_s and _skeleton_match(template_line, stu_filtered[tpos][1]):
        return stu_filtered[tpos][0]
    # 行数未变（仅同行内改写法，例如引号风格变化）→ 保持按位对齐的旧行为
    if n_t == n_s and 0 <= tpos < n_s:
        return stu_filtered[tpos][0]
    return None


def _pick_student_file(sub_files: list, template_name: str) -> dict | None:
    """学生多文件时选择与模板同名的文件：先精确同名，再忽略大小写匹配。"""
    for f in sub_files or []:
        if (f or {}).get("name") == template_name:
            return f
    for f in sub_files or []:
        if (f or {}).get("name", "").lower() == (template_name or "").lower():
            return f
    return None


# ── 顶层评分入口 ────────────────────────────────────────────────────────

def grade_fill_blank_assignment(assignment: dict, submission: dict) -> dict:
    """对一份填空题提交执行规则化自动批改。

    返回 {"ok": True, "score", "comment", "ai_rubric", "ai_suggestions"}
    或 {"ok": False, "error": "..."}（配置/数据错误，不写库）。
    """
    template_files = assignment.get("template_files") or []
    if not template_files:
        return {"ok": False, "error": "请先配置模板文件"}
    template = template_files[0]
    template_name = str(template.get("name", "") or "template.txt")
    template_content = template.get("content", "")
    if not template_content:
        return {"ok": False, "error": "请先配置模板文件"}

    fill_blank_items = assignment.get("fill_blank_items") or []
    if not fill_blank_items:
        return {"ok": False, "error": "请先配置填空答案（各空参考答案与分值）"}

    template_lines = str(template_content).splitlines()
    marker_to_line = _scan_markers(template_lines)
    if not marker_to_line:
        return {"ok": False, "error": "模板文件未包含填空标记（① ② ③ …）"}

    sub_files = submission.get("files") or []
    stu_file = _pick_student_file(sub_files, template_name)
    if stu_file is None:
        return {"ok": False, "error": f"未找到与模板同名的学生提交文件（期望文件名：{template_name}）"}
    student_lines = str(stu_file.get("content", "")).splitlines()
    tpl_filtered = _filtered_code_lines(template_lines)
    stu_filtered = _filtered_code_lines(student_lines)

    total = 0.0
    rubric: dict = {}
    suggestions: list[str] = []
    correct_count = 0
    blank_count = len(fill_blank_items)
    # 终审修复（P2-5）：逐项安全解析后的分值记录——max_total 复用本表，
    # 避免对同一 score 字段二次 float() 裸解析（教师 API 不校验逐项 score
    # 类型，传 "abc"/nan 会 500；nan 按 0 处理，防止 nan 污染分母）
    parsed_scores: dict[int, float] = {}

    for i, item in enumerate(fill_blank_items, 1):
        blank_no = i
        label = MARKERS[blank_no - 1] if blank_no <= 10 else str(blank_no)
        score_value = item.get("score", 0)
        try:
            score_value = float(score_value)
        except (TypeError, ValueError):
            score_value = 0
        if math.isnan(score_value) or math.isinf(score_value):
            score_value = 0  # nan/inf 按 0 处理
        parsed_scores[i] = score_value
        max_score = score_value if score_value > 0 else 0

        # 空标准答案防护（设计 §6）：answer 与全部 alt_answers 为空 → 该空跳过不计分
        answer = str(item.get("answer", "") or "").strip()
        alt_answers = [str(a).strip() for a in (item.get("alt_answers") or []) if str(a).strip()]
        if not answer and not alt_answers:
            rubric[f"blank_{blank_no}"] = {
                "label": f"空{label}",
                "student_answer": "",
                "is_correct": False,
                "score": 0,
                "max_score": max_score,
                "comment": "标准答案未配置，该空不计分",
            }
            continue

        accepted = _parse_acceptable_answers(answer)
        for alt in alt_answers:
            for v in _parse_acceptable_answers(alt):
                if v not in accepted:
                    accepted.append(v)
        accepted_norm = [_normalize_spaces(a) for a in accepted]

        # 定位该空所在行：容错对齐（学生增删空行/注释行/额外代码行不整题错位）
        lineno = marker_to_line.get(blank_no)
        student_answer = None
        if lineno is not None and lineno < len(template_lines):
            aligned_lineno = _align_student_blank(
                template_lines[lineno], lineno, student_lines, tpl_filtered, stu_filtered
            )
            if aligned_lineno is not None and aligned_lineno < len(student_lines):
                student_answer = _extract_answer_from_line(
                    student_lines[aligned_lineno], template_lines[lineno], blank_no
                )
            # 行越界/提取失败 → 该空视为未作答（0 分，不崩溃）

        if student_answer is None:
            matched = False
            student_display = ""
            blank_comment = "未作答"
        else:
            matched = _answers_match(student_answer, accepted, accepted_norm)
            student_display = student_answer
            blank_comment = "回答正确" if matched else "回答错误"

        if matched:
            total += max_score
            correct_count += 1
            rubric[f"blank_{blank_no}"] = {
                "label": f"空{label}",
                "student_answer": student_display,
                "is_correct": True,
                "score": max_score,
                "max_score": max_score,
                "comment": "回答正确",
            }
        else:
            if student_answer is None:
                suggestions.append(f"空{label}：未作答，参考答案应为「{answer}」")
            else:
                suggestions.append(f"空{label}：参考答案应为「{answer}」，学生答案为「{student_display}」")
            rubric[f"blank_{blank_no}"] = {
                "label": f"空{label}",
                "student_answer": student_display,
                "is_correct": False,
                "score": 0,
                "max_score": max_score,
                "comment": blank_comment,
            }

    total = round(total, 2)
    # V4.4.6 修复：max_total 只统计"模板中可定位"的空（marker_to_line 有对应行的项）。
    # 此前累计全部已配置分值的项——超过 10 空（模板标记仅支持 ①-⑩）或标记未
    # 找到时空的第 11 项起恒为"未作答"0 分，却计入分母，评语出现"5/12"这类
    # 与实际可得上限不一致的分母。
    # 终审修复（P2-5）：复用循环中已安全解析的 parsed_scores（含 nan/inf 归一），
    # 不再对 score 字段二次 float()（"abc" 会抛 ValueError 导致 500）
    max_total = round(sum(
        parsed_scores.get(_i, 0)
        for _i, it in enumerate(fill_blank_items, 1)
        if marker_to_line.get(_i) is not None
        and (str(it.get("answer", "") or "").strip() or any(
            str(a).strip() for a in (it.get("alt_answers") or [])
        ))
    ), 2) if blank_count else 0
    comment = f"自动批改：共 {blank_count} 空，答对 {correct_count} 空，得分 {total}/{max_total or total} 分。"
    if not suggestions:
        suggestions.append("全部填空回答正确，继续保持！")

    return {
        "ok": True,
        "score": total,
        "comment": comment,
        "ai_rubric": rubric,
        "ai_suggestions": suggestions,
        "ai_comment": comment,
    }
