"""Python 题库知识点图谱与难度元数据（V6.4）。

题库 questions.json 中每道题带：
  difficulty: 1/2/3（基础/进阶/挑战）
  knowledge_points: 规范化知识点 id 列表（与 knowledge_graph.json 对应）
本模块提供按 mtime 缓存的图谱加载、题目元数据补全与展示字段生成。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

_BANK_DIR = Path(__file__).resolve().parent.parent / "assets" / "python_bank"
_GRAPH_PATH = _BANK_DIR / "knowledge_graph.json"

_lock = threading.Lock()
_cache: dict | None = None
_cache_mtime: float = 0.0

_DEFAULT_DIFFICULTY = {
    "1": {"label": "基础", "stars": "★☆☆", "color": "#16a34a", "description": ""},
    "2": {"label": "进阶", "stars": "★★☆", "color": "#d97706", "description": ""},
    "3": {"label": "挑战", "stars": "★★★", "color": "#dc2626", "description": ""},
}


def load_knowledge_graph() -> dict:
    """加载 knowledge_graph.json（按文件 mtime 缓存；文件缺失时返回空图谱）。"""
    global _cache, _cache_mtime
    try:
        mtime = _GRAPH_PATH.stat().st_mtime
    except OSError:
        return {"version": 0, "nodes": [], "difficulty_labels": dict(_DEFAULT_DIFFICULTY), "tag_mapping": {}}
    if _cache is not None and mtime == _cache_mtime:
        return _cache
    with _lock:
        if _cache is not None and mtime == _cache_mtime:
            return _cache
        try:
            data = json.loads(_GRAPH_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # 升级覆盖瞬间可能读到半文件：不要缓存失败结果，下次请求自动重试
            return {"version": 0, "nodes": [], "difficulty_labels": dict(_DEFAULT_DIFFICULTY), "tag_mapping": {}}
        if not isinstance(data, dict):
            return {"version": 0, "nodes": [], "difficulty_labels": dict(_DEFAULT_DIFFICULTY), "tag_mapping": {}}
        data.setdefault("nodes", [])
        labels = data.get("difficulty_labels")
        if not isinstance(labels, dict):
            data["difficulty_labels"] = dict(_DEFAULT_DIFFICULTY)
        else:
            for k, v in _DEFAULT_DIFFICULTY.items():
                labels.setdefault(k, v)
        _cache = data
        _cache_mtime = mtime
        return _cache


def difficulty_labels() -> dict:
    return load_knowledge_graph().get("difficulty_labels") or dict(_DEFAULT_DIFFICULTY)


def difficulty_info(difficulty) -> dict:
    try:
        d = int(difficulty)
    except (TypeError, ValueError):
        d = 1
    if d not in (1, 2, 3):
        d = 1
    info = dict(difficulty_labels().get(str(d)) or _DEFAULT_DIFFICULTY[str(d)])
    info["value"] = d
    return info


def graph_nodes() -> list[dict]:
    nodes = load_knowledge_graph().get("nodes") or []
    return [n for n in nodes if isinstance(n, dict) and n.get("id")]


def node_name_map() -> dict[str, str]:
    return {str(n["id"]): str(n.get("name") or n["id"]) for n in graph_nodes()}


def normalize_str_list(value) -> list[str]:
    """兼容旧数据：列表取非空字符串；单个字符串按逗号/空白拆分，避免被逐字符遍历。"""
    if isinstance(value, str):
        parts = [x.strip() for x in value.replace("，", ",").split(",")]
        out = []
        for p in parts:
            out.extend(x for x in p.split() if x)
        return [x for x in out if x]
    if isinstance(value, (list, tuple, set)):
        return [str(x).strip() for x in value if x is not None and str(x).strip()]
    return []


def graph_edges() -> list[dict]:
    edges = []
    for n in graph_nodes():
        for pre in normalize_str_list(n.get("prerequisites")):
            edges.append({"from": str(pre), "to": str(n["id"])})
    return edges


def graph_public() -> dict:
    g = load_knowledge_graph()
    return {
        "version": g.get("version", 0),
        "title": g.get("title", "Python 知识点图谱"),
        "description": g.get("description", ""),
        "updated": g.get("updated", ""),
        "difficulty_labels": difficulty_labels(),
        "nodes": [{
            "id": n.get("id"),
            "name": n.get("name") or n.get("id"),
            "category": n.get("category", ""),
            "difficulty": n.get("difficulty", 1),
            "description": n.get("description", ""),
            "prerequisites": normalize_str_list(n.get("prerequisites")),
        } for n in graph_nodes()],
        "edges": graph_edges(),
    }


def enrich_question(q: dict) -> dict:
    """在题目字典上补充难度/知识点展示字段（返回浅拷贝）。"""
    out = dict(q)
    diff = difficulty_info(q.get("difficulty", 1))
    pts = normalize_str_list(q.get("knowledge_points"))
    names = node_name_map()
    names_list = [names.get(p, p) for p in pts]
    out["difficulty"] = diff["value"]
    out["difficulty_label"] = diff["label"]
    out["difficulty_stars"] = diff["stars"]
    out["difficulty_color"] = diff["color"]
    out["knowledge_points"] = pts
    out["knowledge_names"] = names_list
    return out


def question_meta(q: dict) -> dict:
    """题目列表/进度接口使用的轻量元数据。"""
    e = enrich_question(q)
    return {
        "id": e.get("id", ""),
        "folder": e.get("folder", ""),
        "title": e.get("title", ""),
        "knowledge": e.get("knowledge", ""),
        "knowledge_points": e.get("knowledge_points", []),
        "knowledge_names": e.get("knowledge_names", []),
        "difficulty": e.get("difficulty", 1),
        "difficulty_label": e.get("difficulty_label", "基础"),
        "difficulty_stars": e.get("difficulty_stars", "★☆☆"),
        "difficulty_color": e.get("difficulty_color", "#16a34a"),
    }
