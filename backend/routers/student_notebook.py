"""Notebook 代码执行：每次 cell 在隔离沙箱中运行（CRIT-1 修复后）。"""
import asyncio
import json
import re
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request
from auth import get_current_student
from utils_sandbox import run_code_isolated
from services.python_flowchart import build_flowchart

router = APIRouter(prefix="/student/notebook", tags=["student-notebook"])

# 审查 P1：请求体大小上限依赖（5MB，覆盖代码/笔记本载荷；超大 JSON 在解析前拦截）
async def _limit_body(request: Request):
    from routers.proxy_common import _read_body_limited
    await _read_body_limited(request, 5 * 1024 * 1024)

NB_ALLOWED_FORMATS = ("ipynb", "py", "pyw", "pyi")
NB_CELL_MARKER_RE = re.compile(r"^\s*#\s*%%(?:\s|$)")


def _ext_from_format(fmt: str) -> str:
    """合法化导出格式后缀。"""
    fmt = (fmt or "ipynb").lower().strip().lstrip(".")
    if fmt not in NB_ALLOWED_FORMATS:
        raise HTTPException(400, f"不支持的导出格式: {fmt}（仅支持 {'/'.join(NB_ALLOWED_FORMATS)}）")
    return fmt


def _cells_to_py(cells_data: list, include_cell_marker: bool = True, header_extra: str = "") -> str:
    """将 cells 序列化为 Python 源码。
    - include_cell_marker=True：保留 # %% 分隔（.py / .pyw）
    - include_cell_marker=False：纯 Python 脚本（.pyi）
    """
    out_lines = [
        "# -*- coding: utf-8 -*-",
        f"# Exported from AI Teaching Platform Notebook at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if header_extra:
        out_lines.append("# " + header_extra)
    if not include_cell_marker:
        out_lines.append("# Stub-only export: markdown cells are omitted.")
    out_lines.append("")

    for idx, c in enumerate(cells_data, start=1):
        # 终审五批（P3）：cells 元素类型保护——畸形 .ipynb 里可能混入非 dict
        # 元素（字符串/数字），c.get 抛 AttributeError → 500；跳过非 dict 项
        if not isinstance(c, dict):
            continue
        ct = c.get("cell_type") or c.get("type") or "code"
        # 修复（P2）：source 类型保护——.ipynb 规范允许 source 为字符串或
        # 字符串数组（行列表），手写/第三方生成的 notebook 常混用；原
        # (c.get("source") or "").rstrip() 遇 list 直接 AttributeError →
        # 导出 500。非字符串一律 JSON 序列化后按字符串处理。
        source = c.get("source") or ""
        if not isinstance(source, str):
            source = json.dumps(source, ensure_ascii=False)
        source = source.rstrip()
        if include_cell_marker:
            out_lines.append(f"# %% [cell {idx}] {ct}")
            out_lines.append(f"# In[{idx}]")
            if ct == "markdown":
                for line in source.splitlines() or [""]:
                    out_lines.append("# " + line)
            else:
                if source:
                    out_lines.append(source)
            out_lines.append("")
        else:
            if ct == "code" and source:
                out_lines.append(f"# ---- Cell {idx} (code) ----")
                out_lines.append(source)
                out_lines.append("")

    return "\n".join(out_lines).rstrip() + "\n"


def _detect_import_format(content: str) -> str:
    """根据内容自动判断 .ipynb / .py / .pyi。"""
    s = content.lstrip()
    if s.startswith("{") or s.startswith("["):
        return "ipynb"
    if NB_CELL_MARKER_RE.match(s.splitlines()[0] if s.splitlines() else ""):
        return "py"
    if NB_CELL_MARKER_RE.search(s):
        return "py"
    return "py"


def _py_to_cells(content: str) -> list:
    """将 Python 源码按 # %% 分隔拆为 cells。"""
    lines = content.splitlines()
    cells = []
    cur_lines = []
    cur_type = "code"
    seen_marker = False

    def is_generated_preamble(block: list[str]) -> bool:
        meaningful = [line.strip() for line in block if line.strip()]
        if not meaningful:
            return True
        return any("Exported from" in line for line in meaningful)

    def normalize_source(cell_type: str, block: list[str]) -> str:
        src_lines = list(block)
        if src_lines and re.match(r"^\s*#\s*In\[\d+\]\s*$", src_lines[0]):
            src_lines = src_lines[1:]
        if cell_type == "markdown":
            restored = []
            for line in src_lines:
                if line.startswith("# "):
                    restored.append(line[2:])
                elif line == "#":
                    restored.append("")
                else:
                    restored.append(line)
            src_lines = restored
        return "\n".join(src_lines).strip("\n")

    def flush():
        if not cur_lines and not cells:
            return
        src = normalize_source(cur_type, cur_lines)
        if not src and not cur_lines:
            return
        cells.append({"cell_type": cur_type, "source": src, "outputs": []})

    for line in lines:
        m = re.match(r"^\s*#\s*%%\s*(?:\[[^\]]*\]\s*)?(markdown|md|code)?\s*$", line, re.IGNORECASE)
        if m:
            if not seen_marker:
                if cur_lines and not is_generated_preamble(cur_lines):
                    flush()
                else:
                    cur_lines = []
                seen_marker = True
            else:
                flush()
            tag = (m.group(1) or "").lower()
            cur_type = "markdown" if tag in ("markdown", "md") else "code"
            cur_lines = []
        else:
            cur_lines.append(line)
    flush()
    if not cells:
        cells.append({"cell_type": "code", "source": content.strip(), "outputs": []})
    return cells



@router.post("/start")
def notebook_start(body: dict, s: dict = Depends(get_current_student)):
    # 前端按 timeout_seconds 约定展示执行超时提示（P1-9 配套）
    from config import settings
    timeout_seconds = getattr(settings, "CODE_RUN_TIMEOUT", 10) or 10
    return {"session_id": body.get("session_id", "default"), "status": "started", "timeout_seconds": timeout_seconds}


@router.post("/run", dependencies=[Depends(_limit_body)])
async def notebook_run(body: dict, s: dict = Depends(get_current_student)):
    """执行一个 cell 并返回输出（CRIT-1 修复后：隔离沙箱，禁止继承敏感 env）。"""
    from config import settings
    code = body.get("code", "")
    stdin_text = body.get("stdin", "")
    # 终审十一批（P3）：类型防护——code/stdin 非字符串（前端异常/脚本直调传
    # list/int）时 len() 可能通过而 code.strip() 抛 AttributeError → 500。
    # 与 /student/run-code、/admin/assignments/run-code 同口径显式 400。
    if not isinstance(code, str) or not isinstance(stdin_text, str):
        raise HTTPException(400, "code 与 stdin 必须为字符串")
    # 修复：与 /run-code 对齐的代码长度上限（无限制时任意大小请求体进入沙箱，
    # Windows 下无 RLIMIT 兜底，配合内存炸弹可拖垮服务）
    if len(code) > 50_000:
        raise HTTPException(413, "代码过长（上限 50000 字符），请精简后重试")
    # 修复（终审）：stdin 同样限长（64KB）——原无上限，communicate(input=...)
    # 会把任意大小输入驻留内存并写入子进程管道，可拖垮后端内存
    if len(stdin_text) > 64 * 1024:
        raise HTTPException(400, "标准输入过长（上限 65536 字符）")
    want_flow = body.get("flowchart") is True
    if not code.strip():
        return {"stdout": "", "stderr": "", "returncode": 0}

    def _preflight():
        try:
            compile(code, '<cell>', 'exec')
            return None, (build_flowchart(code) if want_flow else None)
        except SyntaxError as se:
            return se, (build_flowchart(code) if want_flow else None)

    _se, _pre_flow = await asyncio.to_thread(_preflight)
    if _se is not None:
        out = {"stdout": "", "stderr": f"{_se.__class__.__name__}: {_se}", "returncode": -1}
        if want_flow:
            out["flowchart"] = _pre_flow
            out["trace"] = []
            out["trace_truncated"] = False
        return out

    # 修复：沙箱执行限流（无限制时学生可并发刷沙箱进程消耗服务器资源）
    # 终审修复（P2）：check_sandbox_rate 含 MongoDB 原子计数往返
    # （find_one_and_update），同步调用会阻塞事件循环——移出到线程池
    try:
        from utils_sandbox import check_sandbox_rate
        await asyncio.to_thread(check_sandbox_rate, s["id"])
    except PermissionError as _pe:
        raise HTTPException(429, str(_pe))

    timeout = getattr(settings, "CODE_RUN_TIMEOUT", 10) or 10
    # 终审修复（P1-9）：沙箱执行放入独立线程池——run_code_isolated 阻塞等待
    # 子进程（最长 timeout 秒），在事件循环上直接调用会冻结全部请求；走默认
    # 执行器则与 DB 往返共享线程，沙箱并发一高即拖垮全应用。_SANDBOX_EXECUTOR
    # 在 utils_sandbox.py 模块级定义（默认 32 线程独立池，见 SANDBOX_MAX_WORKERS），此处局部导入避免与
    # 测试的 fake utils_sandbox 模块冲突（顶层 import 会因缺属性失败）。
    from utils_sandbox import _SANDBOX_EXECUTOR, try_enter_sandbox, leave_sandbox
    loop = asyncio.get_running_loop()
    _sid_key = str(s.get("id") or s.get("_id") or "")
    if not try_enter_sandbox(_sid_key):
        raise HTTPException(429, "已有代码正在运行，请等待完成后重试")

    def _run():
        # V4.4.6：统一入口——配置 SANDBOX_URL 时由独立沙箱容器执行（OS 级隔离）
        res = run_code_isolated(
            code, stdin_text=stdin_text, timeout=timeout, prefix="cell_", trace=want_flow
        )
        flow = build_flowchart(code) if want_flow else None
        return res, flow

    try:
        result, flow = await loop.run_in_executor(_SANDBOX_EXECUTOR, _run)
    finally:
        leave_sandbox(_sid_key)

    # 提取沙箱注入的 matplotlib 图像（plt.show() → base64 PNG）
    import re as _re
    _figure_b64 = None
    _stdout = result["stdout"] or ""
    _m = _re.search(r"__SANDBOX_FIGURE__:([A-Za-z0-9+/=]+)", _stdout)
    if _m:
        _figure_b64 = _m.group(1)
        _stdout = _re.sub(r"__SANDBOX_FIGURE__:[A-Za-z0-9+/=]+\n?", "", _stdout)

    out = {
        "stdout": _stdout,
        "stderr": result["stderr"] if not result["timed_out"] else f"执行超时（{timeout} 秒）",
        "returncode": result["returncode"],
    }
    if _figure_b64:
        out["figure"] = f"data:image/png;base64,{_figure_b64}"
    if result["timed_out"]:
        out["returncode"] = -1
    if want_flow:
        out["flowchart"] = flow
        tr = result.get("trace")
        out["trace"] = tr if isinstance(tr, list) else []
        out["trace_truncated"] = bool(result.get("trace_truncated", False))
    return out


@router.post("/stop")
def notebook_stop(body: dict, s: dict = Depends(get_current_student)):
    return {"ok": True}


@router.post("/import", dependencies=[Depends(_limit_body)])
def notebook_import(body: dict, s: dict = Depends(get_current_student)):
    # 终审十三批（P3）：content/format 类型防护——非字符串（脚本直调传
    # int/list/dict）时原 len(content) 抛 TypeError / .lower() 抛
    # AttributeError → 500，显式 400（与 /run 入口口径一致）
    content = body.get("content", "")
    fmt_raw = body.get("format") or ""
    if not isinstance(content, str) or not isinstance(fmt_raw, str):
        raise HTTPException(400, "content 与 format 必须为字符串")
    if not content:
        raise HTTPException(400, "请提供 .ipynb / .py / .pyw / .pyi 内容")
    fmt = fmt_raw.lower().strip().lstrip(".")
    if not fmt:
        fmt = _detect_import_format(content)
    # 修复：导入规模上限（对齐 /run 的 50k 代码限制，防止巨型请求体拖垮解析）
    if len(content) > 2_000_000:
        raise HTTPException(413, "导入内容过大（上限 2MB），请精简后重试")
    if fmt == "ipynb":
        try:
            nb = json.loads(content)
        except json.JSONDecodeError:
            raise HTTPException(400, "无效的 .ipynb 格式")
        cells = []
        raw_cells = nb.get("cells", [])
        if len(raw_cells) > 500:
            raise HTTPException(413, "Notebook 单元数过多（上限 500 个）")
        for c in raw_cells:
            # 终审五批（P3）：cells 元素类型保护——畸形 .ipynb 混入非 dict 元素
            # 时跳过（原 c.get 抛 AttributeError → 500）
            if not isinstance(c, dict):
                continue
            ct = c.get("cell_type", "code")
            # 终审四批（P3）：source 类型保护——ipynb 规范允许 source 为字符串或
            # 字符串数组，手写/第三方生成的文件可能为 null/数字等非法类型，
            # "".join() 直接抛 TypeError → 500。与 _cells_to_py 同款宽容处理。
            _src = c.get("source") or ""
            if isinstance(_src, str):
                source = _src
            elif isinstance(_src, list):
                source = "".join(str(x) for x in _src)
            else:
                source = str(_src)
            if len(source) > 50_000:
                raise HTTPException(413, "单个单元代码过长（上限 50000 字符）")
            cells.append({"cell_type": ct, "source": source, "outputs": []})
        return {"cells": cells, "format": "ipynb"}
    if fmt in ("py", "pyw", "pyi"):
        return {"cells": _py_to_cells(content), "format": fmt}
    raise HTTPException(400, f"不支持的导入格式: {fmt}")


@router.post("/export", dependencies=[Depends(_limit_body)])
def notebook_export(body: dict, s: dict = Depends(get_current_student)):
    cells_data = body.get("cells", [])
    fmt = _ext_from_format(body.get("format", "ipynb"))
    filename_hint = (body.get("filename") or "").strip()

    if fmt == "ipynb":
        nb_cells = []
        for c in cells_data:
            # 终审四批（P3）：source 类型保护——ipynb 规范允许 source 为字符串
            # 数组（前端/第三方导入器可能传 list），.splitlines 遇 list 抛
            # AttributeError → 500。非字符串按 _cells_to_py 同款处理。
            # 终审五批（P3）：cells 元素本身也校验（畸形数据混入非 dict）
            if not isinstance(c, dict):
                continue
            _src = c.get("source", "")
            if not isinstance(_src, str):
                _src = json.dumps(_src, ensure_ascii=False) if _src else ""
            lines = _src.splitlines(keepends=True)
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            nb_cells.append({
                "cell_type": c.get("cell_type", "code"),
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": lines,
            })
        notebook = {
            "cells": nb_cells,
            "metadata": {
                "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                "language_info": {"name": "python", "version": "3.0.0"},
            },
            "nbformat": 4,
            "nbformat_minor": 5,
        }
        content = json.dumps(notebook, ensure_ascii=False, indent=2)
        mime = "application/json"
    elif fmt in ("py", "pyw"):
        # .py 和 .pyw 内容完全一致（区别仅在 Windows 上是否弹出控制台）
        hint = f".{fmt} 适合在 IDE / VSCode / Spyder / PyCharm 中以 cell 方式运行"
        content = _cells_to_py(cells_data, include_cell_marker=True,
                               header_extra=hint)
        mime = "text/x-python"
    else:  # pyi
        content = _cells_to_py(cells_data, include_cell_marker=False,
                               header_extra="Stub-only export: cell markers stripped. "
                                            "Use as a reference skeleton.")
        mime = "text/x-python"

    return {"content": content, "format": fmt, "mime": mime, "filename_hint": filename_hint}
