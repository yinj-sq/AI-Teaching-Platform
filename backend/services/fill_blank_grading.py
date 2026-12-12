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
import difflib
import logging
import math
import re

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


def _answers_match(student_ans: str, accepted: list[str], accepted_norm: list[str]) -> bool:
    """宽松比较：先 strip 精确比较，再内部空格归一化比较（设计 §3.3）。"""
    s = str(student_ans).strip()
    if not s:
        return False
    if s in accepted:
        return True
    s_norm = _normalize_spaces(s)
    return s_norm in accepted_norm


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

def _extract_answer_from_line(student_line: str, template_line: str, blank_no: int) -> str | None:
    """从学生行中提取第 blank_no 空的学生答案；未作答/未替换标记返回 None。

    用 difflib.SequenceMatcher 对比模板行与学生行，收集差异块：
    1. 行完全相同 → 未作答；
    2. 差异块含该空标记且学生已替换 → 返回学生侧块内容；
    3. 上下文提取：用标记前后缀在整行中定位 → 提取中间段；
    4. 兜底：单一差异块直接返回；
    5. 结果仍含标记字符 → 视为未替换，返回 None。
    """
    if not isinstance(student_line, str):
        student_line = str(student_line)
    if student_line == template_line:
        return None

    marker_unicode, marker_ascii = _marker_chars_for(blank_no)
    marker = marker_unicode or marker_ascii

    # 审查 P1：SequenceMatcher 对超长单行最坏 O(n²) 时间与内存（2MB×2MB
    # 单行输入可达 TB 级），学生提交 2MB 上限文件且无行长度限制即可打挂
    # 批改 worker。行超限视为无法定位该空（返回 None），不影响进程。
    _MAX_COMPARE_LINE = 64 * 1024
    if len(template_line) > _MAX_COMPARE_LINE or len(student_line) > _MAX_COMPARE_LINE:
        return None

    # V6.1：按模板字面量构造正则，支持一行多个空（print(②, ③)）。
    # 只捕获每个空第一次出现的位置；行尾注释里重复出现的标记按通配处理，
    # 学生是否顺带改注释都不影响结果。
    occ = _marker_occurrences(template_line)
    if occ:
        parts: list[str] = []
        seen: set[int] = set()
        pos = 0
        for start, end, no in occ:
            parts.append(re.escape(template_line[pos:start]))
            if no not in seen:
                parts.append(f"(?P<b{no}>.*?)")
                seen.add(no)
            else:
                parts.append(r"(?:.*?)")
            pos = end
        parts.append(re.escape(template_line[pos:]))
        try:
            m = re.fullmatch("".join(parts), student_line)
        except re.error:
            m = None
        if m is not None and blank_no in seen:
            val = m.group(f"b{blank_no}")
            if val is None:
                return None
            val = val.strip()
            if not val or _has_marker(val):
                return None
            return val
        if m is not None:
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

        # 定位该空所在行
        lineno = marker_to_line.get(blank_no)
        student_answer = None
        if lineno is not None:
            if lineno < len(student_lines) and lineno < len(template_lines):
                student_answer = _extract_answer_from_line(
                    student_lines[lineno], template_lines[lineno], blank_no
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
