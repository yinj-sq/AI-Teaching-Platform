"""Excel/CSV 导入导出。"""
import csv
import io
import re
from datetime import datetime
from typing import List, Dict, Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from utils import safe_name as _safe_name


def _fmt_dt(v, fmt="%Y-%m-%d %H:%M:%S") -> str:
    """V4.4.6（轻微项）：导出时间字段类型校验——历史脏数据（created_at 非
    datetime，如字符串）直接 strftime 会 AttributeError → 500。"""
    if isinstance(v, datetime):
        return v.strftime(fmt)
    return str(v) if v else ""


# XML 1.0 非法控制字符：openpyxl 写单元格遇到即抛 IllegalCharacterError（500）。
# 学生对话/AI 输出/导入数据中常混入 \x00-\x08 \x0b \x0c \x0e-\x1f（如终端转义序列）。
_XML_INVALID_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _safe_cell_value(val) -> Any:
    """防 Excel 公式注入：以 =, +, -, @, \\t, \\r 开头的字符串前缀 ' 强制为文本。

    修复：Excel/CSV 公式注入的完整前缀集合（OWASP）：= + - @ \\t（制表符）
    \\r（回车）都能在旧版 Excel 中触发公式求值。
    另：过滤 XML 1.0 非法控制字符，避免 openpyxl 写单元格抛 IllegalCharacterError
    导致导出接口 500（学生提交内容/AI 输出中常见）。
    """
    s = str(val) if val is not None else ""
    if s:
        s = _XML_INVALID_CHARS.sub("", s)
    if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s if s != str(val) else val


REQUIRED_COLUMNS = ["学号", "姓名", "班级", "年级"]


def _normalize_header(h: Any) -> str:
    return str(h).strip() if h is not None else ""


def parse_student_file(filename: str, content: bytes) -> List[Dict[str, str]]:
    """返回 [{'学号':..., '姓名':..., '班级':..., '年级':...}] 列表。"""
    # 终审十七批（P3）：解析行数上限——原实现无行数上限、rows 全量累积，
    # 20MB 上传限额内的构造文件（百万空行 xlsx/CSV）可放大数 GB XML 解析
    # 与内存占用，长时间打满 worker（admin-only 面，故为资源防护而非权限修复）。
    # 教学场景一个年级全部学生也远小于该上限。
    _MAX_IMPORT_ROWS = 50000
    name = filename.lower()
    rows: List[List[Any]] = []
    if name.endswith(".csv"):
        # 修复（P2）：CSV 编码解码回退——国内教师常用 Excel/WPS 另存的 GBK/
        # GB18030 编码 CSV（且常带 BOM），原仅按 utf-8-sig 解码且 errors="ignore"
        # 会把中文全部丢弃成乱码数据。依次尝试 UTF-8(含 BOM)→GBK→GB18030，
        # 全部失败才报错（errors="strict" 保证不再静默吞字符）。
        text = None
        for enc in ("utf-8-sig", "gbk", "gb18030"):
            try:
                text = content.decode(enc)
                break
            except (UnicodeDecodeError, LookupError):
                continue
        if text is None:
            raise ValueError("文件编码无法识别（支持 UTF-8 / GBK / GB18030）")
        reader = csv.reader(io.StringIO(text))
        rows = [r for i, r in enumerate(reader) if i < _MAX_IMPORT_ROWS]
    else:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= _MAX_IMPORT_ROWS:
                break
            rows.append(list(r))
    if not rows:
        raise ValueError("文件为空")
    header = [_normalize_header(c) for c in rows[0]]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise ValueError(f"缺少必填列：{','.join(missing)}（要求：学号 / 姓名 / 班级 / 年级）")
    idx = {c: header.index(c) for c in REQUIRED_COLUMNS}
    out: List[Dict[str, str]] = []
    for row in rows[1:]:
        if not row or all(c in (None, "") for c in row):
            continue
        rec = {c: (str(row[idx[c]]).strip() if idx[c] < len(row) and row[idx[c]] is not None else "") for c in REQUIRED_COLUMNS}
        if rec["学号"] and rec["姓名"] and rec["班级"] and rec["年级"]:
            out.append(rec)
    return out






def export_grading_results(rows: list, title: str, class_filter: str, type_label: str,
                           extra_columns: list = None):
    """导出评分结果 Excel。

    extra_columns：附加列名列表（如填空题的逐空列 ["空①", "空②", ...]），
    对应 rows 中的键 "blank_1"、"blank_2"…，插入在「姓名」列之后。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = u"评分结果"

    headers = [u"班级", u"学号", u"姓名", u"评分", u"AI评分", u"批改类型", u"评语", u"AI评语", u"是否优秀", u"批改时间"]
    extra_columns = extra_columns or []
    if extra_columns:
        headers = headers[:3] + extra_columns + headers[3:]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, size=11)
        cell.fill = PatternFill(start_color="E8F0FE", end_color="E8F0FE", fill_type="solid")

    for r in rows:
        values = [_safe_cell_value(r.get(h, "")) for h in [
            "class_name", "student_id", "student_name", "score", "ai_score",
            "grading_type", "comment", "ai_comment", "is_excellent", "graded_at"
        ]]
        if extra_columns:
            blank_values = [_safe_cell_value(r.get(f"blank_{i+1}", "")) for i in range(len(extra_columns))]
            values = values[:3] + blank_values + values[3:]
        ws.append(values)

    widths = [14, 14, 12, 8, 8, 12, 40, 40, 10, 16]
    if extra_columns:
        widths = widths[:3] + [18] * len(extra_columns) + widths[3:]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    fname = u"评分结果_" + _safe_name(title)
    if class_filter:
        fname += u"_" + _safe_name(class_filter)
    if type_label != u"全部":
        fname += u"_" + type_label
    fname += ".xlsx"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue(), fname


def export_template() -> tuple[bytes, str]:
    """导出学生导入模板。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "模板"
    ws.append(["学号", "姓名", "班级", "年级"])
    ws.append(["2023001", "张三", "计算机 2301", "2023 级"])
    bold = Font(bold=True)
    for c in ws[1]:
        c.font = bold
    ws.column_dimensions['A'].width = 15
    ws.column_dimensions['B'].width = 15
    ws.column_dimensions['C'].width = 20
    ws.column_dimensions['D'].width = 15
    buf = io.BytesIO()
    wb.save(buf)
    fname = "学生导入模板.xlsx"
    return buf.getvalue(), fname


def export_invite_codes(rows: List[Dict[str, Any]], class_name: str = "全部班级") -> tuple[bytes, str]:
    wb = Workbook()
    ws = wb.active
    ws.title = "邀请码"
    headers = ["序号", "班级", "学号", "姓名", "邀请码", "状态", "生成时间"]
    ws.append(headers)
    bold = Font(bold=True)
    fill = PatternFill("solid", fgColor="DCE6F1")
    side = Side(style="thin", color="999999")
    border = Border(left=side, right=side, top=side, bottom=side)
    for c in ws[1]:
        c.font = bold
        c.fill = fill
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    for i, r in enumerate(rows, 1):
        ws.append([
            i, _safe_cell_value(r.get("class_name", "")), _safe_cell_value(r.get("student_id", "")),
            _safe_cell_value(r.get("name", "")),
            r.get("invite_code", ""), "启用" if r.get("is_active") else "停用",
            _fmt_dt(r.get("created_at"), "%Y-%m-%d %H:%M"),
        ])
    for col in ws.columns:
        max_len = max((len(str(c.value)) for c in col if c.value is not None), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 2, 10), 40)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.border = border
            c.alignment = Alignment(vertical="center")
    buf = io.BytesIO()
    wb.save(buf)
    # V4.4.7（P2）：班级名可能含 / \ : * ? " < > | 等非法字符导致下载失败，
    # 复用 _safe_name 清洗（与 _coerce_safe_filename 同口径）
    fname = f"邀请码_{_safe_name(class_name)}_{datetime.now().strftime('%Y%m%d')}.xlsx"
    return buf.getvalue(), fname


def export_usage(rows: List[Dict[str, Any]]) -> tuple[bytes, str]:
    wb = Workbook()
    ws = wb.active
    ws.title = "用量"
    ws.append(["时间", "班级", "学号", "姓名", "模型", "输入 Token", "输出 Token", "总 Token", "费用 (USD)", "IP 地址"])
    bold = Font(bold=True)
    for c in ws[1]:
        c.font = bold
    for r in rows:
        ws.append([
            _fmt_dt(r.get("created_at")),
            _safe_cell_value(r.get("class_name", "")), _safe_cell_value(r.get("student_id", "")),
            _safe_cell_value(r.get("name", "")),
            _safe_cell_value(r.get("model_name", "")), r.get("prompt_tokens", 0), r.get("completion_tokens", 0),
            r.get("total_tokens", 0), r.get("cost", 0.0), _safe_cell_value(r.get("client_ip", "")),
        ])
    for col in ws.columns:
        max_len = max((len(str(c.value)) for c in col if c.value is not None), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 2, 10), 40)
    buf = io.BytesIO()
    wb.save(buf)
    fname = f"用量记录_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return buf.getvalue(), fname


def export_conversations(rows: List[Dict[str, Any]], file_path: str | None = None) -> tuple[bytes | None, str]:
    """导出对话记录为 Excel。

    file_path 提供时直接写磁盘（终审修复 P1-8：万行级导出不再整份驻留内存，
    由调用方配合 FileResponse 流式回传），返回 (None, fname)；缺省保持原
    bytes 行为（测试与旧调用方兼容）。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "对话记录"
    ws.append(["时间", "班级", "学号", "姓名", "IP 地址", "模型", "对话内容", "AI 回复"])
    bold = Font(bold=True)
    wrap_text = Alignment(wrap_text=True, vertical="top")
    for c in ws[1]:
        c.font = bold
        c.alignment = Alignment(horizontal="center", vertical="center")
    for r in rows:
        ws.append([
            _fmt_dt(r.get("created_at")),
            _safe_cell_value(r.get("class_name", "")),
            _safe_cell_value(r.get("student_id", "")),
            _safe_cell_value(r.get("student_name", "")),
            _safe_cell_value(r.get("client_ip", "")),
            _safe_cell_value(r.get("model_name", "")),
            _safe_cell_value(r.get("messages", "")),
            _safe_cell_value(r.get("response_content", "")),
        ])
    ws.column_dimensions['A'].width = 18
    ws.column_dimensions['B'].width = 15
    ws.column_dimensions['C'].width = 15
    ws.column_dimensions['D'].width = 12
    ws.column_dimensions['E'].width = 15
    ws.column_dimensions['F'].width = 15
    ws.column_dimensions['G'].width = 50
    ws.column_dimensions['H'].width = 50
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = wrap_text
    fname = f"对话记录_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    if file_path:
        # 直接写磁盘，避免万行级 Excel 整份驻留内存（P1-8）
        wb.save(file_path)
        return None, fname
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), fname
