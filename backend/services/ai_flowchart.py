"""AI 辅助流程图绘制（V6.4）。

当静态 AST 解析失败（如语法不完整、模板占位符未替换、代码结构无法解析）时，
调用后台已启用的对话/编程模型，把代码与题意转成与 flowchart-modal.js 兼容的
流程图 JSON（节点、连线、布局坐标）。模型输出经过严格白名单清洗与自动布局，
不直接信任上游 JSON。
"""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
from fastapi import HTTPException

from config import settings
from utils import UPSTREAM_USER_AGENT

logger = logging.getLogger("ai_flowchart")

# 独立有界线程池：AI 辅助绘制可能等待上游 45 秒，不能占用默认线程池
# （默认池同时承接 DB 限流/练习留痕等 to_thread 调用）。
try:
    _AI_FLOW_MAX_WORKERS = max(1, min(int(os.environ.get("AI_FLOW_MAX_WORKERS", "4") or 4), 16))
except Exception:
    _AI_FLOW_MAX_WORKERS = 4
AI_FLOW_MAX_INFLIGHT = max(2, _AI_FLOW_MAX_WORKERS * 2)
_AI_FLOW_EXECUTOR = ThreadPoolExecutor(max_workers=_AI_FLOW_MAX_WORKERS, thread_name_prefix="ai_flow")
_AI_FLOW_INFLIGHT = 0
_AI_FLOW_LOCK = threading.Lock()


def try_enter_ai_flow() -> bool:
    """占用一个 AI 流程图并发名额；超出上限快速返回 False（避免无界排队）。"""
    global _AI_FLOW_INFLIGHT
    with _AI_FLOW_LOCK:
        if _AI_FLOW_INFLIGHT >= AI_FLOW_MAX_INFLIGHT:
            return False
        _AI_FLOW_INFLIGHT += 1
        return True


def leave_ai_flow() -> None:
    global _AI_FLOW_INFLIGHT
    with _AI_FLOW_LOCK:
        _AI_FLOW_INFLIGHT = max(0, _AI_FLOW_INFLIGHT - 1)


_REDACT_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|AIza[0-9A-Za-z_\-]{10,}|Bearer\s+\S+)", re.I)


def _redact_log(text: str) -> str:
    return _REDACT_RE.sub("***", str(text or ""))[:200]


MAX_AI_NODES = 30
VALID_SHAPES = ("startend", "process", "decision", "io", "def", "jump", "note")
SHAPE_STYLE_WIDTH = {"startend": 132, "decision": 210, "io": 220, "process": 220,
                     "def": 220, "jump": 200, "note": 220}


def _units(ch: str) -> int:
    return 2 if ord(ch) > 0x2E7F or unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _wrap_text(label: str, max_units: int, max_lines: int = 5) -> list[str]:
    s = re.sub(r"\s+", " ", str(label or "")).strip()
    if len(s) > 120:
        s = s[:119] + "…"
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


def _infer_shape(label: str, explicit: Any) -> str:
    if explicit in VALID_SHAPES:
        return explicit
    t = str(label or "")
    if re.search(r"开始|结束|^start$|^end$", t, re.I):
        return "startend"
    if "?" in t or "？" in t or re.search(r"\bif\b|\bwhile\b|\bfor\b", t):
        return "decision"
    if re.search(r"\binput\s*\(|\bprint\s*\(|输入|输出", t):
        return "io"
    if re.search(r"^\s*(async\s+)?def\b", t):
        return "def"
    if re.search(r"\b(return|break|continue|raise)\b", t):
        return "jump"
    return "process"


def _extract_json_object(text: str) -> dict | None:
    if not isinstance(text, str) or not text.strip():
        return None
    # 限制扫描长度与候选尝试次数，避免异常大响应/大量 { 造成平方级耗时
    text = text[:65536]
    start = text.find("{")
    attempts = 0
    while start >= 0 and attempts < 20:
        attempts += 1
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        break
        start = text.find("{", start + 1)
    return None


def _layout(nodes: list[dict], edges: list[dict]) -> None:
    """自动布局：识别回边后按最长路径分层，从左到右排布，写回 x/y/w/h/lines。"""
    n = len(nodes)
    if not n:
        return
    ids = [x["id"] for x in nodes]
    id_to_idx = {nid: i for i, nid in enumerate(ids)}
    out_edges: dict[str, list[str]] = {nid: [] for nid in ids}
    back_edges: set[tuple[str, str]] = set()
    for e in edges:
        if e["from"] in out_edges and e["to"] in id_to_idx:
            out_edges[e["from"]].append(e["to"])

    # 从 start 节点（或第一个节点）DFS 识别回边（循环/回跳）
    state = {nid: 0 for nid in ids}
    start_id = next((x["id"] for x in nodes if x.get("shape") == "startend"), ids[0])

    def dfs(u: str) -> None:
        state[u] = 1
        for v in out_edges.get(u, []):
            if state.get(v) == 1:
                back_edges.add((u, v))
            elif state.get(v) == 0:
                dfs(v)
        state[u] = 2

    dfs(start_id)
    for nid in ids:
        if state[nid] == 0:
            dfs(nid)

    fwd = [(e["from"], e["to"]) for e in edges
           if e["from"] in id_to_idx and e["to"] in id_to_idx
           and (e["from"], e["to"]) not in back_edges]
    # Kahn 最长路径分层；若仍有环（极端情况）按原始顺序退化
    indeg = {nid: 0 for nid in ids}
    adj: dict[str, list[str]] = {nid: [] for nid in ids}
    for u, v in fwd:
        if v not in adj[u]:
            adj[u].append(v)
            indeg[v] += 1
    level = {nid: 0 for nid in ids}
    queue = [nid for nid in ids if indeg[nid] == 0]
    seen = 0
    while queue:
        u = queue.pop(0)
        seen += 1
        for v in adj[u]:
            level[v] = max(level[v], level[u] + 1)
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)
    if seen < n:
        level = {nid: i for i, nid in enumerate(ids)}

    for idx, node in enumerate(nodes):
        shape = node["shape"]
        w = SHAPE_STYLE_WIDTH.get(shape, 220)
        label = node.get("label", "")
        max_units = 20 if shape == "decision" else 32
        lines = _wrap_text(label, max_units)
        if shape == "startend":
            h = 46
        elif shape == "decision":
            h = max(82, 42 + len(lines) * 18)
        else:
            h = max(48, 26 + len(lines) * 18)
        node["w"] = w
        node["h"] = h
        node["lines"] = lines

    by_level: dict[int, list[int]] = {}
    for idx, node in enumerate(nodes):
        by_level.setdefault(level[node["id"]], []).append(idx)
    col_w = 270
    row_gap = 30
    margin = 30
    y = margin
    # 各层独立纵向排列（每层居中于整体最高列）
    max_rows = max(len(v) for v in by_level.values()) if by_level else 1
    col_heights = {lv: sum(nodes[i]["h"] for i in col) + row_gap * max(0, len(col) - 1)
                   for lv, col in by_level.items()}
    max_h = max(col_heights.values()) if col_heights else 0
    for lv, col in by_level.items():
        x = margin + lv * col_w
        cy = margin + max(0, (max_h - col_heights[lv]) / 2)
        for i in col:
            node = nodes[i]
            node["x"] = int(round(x))
            node["y"] = int(round(cy))
            cy += node["h"] + row_gap

    # 规范化边方向：正向边右→左，回边底→顶，同层底→顶
    for e in edges:
        a = id_to_idx.get(e["from"])
        b = id_to_idx.get(e["to"])
        if a is None or b is None:
            continue
        la, lb = level[ids[a]], level[ids[b]]
        if (ids[a], ids[b]) in back_edges or lb <= la:
            if lb == la:
                e["from_side"], e["to_side"] = "b", "t"
            else:
                e["from_side"], e["to_side"] = "b", "t"
                e["kind"] = "back"
        else:
            e["from_side"], e["to_side"] = "r", "l"


def sanitize_ai_flowchart(raw: Any, model_name: str = "") -> dict:
    """把模型返回的任意 JSON 清洗成前端可渲染的流程图结构。"""
    if isinstance(raw, dict) and isinstance(raw.get("flowchart"), dict):
        raw = raw["flowchart"]
    if not isinstance(raw, dict):
        return {"ok": False, "error": "AI 返回的流程图格式无法解析"}
    raw_nodes = raw.get("nodes")
    raw_edges = raw.get("edges")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return {"ok": False, "error": "AI 未返回流程图节点"}
    nodes: list[dict] = []
    seen_ids: set[str] = set()
    for i, item in enumerate(raw_nodes):
        if len(nodes) >= MAX_AI_NODES:
            break
        if isinstance(item, str):
            item = {"label": item}
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("text") or "").strip()
        label = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", label)[:120]
        if not label:
            continue
        raw_id = str(item.get("id") or f"n{i + 1}").strip()[:40]
        # 自动补全的开始/结束节点使用 _ai_start / _ai_end 保留 id，模型返回的同名 id 必须避让
        if not raw_id or raw_id in seen_ids or raw_id in ("_ai_start", "_ai_end"):
            base_id = f"n{i + 1}"
            while base_id in seen_ids or base_id in ("_ai_start", "_ai_end"):
                base_id += "_"
            raw_id = base_id
        seen_ids.add(raw_id)
        shape = _infer_shape(label, item.get("shape"))
        node = {
            "id": raw_id,
            "shape": shape,
            "label": label,
            "kind": "ai",
            "line": 0,
            "end_line": 0,
        }
        if shape == "startend":
            if re.search(r"结束|完成|^end$", label, re.I):
                node["kind"] = "end"
            else:
                node["kind"] = "start"
        nodes.append(node)
    if not nodes:
        return {"ok": False, "error": "AI 返回的流程图节点为空"}
    # 保证有开始/结束框
    if not any(n["shape"] == "startend" and n.get("kind") != "end" for n in nodes):
        nodes.insert(0, {"id": "_ai_start", "shape": "startend", "label": "开始",
                         "kind": "start", "line": 0, "end_line": 0})
    if not any(n["shape"] == "startend" and (n.get("kind") == "end"
                                             or re.search(r"结束|完成|^end$", n["label"], re.I)) for n in nodes):
        nodes.append({"id": "_ai_end", "shape": "startend", "label": "结束",
                      "kind": "end", "line": 0, "end_line": 0})
    nodes = nodes[:MAX_AI_NODES + 2]
    ids = {n["id"] for n in nodes}
    edges: list[dict] = []
    if isinstance(raw_edges, list):
        seen_pairs: set[tuple[str, str, str]] = set()
        for item in raw_edges:
            if len(edges) >= 80:
                break
            if not isinstance(item, dict):
                continue
            a = str(item.get("from") or item.get("source") or "").strip()
            b = str(item.get("to") or item.get("target") or "").strip()
            if a not in ids or b not in ids or a == b:
                continue
            label = str(item.get("label") or "").strip()[:10]
            key = (a, b, label)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            edges.append({"from": a, "to": b, "label": label,
                          "from_side": "r", "to_side": "l", "kind": "normal"})
    if not edges:
        # 模型没给连线时按节点顺序串起来，至少保证可读
        for a, b in zip(nodes, nodes[1:]):
            edges.append({"from": a["id"], "to": b["id"], "label": "",
                          "from_side": "r", "to_side": "l", "kind": "normal"})
    else:
        # 孤立开始/结束框补连线
        connected = {e["from"] for e in edges} | {e["to"] for e in edges}
        start_nodes = [n for n in nodes if n.get("kind") == "start"]
        end_nodes = [n for n in nodes if n.get("kind") == "end"]
        if start_nodes and start_nodes[0]["id"] not in connected and len(nodes) > 1:
            first_other = next((n for n in nodes if n is not start_nodes[0]), None)
            if first_other:
                edges.append({"from": start_nodes[0]["id"], "to": first_other["id"],
                              "label": "", "from_side": "r", "to_side": "l", "kind": "normal"})
        if end_nodes and end_nodes[-1]["id"] not in connected and len(nodes) > 1:
            prev = next((n for n in reversed(nodes) if n is not end_nodes[-1]), None)
            if prev:
                edges.append({"from": prev["id"], "to": end_nodes[-1]["id"],
                              "label": "", "from_side": "r", "to_side": "l", "kind": "normal"})
    _layout(nodes, edges)
    return {
        "ok": True,
        "nodes": nodes,
        "edges": edges,
        "stats": {"node_count": len(nodes), "edge_count": len(edges)},
        "ai_generated": True,
        "ai_model": model_name,
    }


def pick_model(database) -> dict | None:
    """选择用于 AI 辅助绘图的已启用对话/编程模型。"""
    if database is None:
        return None
    try:
        preferred = getattr(settings, "AI_GRADE_MODEL", "") or ""
        if preferred:
            m = database["model_configs"].find_one(
                {"model_id": preferred, "is_active": True,
                 "model_type": {"$in": ["chat", "code"]}})
            if m:
                return m
        m = database["model_configs"].find_one(
            {"is_active": True, "model_type": {"$in": ["chat", "code"]}},
            sort=[("display_order", 1)])
        if m:
            return m
        return database["model_configs"].find_one(
            {"is_active": True, "model_type": {"$in": ["chat", "code"]}})
    except Exception:
        return None


_PLACEHOLDER_RE = re.compile(r"[①②③④⑤⑥⑦⑧⑨⑩]")
# 题库模板空位使用 ①②③ 或 ____；下划线占位符常出现在学生手改后的不完整代码中
_UNDERSCORE_PLACEHOLDER_RE = re.compile(r"(?<![A-Za-z0-9_])_{3,}(?![A-Za-z0-9_])")


def validate_ai_flowchart_code(code: str) -> str | None:
    """校验代码是否适合调用 AI 辅助绘制。

    明确禁止：模板仍含 ①②③ / ____ 等占位符、空输入、仅注释、语法不完整/语法错误。
    这类情况应先让学生补全或修正代码，不能浪费模型调用去猜答案。
    返回错误提示字符串；通过返回 None。
    """
    if not isinstance(code, str) or not code.strip():
        return "代码为空，不能调用 AI 辅助绘制"
    if _PLACEHOLDER_RE.search(code):
        return "代码中仍含 ①②③ 等模板占位符，请先补全后再运行（不调用 AI 辅助绘制）"
    if _UNDERSCORE_PLACEHOLDER_RE.search(code):
        return "代码中仍含 ____ 等下划线占位符，请先补全后再运行（不调用 AI 辅助绘制）"
    try:
        tree = ast.parse(code, "<student-code>", "exec")
    except SyntaxError as e:
        line = f"第 {e.lineno} 行" if getattr(e, "lineno", None) else ""
        return f"代码不完整或存在语法错误（{line}{e.msg or '语法错误'}），请先修正后再运行（不调用 AI 辅助绘制）"
    except (ValueError, TypeError):
        return "代码格式无法解析，请检查后再运行（不调用 AI 辅助绘制）"
    if not tree.body:
        return "代码为空或只有注释，不完整，请先补全后再运行（不调用 AI 辅助绘制）"
    return None


def _prompt(code: str, error: str, description: str, question_title: str) -> str:
    desc = (description or "").strip()[:1200]
    title = (question_title or "").strip()[:100]
    return f"""你是一位耐心的中学信息技术老师。下面这段学生 Python 代码暂时无法用程序静态分析画出流程图（原因：{error or '代码结构暂不支持'}）。
请严格逐语句转译学生当前写出的代码，画出一张如实反映代码执行的流程图。

题目：{title or '（未提供）'}
题目描述：{desc or '（未提供）'}
学生代码：
```python
{(code or '')[:4000]}
```

只输出一个 JSON 对象（不要 Markdown 代码块、不要解释文字），格式必须为：
{{"title":"流程图标题","nodes":[{{"id":"n1","shape":"startend","label":"开始"}},{{"id":"n2","shape":"process","label":"步骤说明"}}],"edges":[{{"from":"n1","to":"n2","label":""}}]}}
要求：
1. 节点数不超过 25 个；shape 只能是 startend（开始/结束）、process（处理）、decision（判断）、io（输入/输出）、def（函数定义）、jump（跳转/返回）；
2. 判断节点必须有两条出边，label 分别写“是”和“否”；循环要有回边；
3. 每个节点 label 用简洁中文描述+必要代码，不超过 30 个字；
4. 必须包含唯一的“开始”和“结束”节点；
5. 严格以学生代码为准逐语句转译，不得修正代码中的错误、不得补全缺失逻辑、不得新增代码中不存在的步骤、不得根据题目标准答案臆造步骤；若某条语句明显有误，按代码原样用 note/process 节点标注“代码有误：……”。"""


def _extract_text(proto: str, data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    if proto == "anthropic":
        parts = []
        for b in data.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
        return "\n".join(parts)
    if proto == "openai_responses":
        parts = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("content"), list):
                for c in item["content"]:
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text") and isinstance(c.get("text"), str):
                        parts.append(c["text"])
            elif item.get("type") in ("output_text", "text") and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    choices = data.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict):
            c = msg.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return "\n".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
            return str(msg.get("reasoning_content") or msg.get("text") or "")
    return ""


def generate_ai_flowchart(database, code: str, error: str = "", description: str = "",
                          question_title: str = "", timeout: int = 45) -> dict:
    """调用后台模型生成流程图；返回 {"ok": True, "flowchart": doc, "model": ...} 或 {"ok": False, "error": ...}。"""
    blocked = validate_ai_flowchart_code(code)
    if blocked:
        return {"ok": False, "error": blocked, "rejected": True}
    cfg = pick_model(database)
    if not cfg:
        return {"ok": False, "error": "后台没有可用的对话/编程模型，请老师先在「模型管理」配置并启用模型"}
    try:
        from routers.proxy_common import _resolve_upstream_url
        from utils import effective_chat_protocol
        model_name = str(cfg.get("upstream_model_id") or cfg.get("model_id") or "")
        url, headers = _resolve_upstream_url(cfg)
        proto = effective_chat_protocol(url, cfg.get("api_format", "openai"))
        prompt = _prompt(code, error, description, question_title)
        max_tokens = 2048
        try:
            if cfg.get("max_tokens") is not None:
                # 该模型可能为批改配置了较小输出上限（如 512）；流程图 JSON 需要至少 2048
                max_tokens = max(2048, min(int(cfg.get("max_tokens")), 8192))
        except (TypeError, ValueError):
            max_tokens = 2048
        if proto == "anthropic":
            body = {
                "model": model_name,
                "max_tokens": max_tokens,
                "temperature": 0.1,
                "messages": [{"role": "user", "content": prompt}],
            }
        elif proto == "openai_responses":
            body = {
                "model": model_name,
                "input": prompt,
                "max_output_tokens": max_tokens,
            }
        else:
            body = {
                "model": model_name,
                "temperature": 0.1,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
            }
        req_headers = {**headers, "Content-Type": "application/json"}
        with httpx.Client(timeout=float(timeout), headers={"User-Agent": UPSTREAM_USER_AGENT}) as client:
            req = client.build_request("POST", url, json=body, headers=req_headers)
            resp = client.send(req, stream=True)
            try:
                clen = resp.headers.get("content-length")
                if clen and clen.isdigit() and int(clen) > 2 * 1024 * 1024:
                    return {"ok": False, "error": "AI 返回内容过大，无法解析"}
                chunks = []
                total = 0
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > 2 * 1024 * 1024:
                        return {"ok": False, "error": "AI 返回内容过大，无法解析"}
                    chunks.append(chunk)
                raw = b"".join(chunks)
                status = resp.status_code
            finally:
                resp.close()
        if status == 429:
            return {"ok": False, "error": "AI 服务繁忙或配额不足，请稍后重试"}
        if status in (401, 403):
            return {"ok": False, "error": "AI 服务鉴权失败，请联系老师检查后台模型配置"}
        if status >= 400:
            logger.warning("AI 流程图上游失败: status=%s model=%s body=%s",
                           status, model_name, _redact_log(raw.decode("utf-8", "replace")))
            return {"ok": False, "error": "AI 服务暂时不可用，请稍后重试"}
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {"ok": False, "error": "AI 返回格式异常，无法解析"}
        content = _extract_text(proto, data)
        obj = _extract_json_object(content)
        if obj is None:
            return {"ok": False, "error": "AI 返回的流程图格式无法解析，请稍后重试"}
        doc = sanitize_ai_flowchart(obj, model_name=model_name)
        if not doc.get("ok"):
            return {"ok": False, "error": doc.get("error") or "AI 流程图生成失败"}
        return {"ok": True, "flowchart": doc, "model": model_name}
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("AI 流程图生成异常: %s", e)
        return {"ok": False, "error": "AI 辅助绘制暂时不可用，请稍后重试"}
