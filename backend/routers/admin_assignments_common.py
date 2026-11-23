"""作业管理模块的共享辅助函数（由 admin_assignments_crud / grading / export 复用）。

从原 admin_assignments.py 中抽取，保持逻辑与行为完全一致。
"""
import logging
import time
from pathlib import Path

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException

from utils import (
    safe_name as _safe_name,
    safe_filename,
    make_signed_token,
)

logger = logging.getLogger("admin_assignments")

BASE = Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"
ATTACH_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "assignment_attachments"


def _coerce_safe_filename(filename: str, fallback: str = "file") -> str:
    """用于从历史数据/用户输入生成落盘文件名，避免路径穿越。"""
    try:
        return safe_filename(filename)
    except ValueError:
        cleaned = _safe_name(filename or fallback).strip(" ._") or fallback
        try:
            return safe_filename(cleaned)
        except ValueError:
            return fallback


def _safe_attachment_path(fid: str) -> Path:
    """解析附件 ID 到附件目录内。"""
    try:
        fpath = (ATTACH_DIR / fid).resolve()
    except (OSError, ValueError):
        raise HTTPException(400, "文件路径非法")
    attach_root = ATTACH_DIR.resolve()
    try:
        fpath.relative_to(attach_root)
    except ValueError:
        raise HTTPException(403, "路径越界")
    return fpath


def _make_attachment_token(fid: str, ts: int | None = None) -> str:
    ts = int(time.time()) if ts is None else int(ts)
    return make_signed_token("attach", {"f": fid, "t": ts})


def _parse_object_id(value: str, label: str = "id") -> ObjectId:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise HTTPException(400, f"Invalid {label}: {value}")


def _parse_class_id(class_id: str):
    """统一班级 ID 解析。"""
    if not class_id:
        return None
    return _parse_object_id(class_id, "class_id")


def _parse_object_id_list(values, label: str) -> list[ObjectId]:
    if values in (None, ""):
        return []
    if not isinstance(values, list):
        raise HTTPException(400, f"{label} 必须为列表")
    out = []
    for value in values:
        out.append(_parse_object_id(str(value), label))
    return out


def _to_oid(value):
    """将可能是 ObjectId/str 的输入安全转为 ObjectId。"""
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        return None


def _score_ge(score, threshold):
    """评分是否达到阈值（容错：None/非数字按未达标处理）。"""
    try:
        return float(score) >= float(threshold)
    except (TypeError, ValueError):
        return False


def _resolve_students(m: dict, database) -> list:
    """根据 target_class_ids / target_student_ids 解析学生列表（消除 N+1：批量预加载）。"""
    seen_ids: set = set()
    students: list = []
    if m.get("target_student_ids"):
        sids = []
        for sid in m["target_student_ids"]:
            oid = _to_oid(sid)
            if oid is not None:
                sids.append(oid)
        for s in database["students"].find({"_id": {"$in": sids}}):
            seen_ids.add(str(s["_id"]))
            students.append({"_id": str(s["_id"]), "name": s.get("name", ""), "student_id": s.get("student_id", "")})
    if m.get("target_class_ids"):
        cids = []
        for cid in m["target_class_ids"]:
            oid = _to_oid(cid)
            if oid is not None:
                cids.append(oid)
        for s in database["students"].find({"class_id": {"$in": cids}}):
            sid = str(s["_id"])
            if sid not in seen_ids:
                seen_ids.add(sid)
                students.append({"_id": sid, "name": s.get("name", ""), "student_id": s.get("student_id", "")})
    return students


def _submission_unchanged(database, sub_id: str, expected_submit_count: int | None) -> bool:
    """提交内容是否与评分开始时的快照一致（未被学生重交）。

    批量任务评分期间学生重交会使 submit_count 变化——写库前校验不一致则跳过，
    防止旧成绩覆盖新提交并错误清除 superseded 标记（重交竞态修复）。
    expected_submit_count 为 None（单评）时恒视为未变化。
    """
    if expected_submit_count is None:
        return True
    try:
        cur = database["submissions"].find_one({"_id": ObjectId(sub_id)}, {"submit_count": 1})
        return bool(cur) and cur.get("submit_count", 1) == expected_submit_count
    except Exception:
        return True  # 查询失败保守放行（评分结果仍可写入）


def _calc_excellent_threshold(assignment: dict, max_score: float) -> float:
    """计算优秀判定阈值（按满分缩放后的实际分数阈值）。

    支持两种模式（excellent_threshold_mode）：
    - "percent"（默认）：excellent_threshold 为百分制比例（默认 80%），
      按满分缩放——满分 50 的作业按 50×80%=40 判定优秀；
    - "score"：excellent_threshold 直接为指定分数（不缩放），
      裁剪到 0~满分 之间。
    """
    excellent_threshold = assignment.get("excellent_threshold", 80)
    mode = assignment.get("excellent_threshold_mode", "percent")
    if mode == "score":
        try:
            _score = float(excellent_threshold)
        except (TypeError, ValueError):
            _score = 0
        return min(max(_score, 0.0), float(max_score))
    try:
        _ratio = min(max(float(excellent_threshold) / 100.0, 0.0), 1.0)
    except (TypeError, ValueError):
        _ratio = 0.8
    return max_score * _ratio


def _calc_max_score(m: dict):
    """计算作业满分（供批改面板/AI 评分/优秀阈值使用）。

    - 填空题：各空分值合计（预设 max_score 不适用于填空，以各空为准）
    - 主观题：显式配置的 max_score（预设满分）优先，否则 100
    无法计算时返回 None（前端兜底 100）。
    """
    if m.get("assignment_type") == "fill_blank":
        # 终审修复（P2）：逐项解析兜底——score 为非数字串时跳过该项而非抛
        # ValueError（int("abc") 会让该作业所有列表/统计/导出接口 500）；
        # 用 float 而非 int：批改侧按 float 计分（2.5 分空不被截断成 2）
        total = 0.0
        for it in (m.get("fill_blank_items") or []):
            try:
                total += float(it.get("score", 0) or 0)
            except (TypeError, ValueError):
                continue
        return total if total > 0 else None
    explicit = m.get("max_score")
    if explicit is not None:
        try:
            explicit = float(explicit)
            if explicit > 0:
                return explicit
        except (TypeError, ValueError):
            pass
    return 100


def _out(m: dict) -> dict:
    return {
        "id": str(m.get("_id", "")),
        "title": m.get("title", ""),
        "description": m.get("description", ""),
        "due_date": m.get("due_date", ""),
        "target_class_ids": [str(c) for c in m.get("target_class_ids", []) or []],
        "target_student_ids": [str(s) for s in m.get("target_student_ids", []) or []],
        "template_files": m.get("template_files", []),
        "attachments": m.get("attachments", []),
        "reference_solution": m.get("reference_solution", ""),
        "excellent_threshold": m.get("excellent_threshold", 80),
        "excellent_threshold_mode": m.get("excellent_threshold_mode", "percent"),
        "status": m.get("status", "draft"),
        "created_at": m.get("created_at"),
        # 修复：原 _out 缺这两个字段，编辑填空题作业时类型被回退为主观题、
        # 填空答案配置丢失，保存后作业被永久改写（契约审计 F1）
        "assignment_type": m.get("assignment_type", "programming"),
        "fill_blank_items": m.get("fill_blank_items", []),
        # 修复：批改面板满分（前端原从后端不存在的 prompt_config 推导，恒为 100，F4）
        "max_score": _calc_max_score(m),
    }


def _out_grading(g: dict) -> dict:
    return {
        "score": g.get("score", 0),
        "rubric": g.get("rubric", {}),
        "comment": g.get("comment", ""),
        "is_ai_assisted": g.get("is_ai_assisted", False),
        "is_excellent": g.get("is_excellent", False),
        "graded_by": g.get("graded_by", ""),
        "graded_at": g.get("graded_at"),
        # AI 双评字段
        "ai_score": g.get("ai_score"),
        "ai_comment": g.get("ai_comment", ""),
        "ai_rubric": g.get("ai_rubric", {}),
        "ai_suggestions": g.get("ai_suggestions", []),
        "ai_graded_at": g.get("ai_graded_at"),
        # 修复：重交后旧批改标记 superseded，教师端列表据此提示"已重交，待重新批改"
        "superseded": g.get("superseded", False),
    }


# 保留原有符号名，避免迁移后引用点破裂（如 `quote` 在附件 URL 构造中使用）
__all__ = [
    "logger", "BASE", "ATTACH_DIR",
    "_coerce_safe_filename", "_safe_attachment_path", "_make_attachment_token",
    "_parse_object_id", "_parse_class_id", "_parse_object_id_list",
    "_to_oid", "_score_ge", "_resolve_students", "_out", "_out_grading",
    "_submission_unchanged", "_calc_excellent_threshold",
]
