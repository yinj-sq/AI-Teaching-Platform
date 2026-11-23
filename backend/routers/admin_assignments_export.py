"""作业管理 - 优秀作业打包下载 / 评分结果导出（原 admin_assignments.py 拆分）。"""
import os
import zipfile
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response, FileResponse
from starlette.background import BackgroundTask
import tempfile

from database import get_db
from auth import get_current_admin
from services.excel_handler import _fmt_dt

from .admin_assignments_common import (
    _parse_object_id, _to_oid, _safe_name, _score_ge,
    _calc_max_score, _calc_excellent_threshold,
)

# 填空标记：空序号 → 展示名（与批改端 ai_rubric 的 label 一致）
BLANK_LABELS = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"]


def _blank_label(i: int) -> str:
    return BLANK_LABELS[i - 1] if 1 <= i <= 10 else str(i)


# 修复（P2）：评分结果导出评语单元格截断上限。AI 评语可达数万字符，万行导出
# 时整份 Excel 驻留内存（export_gradings 保持 bytes 返回契约，见该函数注释；
# 流式写磁盘方案已评估不可用：starlette 1.3.1 的 FileResponse 无 .body 属性，
# 直接改 FileResponse 会破坏依赖 resp.body 的测试与旧调用方）。故在既有
# MAX_EXPORT_ROWS=10000 行数上限之外，对评语单元格做长度截断——行数语义
# 不变，单格内容受限，内存占用从"无界"变为"行数 × 截断长度"有界。
_CELL_TEXT_MAX = 5000
_CELL_TRUNCATED_SUFFIX = "…(内容过长已截断)"


def _truncate_cell(v) -> str:
    s = str(v) if v is not None else ""
    if len(s) > _CELL_TEXT_MAX:
        return s[:_CELL_TEXT_MAX] + _CELL_TRUNCATED_SUFFIX
    return s


def _effective_threshold(assignment: dict, raw_pct=None, raw_score=None) -> float:
    """导出侧优秀阈值（按满分缩放后的实际分数阈值）。

    - raw_pct：人工指定的百分制比例（0~100，可选）——按满分缩放；
    - raw_score：人工指定的绝对分数（0~满分，可选）——直接作为阈值；
    - 两者都未指定时取作业配置的 excellent_threshold（按作业配置的模式
      percent/score 判定）。
    """
    max_score = _calc_max_score(assignment) or 100
    # 请求未携带参数时 FastAPI 默认值为 Query 对象（直接调用函数时也会出现），视为未提供
    if raw_score is not None and isinstance(raw_score, (int, float)):
        if not (0 <= raw_score <= max_score):
            raise HTTPException(400, f"指定分数必须在 0~{max_score} 之间")
        return float(raw_score)
    if raw_pct is not None and isinstance(raw_pct, (int, float)):
        if not (0 <= raw_pct <= 100):
            raise HTTPException(400, "优秀分数线（百分制）必须在 0~100 之间")
        return max_score * float(raw_pct) / 100.0
    return _calc_excellent_threshold(assignment, max_score)


router = APIRouter(prefix="/admin/assignments", tags=["admin-assignments"])


def _cleanup_tmp_file(path: str) -> None:
    """后台清理临时导出文件（响应发送完成后执行）。"""
    try:
        os.unlink(path)
    except OSError:
        pass


# 终审修复：原装饰器错挂在 _cleanup_tmp_file 上导致 /export-excellent 返回 422、
# export_excellent 从未注册（死代码），现移至正确函数
@router.get("/{aid}/export-excellent")
def export_excellent(aid: str, threshold: float | None = Query(None),
                     threshold_score: float | None = Query(None),
                     database=Depends(get_db), _=Depends(get_current_admin)):
    """打包下载优秀作业（评分 ≥ 优秀阈值 或标记为优秀）。

    threshold：人工指定的百分制优秀比例（0~100），缺省用作业配置。
    threshold_score：人工指定的绝对分数（0~满分），优先于 threshold。
    """
    aid_oid = _parse_object_id(aid, "assignment_id")
    m = database["assignments"].find_one({"_id": aid_oid})
    if not m:
        raise HTTPException(404, "作业不存在")
    # 修复：excellent_threshold 是百分制比例（默认 80%），须按满分缩放后再与分数比较——
    # 否则满分不足 100 的作业（如填空题按各空分值合计为 10 分）即使满分也不达标
    threshold = _effective_threshold(m, threshold, threshold_score)

    gradings = list(database["gradings"].find({"assignment_id": aid}))
    excellent_ids = set()
    for g in gradings:
        # 修复：重交后的旧批改（superseded）不参与优秀作业判定
        if g.get("superseded"):
            continue
        if g.get("is_excellent") or _score_ge(g.get("score", 0), threshold):
            excellent_ids.add(g["submission_id"])

    if not excellent_ids:
        raise HTTPException(404, "暂无优秀作业（满足评分阈值或标记为优秀的提交）")

    # 批量预加载（修复 N+1：原每份优秀作业 3 次 find_one）
    sub_oids = [oid for oid in (_to_oid(sid) for sid in excellent_ids) if oid is not None]
    # 修复（P2）：投影排除 files——files（学生代码/附件内容）可达 MB 级，
    # 优秀作业打包仅用 _id/student_id/class_id，投影加载避免全量拉回；
    # files 在循环内按需 find_one 补拉（下方懒加载）
    subs_map = {str(s["_id"]): s for s in database["submissions"].find(
        {"_id": {"$in": sub_oids}}, {"_id": 1, "student_id": 1, "class_id": 1})}
    _sids = [oid for oid in (_to_oid(s.get("student_id")) for s in subs_map.values()) if oid is not None]
    _students = {str(st["_id"]): st for st in database["students"].find({"_id": {"$in": _sids}})}
    _cids = [oid for oid in (_to_oid(s.get("class_id")) for s in subs_map.values()) if oid is not None]
    _classes = {str(c["_id"]): c for c in database["classes"].find({"_id": {"$in": _cids}})}

    count = 0
    # 审查 P2：原 io.BytesIO 全量驻留内存（数百份优秀作业可达数百 MB）；
    # 改磁盘临时文件 + FileResponse 流式回传（与 export-all 对齐）
    tmp = tempfile.NamedTemporaryFile(prefix="aitp_excellent_", suffix=".zip", delete=False)
    tmp_path = tmp.name
    zf = None
    try:
      zf = zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED)
      # 终审修复：zip 条目名去重集合——同班同名学生的条目互相覆盖会静默丢文件
      _used_entries: set[str] = set()
      for sid in excellent_ids:
          try:
              sub = subs_map.get(sid)
              if not sub:
                  continue
              # 查找学生姓名和班级名称，构建 "班级_姓名" 前缀
              stu_name = sub.get("student_id") or sid[:8]
              cls_name = ""
              try:
                  student_oid = _to_oid(sub.get("student_id"))
                  stu = _students.get(str(student_oid)) if student_oid else None
                  if stu:
                      stu_name = stu.get("name") or stu.get("student_id") or stu_name
                  class_oid = _to_oid(sub.get("class_id"))
                  cls = _classes.get(str(class_oid)) if class_oid else None
                  if cls:
                      cls_name = _safe_name(cls.get("class_name", ""))
              except Exception:
                  pass
              prefix = f"{cls_name}_{_safe_name(stu_name)}" if cls_name else _safe_name(stu_name)
              prefix = prefix.replace("/", "_").replace("\\", "_")
              files = sub.get("files", [])
              if not files:
                  # 修复（P2）：投影加载下 files 不在文档内——仅对实际入选的
                  # 优秀提交按需补拉全量（其余提交的代码不驻留内存）
                  full = database["submissions"].find_one({"_id": sub["_id"]})
                  files = (full or {}).get("files", [])
              if not files:
                  continue
              wrote_any = False
              for f in files:
                  content = f.get("content", "") if isinstance(f, dict) else ""
                  if not content:
                      continue
                  safe_fname = _safe_name(f.get('name', 'unknown'))
                  if len(files) > 1:
                      entry_name = f"{prefix}/{safe_fname}"
                  else:
                      name, ext = os.path.splitext(safe_fname)
                      entry_name = f"{prefix}_{name}{ext}"
                  # 终审修复：条目名冲突（同班同名学生/同名文件）时追加序号，
                  # 原实现 zipfile 静默覆盖导致导出丢失文件且无提示
                  if entry_name in _used_entries:
                      _entry_base, _entry_ext = os.path.splitext(entry_name)
                      _k = 2
                      while f"{_entry_base}_{_k}{_entry_ext}" in _used_entries:
                          _k += 1
                      entry_name = f"{_entry_base}_{_k}{_entry_ext}"
                  _used_entries.add(entry_name)
                  zf.writestr(entry_name, content)
                  wrote_any = True
              if wrote_any:
                  count += 1
          except Exception:
              continue
    except Exception as _e:
        # 写 zip 过程中的未预期错误：清理临时文件后按"无内容"处理
        if zf is not None:
            try:
                zf.close()
            except Exception:
                pass
        tmp.close()
        _cleanup_tmp_file(tmp_path)
        raise HTTPException(404, f"优秀作业打包失败：{type(_e).__name__}")

    zf.close()
    tmp.close()
    if count == 0:
        _cleanup_tmp_file(tmp_path)
        raise HTTPException(404, "优秀作业内容为空，无法导出")

    encoded_name = quote(f"excellent_{aid}.zip")
    return FileResponse(
        tmp_path, media_type="application/zip",
        background=BackgroundTask(_cleanup_tmp_file, tmp_path),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"})


@router.get("/{aid}/export-excellent-by-class")
def export_excellent_by_class(aid: str, class_id: str = "", threshold: float | None = Query(None),
                              threshold_score: float | None = Query(None),
                              database=Depends(get_db), _=Depends(get_current_admin)):
    """按班级打包下载优秀作业（评分 ≥ 优秀阈值 或标记为优秀）。

    threshold：人工指定的百分制优秀比例（0~100），缺省用作业配置。
    threshold_score：人工指定的绝对分数（0~满分），优先于 threshold。
    """
    if not class_id:
        raise HTTPException(400, "请提供班级 ID")

    aid_oid = _parse_object_id(aid, "assignment_id")
    m = database["assignments"].find_one({"_id": aid_oid})
    if not m:
        raise HTTPException(404, "作业不存在")
    # 修复：excellent_threshold 按满分缩放（与 export_excellent 一致），
    # 否则满分不足 100 的作业（如填空题）即使满分也不达标
    threshold = _effective_threshold(m, threshold, threshold_score)

    # 修复（P2）：投影排除 files（同 export_excellent）——按班级全量提交
    # 仅取 _id/student_id/class_id，files 循环内按需补拉
    subs = list(database["submissions"].find(
        {"assignment_id": aid, "class_id": class_id}, {"_id": 1, "student_id": 1, "class_id": 1}))
    # class_id 可能不是合法 ObjectId（如 "unknown"），查找班级失败时用回退名
    try:
        class_oid = _to_oid(class_id)
        class_obj = database["classes"].find_one({"_id": class_oid}) if class_oid else None
        class_name = class_obj["class_name"] if class_obj else class_id
    except Exception:
        class_name = class_id

    count = 0
    # 批量预加载（修复 N+1）
    _sub_ids = [str(s["_id"]) for s in subs]
    _gradings = {g["submission_id"]: g for g in database["gradings"].find(
        {"submission_id": {"$in": _sub_ids}, "superseded": {"$ne": True}})}
    _sids = [oid for oid in (_to_oid(s.get("student_id")) for s in subs) if oid is not None]
    _students = {str(st["_id"]): st for st in database["students"].find({"_id": {"$in": _sids}})}
    # 终审修复（P1-2）：BytesIO → 磁盘临时文件流式回传（与 export_excellent 对齐）
    tmp = tempfile.NamedTemporaryFile(prefix="aitp_excl_byclass_", suffix=".zip", delete=False)
    tmp_path = tmp.name
    zf = None
    try:
        zf = zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED)
        for sub in subs:
            try:
                grading = _gradings.get(str(sub["_id"]))
                if not grading:
                    continue
                if not (grading.get("is_excellent") or _score_ge(grading.get("score", 0), threshold)):
                    continue
                # 查找学生姓名，构建 "班级_姓名" 前缀
                stu_name = sub.get("student_id") or str(sub['_id'])[:8]
                try:
                    student_oid = _to_oid(sub.get("student_id"))
                    stu = _students.get(str(student_oid)) if student_oid else None
                    if stu:
                        stu_name = stu.get("name") or stu.get("student_id") or stu_name
                except Exception:
                    pass
                prefix = f"{_safe_name(class_name)}_{_safe_name(stu_name)}".replace("/", "_").replace("\\", "_")
                files = sub.get("files", [])
                if not files:
                    # 修复（P2）：投影加载下按需补拉全量（仅优秀提交命中）
                    full = database["submissions"].find_one({"_id": sub["_id"]})
                    files = (full or {}).get("files", [])
                if not files:
                    continue
                wrote_any = False
                for f in files:
                    content = f.get("content", "") if isinstance(f, dict) else ""
                    if not content:
                        continue
                    safe_fname = _safe_name(f.get('name', 'unknown'))
                    if len(files) > 1:
                        zf.writestr(f"{prefix}/{safe_fname}", content)
                    else:
                        name, ext = os.path.splitext(safe_fname)
                        zf.writestr(f"{prefix}_{name}{ext}", content)
                    wrote_any = True
                if wrote_any:
                    count += 1
            except Exception:
                continue
    except Exception as _e:
        if zf is not None:
            try:
                zf.close()
            except Exception:
                pass
        tmp.close()
        _cleanup_tmp_file(tmp_path)
        raise HTTPException(404, f"优秀作业打包失败：{type(_e).__name__}")

    zf.close()
    tmp.close()
    if count == 0:
        _cleanup_tmp_file(tmp_path)
        raise HTTPException(404, "该班级暂无优秀作业")

    encoded_name = quote(f"excellent_{class_name}_{aid}.zip")
    return FileResponse(
        tmp_path, media_type="application/zip",
        background=BackgroundTask(_cleanup_tmp_file, tmp_path),
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}"})


@router.get("/{aid}/export-gradings")
def export_gradings(aid: str, grading_type: str = "", class_id: str = "",
                    threshold: float | None = Query(None), threshold_score: float | None = Query(None),
                    database=Depends(get_db), _=Depends(get_current_admin)):
    """导出评分结果（支持按批改类型和班级筛选）。grading_type: manual/ai/auto/dual

    threshold：人工指定的百分制优秀比例（0~100），缺省用作业配置，影响"是否优秀"列。
    threshold_score：人工指定的绝对分数（0~满分），优先于 threshold。
    """
    from services.excel_handler import export_grading_results
    aid_oid = _parse_object_id(aid, "assignment_id")
    assignment = database["assignments"].find_one({"_id": aid_oid})
    if not assignment:
        raise HTTPException(404, "作业不存在")

    # 填空题：导出逐空明细列（空① 学生答案 ✓/✗ 得分）
    is_fill_blank = assignment.get("assignment_type") == "fill_blank"
    fill_blank_items = assignment.get("fill_blank_items") or []
    blank_columns = [f"空{_blank_label(i)}" for i in range(1, len(fill_blank_items) + 1)] if is_fill_blank else []
    # 优秀阈值：支持人工指定（百分制 0~100 或指定分数 0~满分），缺省用作业配置，影响"是否优秀"列
    excellent_threshold = _effective_threshold(assignment, threshold, threshold_score)

    match_filter = {"assignment_id": aid}
    if class_id:
        _parse_object_id(class_id, "class_id")
        match_filter["class_id"] = class_id

    # 终审修复（P2-4）：导出加行数上限——与用量导出一致（10000 行）。提交
    # 数无上限时 Excel 体积与内存失控，超限截断并附提示行；超大作业建议按
    # 班级分批导出（本接口已支持 class_id 参数）。
    MAX_EXPORT_ROWS = 10000
    total_subs = database["submissions"].count_documents(match_filter)
    # 终审十八批（P2）：投影排除 files/note——批改导出只用标量字段，
    # 原查询拉回学生代码全文（10000 行上限 × MB 级正文 = GB 级内存尖峰）
    subs = list(database["submissions"].find(match_filter, {"files": 0, "note": 0})
                .sort("class_id", 1).limit(MAX_EXPORT_ROWS))
    # 批量预加载（修复 N+1：原每份提交 3 次 find_one）
    _sub_ids = [str(s["_id"]) for s in subs]
    _gradings = {g["submission_id"]: g for g in database["gradings"].find({"submission_id": {"$in": _sub_ids}})}
    _sids = [oid for oid in (_to_oid(s.get("student_id")) for s in subs) if oid is not None]
    _students = {str(st["_id"]): st for st in database["students"].find({"_id": {"$in": _sids}})}
    _cids = [oid for oid in (_to_oid(s.get("class_id")) for s in subs) if oid is not None]
    _classes = {str(c["_id"]): c for c in database["classes"].find({"_id": {"$in": _cids}})}

    rows = []
    for sub in subs:
        grading = _gradings.get(str(sub["_id"]))
        # 修复：重交后的旧批改（superseded）不视为当前成绩
        if grading and grading.get("superseded"):
            grading = None
        student_oid = _to_oid(sub.get("student_id"))
        class_oid = _to_oid(sub.get("class_id"))
        student = _students.get(str(student_oid)) if student_oid else None
        class_obj = _classes.get(str(class_oid)) if class_oid else None

        has_human = grading and grading.get("graded_by") == "admin"
        has_ai = grading and (grading.get("ai_score") is not None)
        is_auto = grading and grading.get("graded_by") == "auto"

        if has_human and has_ai:
            gtype = "dual"
        elif has_human:
            gtype = "manual"
        elif is_auto:
            gtype = "auto"  # 填空题规则化自动批改
        elif has_ai:
            gtype = "ai"
        else:
            gtype = "ungraded"

        if grading_type and grading_type != gtype:
            continue

        row = {
            "class_name": class_obj.get("class_name", "") if class_obj else "",
            "student_id": student.get("student_id", "") if student else "",
            "student_name": student.get("name", "") if student else "",
            "score": grading.get("score", "") if grading else "",
            "ai_score": grading.get("ai_score", "") if grading else "",
            "grading_type": (u"人工批改" if gtype == "manual" else
                             (u"AI批改" if gtype == "ai" else
                              (u"自动批改" if gtype == "auto" else
                               (u"双评批改" if gtype == "dual" else u"未批改")))),
            # 修复（P2）：评语单元格截断（_truncate_cell）——防数万字符评语
            # 撑爆整份导出内存/体积（配合 MAX_EXPORT_ROWS=10000 行数上限）
            "comment": _truncate_cell(grading.get("comment", "")) if grading else "",
            "ai_comment": _truncate_cell(grading.get("ai_comment", "")) if grading else "",
            # 修复：excellent_threshold 按满分缩放（与批改端口径一致），支持人工指定
            "is_excellent": u"是" if (grading and (grading.get("is_excellent") or _score_ge(
                grading.get("score", 0), excellent_threshold))) else "",
            # 终审修复：graded_at 复用 _fmt_dt 类型保护——历史脏数据为字符串时
            # 原 .strftime 抛 AttributeError 导致整份导出 500
            "graded_at": _fmt_dt(grading.get("graded_at"), "%Y-%m-%d %H:%M") if grading and grading.get("graded_at") else "",
        }
        # 填空题：附逐空明细（学生答案 + 对错 + 得分），来自批改端 ai_rubric
        if is_fill_blank:
            rubric = (grading or {}).get("ai_rubric", {}) or {}
            for bi in range(1, len(fill_blank_items) + 1):
                b = rubric.get(f"blank_{bi}") or {}
                if not grading or not b:
                    row[f"blank_{bi}"] = u"—"
                    continue
                ans = b.get("student_answer") or u"未作答"
                mark = u"✓" if b.get("is_correct") else u"✗"
                row[f"blank_{bi}"] = f"{ans} {mark} ({b.get('score', 0)}/{b.get('max_score', 0)}分)"
        rows.append(row)

    # 截断提示行（与用量导出风格一致，放在"姓名"列直观可见）
    if total_subs > len(subs):
        rows.append({"student_name": f"（数据超过导出上限，仅导出前 {len(subs)} 行，共 {total_subs} 行，请按班级分批导出）"})

    title = assignment.get("title", "作业")
    class_name = ""
    if class_id:
        try:
            class_oid = _to_oid(class_id)
            co = database["classes"].find_one({"_id": class_oid}) if class_oid else None
            class_name = co.get("class_name", "") if co else ""
        except Exception:
            pass
    type_label = {"manual": u"人工批改", "ai": u"AI批改", "auto": u"自动批改", "dual": u"双评批改"}.get(grading_type, u"全部")

    excel_data, filename = export_grading_results(
        rows, title, class_name, type_label,
        extra_columns=blank_columns if is_fill_blank else None,
    )
    return Response(
        excel_data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    )
