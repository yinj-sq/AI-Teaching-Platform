"""教师网盘管理：配额、权限、清理、文件管理、学生独立设置、下发文件。"""
import asyncio
import contextlib
import logging
import os, shutil, time, zipfile
from pathlib import Path

logger = logging.getLogger(__name__)
from fastapi import Query
from fastapi.responses import FileResponse
from bson import ObjectId
from pymongo import ReturnDocument
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Request
from database import get_db
from auth import get_current_admin
from utils import make_signed_token, preview_security_headers, safe_preview_media_type
from utils import rmtree_force as _rmtree_force

import urllib.parse
from utils import safe_name as _safe_name, safe_filename

router = APIRouter(prefix="/admin/workspace", tags=["admin-workspace"])


# 请求体大小上限依赖（P3）：本文件多个 body: dict 端点原无大小限制（超大
# JSON 可打挂 worker）。以依赖方式挂载（参考 student_notebook._limit_body），
# 不改动端点签名；2MB 上限与 proxy_common 默认一致。
async def _limit_body(request: Request):
    from .proxy_common import _read_body_limited
    await _read_body_limited(request, 2 * 1024 * 1024)


BASE = Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"
SETTINGS_COLL = "workspace_settings"
STUDENT_SETTINGS_COLL = "workspace_student_settings"
TEACHER_DIR = BASE / "admin"


def _require_bool(value, field: str) -> bool:
    if not isinstance(value, bool):
        raise HTTPException(400, f"{field} 必须为布尔值")
    return value


def _require_number(value, field: str, min_value: float, max_value: float) -> float:
    if isinstance(value, bool):
        raise HTTPException(400, f"{field} 必须为数字")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{field} 必须为数字")
    if num < min_value or num > max_value:
        raise HTTPException(400, f"{field} 必须在 {min_value:g} 到 {max_value:g} 之间")
    return int(num) if num.is_integer() else num


def _require_student_ids(student_ids) -> list[str]:
    if not isinstance(student_ids, list) or not student_ids:
        raise HTTPException(400, "请提供学生 ID 列表")
    # V5.0（P2-5）：批量删除/批量设置上限——级联清理（rmtree）无上限可长时间阻塞
    if len(student_ids) > 1000:
        raise HTTPException(400, "单次最多操作 1000 名学生")
    parsed: list[str] = []
    for sid in student_ids:
        sid = str(sid)
        if not ObjectId.is_valid(sid):
            raise HTTPException(400, f"非法的学生 ID: {sid}")
        parsed.append(sid)
    return parsed


def _to_object_id(value):
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except Exception:
        return None


def _get_settings(database):
    # 用原子 upsert，避免并发请求同时 insert 同一个 _id 导致 DuplicateKeyError
    return database[SETTINGS_COLL].find_one_and_update(
        {"_id": "global"},
        {"$setOnInsert": {
            "enabled": True, "default_quota_mb": 50,
            "upload_enabled": True, "auto_cleanup_days": 30,
            # 终审修复（P1）：周期自动清理默认关闭——此前默认开启且删除范围覆盖
            # 学生网盘全部非"作业"文件（30 天未触碰即删，含学生自建项目/笔记），
            # 属静默数据破坏风险。现需教师显式开启（auto_cleanup_enabled=True）后
            # 周期任务才会执行；手动"清理/预览清理"按钮不受开关限制（显式行为）。
            "auto_cleanup_enabled": False,
        }},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


def _get_student_setting(database, student_id: str) -> dict:
    """获取学生个人设置，无则返回全局默认。"""
    s = database[STUDENT_SETTINGS_COLL].find_one({"student_id": student_id})
    if s:
        return {
            "enabled": s.get("enabled", True),
            "upload_enabled": s.get("upload_enabled", True),
            "quota_mb": s.get("quota_mb"),
        }
    return {"enabled": None, "upload_enabled": None, "quota_mb": None}


def _effective_setting(database, student_id: str, key: str, default_val):
    """获取学生有效设置（个人优先，否则全局默认）。"""
    ps = database[STUDENT_SETTINGS_COLL].find_one({"student_id": student_id})
    if ps and key in ps and ps[key] is not None:
        return ps[key]
    gs = _get_settings(database)
    return gs.get(key, default_val)


@router.get("/settings")
def get_settings(database=Depends(get_db), _=Depends(get_current_admin)):
    return _get_settings(database)


@router.put("/settings")
def update_settings(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    upd = {}
    if "enabled" in body:
        upd["enabled"] = _require_bool(body["enabled"], "enabled")
    if "upload_enabled" in body:
        upd["upload_enabled"] = _require_bool(body["upload_enabled"], "upload_enabled")
    if "default_quota_mb" in body:
        upd["default_quota_mb"] = _require_number(body["default_quota_mb"], "default_quota_mb", 0, 10000)
    if "auto_cleanup_days" in body:
        # 终审修复（V4.4.7）：下限从 1 天提高到 7 天——1 天的周期清理会误删
        # 学生隔天未触碰的自建文件（写入端校验；历史遗留旧值由 _run_cleanup 钳制）
        upd["auto_cleanup_days"] = _require_number(body["auto_cleanup_days"], "auto_cleanup_days", 7, 3650)
    if "auto_cleanup_enabled" in body:
        upd["auto_cleanup_enabled"] = _require_bool(body["auto_cleanup_enabled"], "auto_cleanup_enabled")
    if upd:
        defaults = {
            "enabled": True,
            "default_quota_mb": 50,
            "upload_enabled": True,
            "auto_cleanup_days": 30,
            "auto_cleanup_enabled": False,
        }
        update_doc = {"$set": upd}
        set_on_insert = {k: v for k, v in defaults.items() if k not in upd}
        if set_on_insert:
            update_doc["$setOnInsert"] = set_on_insert
        database[SETTINGS_COLL].update_one(
            {"_id": "global"},
            update_doc,
            upsert=True,
        )
    return {"ok": True}


# ── 用量扫描缓存 ──
# 性能优化：列表接口对每学生递归扫描整个网盘目录（磁盘 I/O 密集），
# 学生/文件多时单请求可达数秒~数十秒（前端表现为"加载中"卡住）。
# 采用"按学生粒度"缓存（20 秒 TTL）：只扫描本页缺失缓存的学生——
# 首屏 65 人只扫 65 个目录秒开；翻页时已缓存学生秒回，新页学生首次扫描后也进缓存。
# 注意：单学生详情接口（get_student_workspace）保持实时不受影响；
# 管理员刚修改文件后，列表用量最多滞后 20 秒刷新。
from cache import TTLCache as _TTLCache
_usage_cache = _TTLCache(ttl=20, name="ws_usage")  # key: "s:{student_id}" → used_bytes


def _invalidate_ws_cache(student_id: str) -> None:
    """管理员侧写操作后同步失效学生网盘用量缓存（终审十八批补充）。

    student_workspace 的 5s _dir_size 缓存由学生自身写操作失效；管理员
    删除/下发/清理不经过学生路径，需在此显式失效，保证详情页"实时"承诺。
    """
    try:
        from routers.student_workspace import _invalidate_dir_size
        _invalidate_dir_size(student_id)
    except Exception:
        pass


def _get_usage_map(student_ids: list) -> dict:
    """获取指定学生（当前页）的网盘用量，按学生粒度缓存，只扫描缺失项。"""
    result = {}
    need = []
    for sid in student_ids:
        v = _usage_cache.get(f"s:{sid}")
        if v is None:
            need.append(sid)
        else:
            result[sid] = v
    for sid in need:
        ws = BASE / sid
        used = _dir_size(ws) if ws.exists() else 0
        _usage_cache.set(f"s:{sid}", used)
        result[sid] = used
    return result


@router.get("/students")
def list_students_with_quota(
    class_id: str = "",
    # MED-4 修复：page_size 加上限校验
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(500, ge=1, le=2000, description="每页条数（最大 2000）"),
    database=Depends(get_db), _=Depends(get_current_admin),
):
    """列出所有学生及其网盘用量（支持按班级筛选和分页），含个人设置。"""
    q = {}
    if class_id:
        try:
            q["class_id"] = ObjectId(class_id)
        except Exception:
            raise HTTPException(400, f"无效的班级 ID: {class_id}")
    total = database["students"].count_documents(q)
    # V4.4.6（轻微项）：按 student_id 排序保证分页稳定（此前无 sort，插入序
    # 会导致翻页重复/漏行）；原页内 result.sort(used_bytes) 为误导性全局排序，
    # 已移除（见下方注释）
    students = list(database["students"].find(q).sort("student_id", 1)
                    .skip((page - 1) * page_size).limit(page_size))
    settings = _get_settings(database)

    # 批量预加载班级和学生设置，消除 N+1
    raw_class_ids = [s.get("class_id") for s in students if s.get("class_id")]
    class_map = {}
    if raw_class_ids:
        class_oids = [oid for oid in (_to_object_id(cid) for cid in raw_class_ids) if oid is not None]
        for c in database["classes"].find({"_id": {"$in": class_oids}}):
            class_map[str(c["_id"])] = c.get("class_name", "")

    student_ids = [str(s["_id"]) for s in students]
    ws_settings_map = {}
    for ws in database["workspace_student_settings"].find({"student_id": {"$in": student_ids}}):
        ws_settings_map[ws["student_id"]] = ws

    # 用量按学生粒度缓存读取（只扫描本页缺失缓存的学生，首屏秒开）
    usage_map = _get_usage_map(student_ids)

    result = []
    for s in students:
        sid = str(s["_id"])
        used = usage_map.get(sid, 0)
        ps = ws_settings_map.get(sid, {})
        eff_enabled = ps.get("enabled") if ps.get("enabled") is not None else settings.get("enabled", True)
        eff_upload = ps.get("upload_enabled") if ps.get("upload_enabled") is not None else settings.get("upload_enabled", True)
        eff_quota = ps.get("quota_mb") if ps.get("quota_mb") is not None else settings.get("default_quota_mb", 50)
        result.append({
            "student_id": sid,
            "name": s.get("name", ""), "student_no": s.get("student_id", ""),
            "class_id": str(s.get("class_id", "")),
            "class_name": class_map.get(str(s.get("class_id")), ""),
            "is_active": s.get("is_active", True),
            "ws_enabled": eff_enabled,
            "ws_upload_enabled": eff_upload,
            "ws_quota_mb": eff_quota,
            "used_bytes": used, "used_mb": round(used / (1024*1024), 2),
            "usage_pct": round(used / (eff_quota*1024*1024)*100, 1) if eff_quota > 0 else 0,
            "has_personal": ps.get("enabled") is not None,
        })
    # V4.4.6（轻微项）：移除页内 used_bytes 排序——原实现"分页后排序"只对
    # 当前页生效，跨页顺序不一致、误导用户以为全局按用量排序。如需按用量
    # 排序应由前端发起（排序下推数据库），页内排序不再伪装全局语义。
    return {"items": result, "total": total, "page": page, "page_size": page_size}


@router.get("/students/{student_id}")
def get_student_workspace(student_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    # 路径穿越防护：student_id 必须为合法的 24 位 hex ObjectId
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    ws = (BASE / student_id).resolve()
    try:
        ws.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    if not ws.exists():
        return {"student_id": student_id, "files": [], "used_mb": 0}
    return {
        "student_id": student_id,
        "files": _tree(ws, ws),
        "used_mb": round(_dir_size(ws) / (1024*1024), 2),
    }


@router.post("/batch-toggle", dependencies=[Depends(_limit_body)])
def batch_toggle(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量设置学生网盘开关/上传权限/配额。"""
    student_ids = _require_student_ids(body.get("student_ids", []))
    upd = {}
    if "enabled" in body:
        upd["enabled"] = _require_bool(body["enabled"], "enabled")
    if "upload_enabled" in body:
        upd["upload_enabled"] = _require_bool(body["upload_enabled"], "upload_enabled")
    if "quota_mb" in body:
        upd["quota_mb"] = _require_number(body["quota_mb"], "quota_mb", 0, 10000)
    if not upd:
        raise HTTPException(400, "请提供要更新的网盘设置")
    toggled = 0
    for sid in student_ids:
        database[STUDENT_SETTINGS_COLL].update_one(
            {"student_id": sid}, {"$set": upd}, upsert=True
        )
        toggled += 1
    return {"toggled": toggled, "total": len(student_ids)}


@router.post("/batch-reset", dependencies=[Depends(_limit_body)])
def batch_reset(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量重置学生个人设置（恢复使用全局默认）。"""
    student_ids = _require_student_ids(body.get("student_ids", []))
    removed = 0
    for sid in student_ids:
        result = database[STUDENT_SETTINGS_COLL].delete_one({"student_id": sid})
        if result.deleted_count > 0:
            removed += 1
    return {"removed": removed, "total": len(student_ids)}


@router.post("/batch-delete", dependencies=[Depends(_limit_body)])
def batch_delete_student_workspaces(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除学生网盘数据。

    ⚠️ 路径穿越防护：student_id 必须为合法 MongoDB ObjectId（24 位 hex），
    防止通过 ../ 等特殊字符逃逸 workspaces 根目录。
    """
    student_ids = _require_student_ids(body.get("student_ids", []))

    deleted = 0
    for sid in student_ids:
        ws = (BASE / sid).resolve()
        # 二次确认：解析后的路径必须在 BASE 下
        try:
            ws.relative_to(BASE.resolve())
        except ValueError:
            raise HTTPException(403, f"路径穿越拒绝: {sid}")
        if ws.exists():
            _rmtree_force(ws)
            deleted += 1
    return {"deleted": deleted, "total": len(student_ids)}


# AI 生成媒体专用的子目录（与 proxy.py 中 _save_to_student_workspace 使用的 subdir 一致）
_GENERATED_MEDIA_SUBDIRS = ["generated_images", "generated_audio"]


def _cleanup_media_files(ws_path: Path, dry_run: bool) -> dict:
    """清理学生网盘中 AI 自动生成的图像和音频文件。

    仅清理 generated_images/ 和 generated_audio/ 两个子目录中的文件，
    不触碰学生自行上传到其它目录的文件。
    """
    cleaned = []
    total_size = 0
    if ws_path.exists():
        for subdir in _GENERATED_MEDIA_SUBDIRS:
            target_dir = ws_path / subdir
            if not target_dir.is_dir():
                continue
            for f in target_dir.iterdir():
                if not f.is_file():
                    continue
                try:
                    total_size += f.stat().st_size
                    cleaned.append(str(f.relative_to(ws_path)))
                    if not dry_run:
                        f.unlink()
                except OSError:
                    pass
    return {
        "files_count": len(cleaned),
        "total_size_mb": round(total_size / (1024 * 1024), 2),
        "files": cleaned[:200],
    }


@router.post("/students/{student_id}/cleanup-media")
def cleanup_student_media(student_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """删除指定学生网盘中的图像和音频文件（AI 生成的文件）。"""
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    ws = (BASE / student_id).resolve()
    try:
        ws.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    if not ws.exists():
        return {"student_id": student_id, "files_count": 0, "total_size_mb": 0, "files": []}
    result = _cleanup_media_files(ws, dry_run=False)
    _invalidate_ws_cache(student_id)  # 终审十八批：清理后详情页用量即时生效
    result["student_id"] = student_id
    return result


@router.post("/students/{student_id}/cleanup-media/preview")
def preview_student_media(student_id: str, database=Depends(get_db), _=Depends(get_current_admin)):
    """预览学生网盘中将被清理的图像和音频文件（不实际删除）。"""
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    ws = (BASE / student_id).resolve()
    try:
        ws.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    if not ws.exists():
        return {"student_id": student_id, "files_count": 0, "total_size_mb": 0, "files": []}
    result = _cleanup_media_files(ws, dry_run=True)
    result["student_id"] = student_id
    return result


@router.get("/students/{student_id}/raw")
def download_student_file(student_id: str, path: str = Query(...), _=Depends(get_current_admin)):
    """管理员下载学生网盘中的文件（预览/查看）。"""
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    # 路径穿越防护
    ws_base = (BASE / student_id).resolve()
    try:
        ws_base.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    target = (ws_base / path).resolve()
    try:
        target.relative_to(ws_base)
    except ValueError:
        raise HTTPException(403, "路径非法")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(
        str(target),
        media_type=safe_preview_media_type(target.name),
        headers=preview_security_headers(target.name),
    )


@router.post("/students/{student_id}/download-zip", dependencies=[Depends(_limit_body)])
def download_student_zip(student_id: str, body: dict, _=Depends(get_current_admin)):
    """将学生网盘中选定的文件/文件夹打包为 zip 下载（管理员专用）。

    body: { paths: ["a.py", "下发文件/课件", ...] }
    - 支持文件与文件夹混选；文件夹会递归打包，zip 内保留相对网盘根的目录结构。
    - 路径穿越防护：每个 path 解析后必须仍位于该学生网盘目录内。
    """
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    ws_base = (BASE / student_id).resolve()
    try:
        ws_base.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    if not ws_base.exists():
        raise HTTPException(404, "网盘不存在")

    paths = body.get("paths", [])
    if not isinstance(paths, list) or not paths:
        raise HTTPException(400, "请选择要下载的文件或文件夹")

    # 先收集所有待打包文件（去重），再写入 zip。arcname 为相对网盘根的 posix 路径。
    files_to_add: dict[str, Path] = {}
    for rel in paths:
        rel = str(rel)
        target = (ws_base / rel).resolve()
        try:
            target.relative_to(ws_base)
        except ValueError:
            raise HTTPException(403, f"路径非法: {rel}")
        if not target.exists():
            continue
        if target.is_file():
            files_to_add[target.relative_to(ws_base).as_posix()] = target
        elif target.is_dir():
            for f in target.rglob("*"):
                if f.is_file():
                    files_to_add[f.relative_to(ws_base).as_posix()] = f

    if not files_to_add:
        raise HTTPException(404, "所选内容为空，无可下载的文件")

    # 终审修复（P1-2）：导出流式化 + 总量上限——此前 BytesIO 全量驻留内存
    # （双份拷贝），学生配额可配到 10000MB，管理员点"打包下载"即可使后端
    # 内存耗尽。现改为：先统计总字节（超 500MB 拒绝提示分批），zip 写入
    # 磁盘临时文件后经 FileResponse 流式回传，响应完成后删除临时文件。
    MAX_ZIP_BYTES = 500 * 1024 * 1024  # 500MB 上限
    total_bytes = 0
    for fpath in files_to_add.values():
        try:
            total_bytes += fpath.stat().st_size
        except OSError:
            pass
        if total_bytes > MAX_ZIP_BYTES:
            raise HTTPException(400, "所选文件总量超过 500MB，请缩小选择范围后分批下载")

    import tempfile
    from starlette.background import BackgroundTask
    tmp = tempfile.NamedTemporaryFile(prefix="ws_zip_", suffix=".zip", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    written = 0
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for arcname, fpath in files_to_add.items():
                try:
                    zf.write(fpath, arcname=arcname)
                    written += 1
                except OSError:
                    pass  # 单个文件读取失败时跳过，不中断整包
        # 修复：所有文件读取失败时返回空 zip（22 字节）导致浏览器下载"无内容"文件——
        # 显式报错而非静默返回空包
        if written == 0:
            raise HTTPException(404, "所选文件均无法读取（可能已被移动或占用），请刷新后重试")
        # 文件名前缀由前端按「学号_姓名_」拼接，这里给一个安全的默认名兜底
        return FileResponse(
            str(tmp_path), media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="workspace.zip"',
                     "X-Zip-File-Count": str(written)},
            background=BackgroundTask(lambda: tmp_path.unlink(missing_ok=True)),
        )
    except Exception:
        tmp_path.unlink(missing_ok=True)  # 打包失败/HTTPException 时清理临时文件
        raise


@router.delete("/students/{student_id}/files", dependencies=[Depends(_limit_body)])
def delete_student_files(student_id: str, body: dict, _=Depends(get_current_admin)):
    """管理员删除学生网盘中的指定文件/文件夹（勾选删除）。

    与"清理媒体文件"（批量清理 generated_images/ generated_audio/ 目录）不同，
    本端点删除勾选的具体路径，支持文件与文件夹混选、递归删除目录。
    路径穿越防护：每个 path 解析后必须仍位于该学生网盘目录内。
    """
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    ws_base = (BASE / student_id).resolve()
    try:
        ws_base.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    if not ws_base.exists():
        raise HTTPException(404, "网盘不存在")

    paths = body.get("paths", []) if isinstance(body, dict) else None
    if not isinstance(paths, list) or not paths:
        raise HTTPException(400, "请选择要删除的文件或文件夹")

    deleted_files = 0
    deleted_dirs = 0
    skipped = []
    for rel in paths:
        rel = str(rel)
        target = (ws_base / rel).resolve()
        try:
            target.relative_to(ws_base)
        except ValueError:
            skipped.append(rel)
            continue
        if not target.exists():
            skipped.append(rel)
            continue
        try:
            if target.is_file():
                target.unlink()
                deleted_files += 1
            elif target.is_dir():
                n = sum(1 for f in target.rglob("*") if f.is_file())
                _rmtree_force(target)
                deleted_dirs += 1
                deleted_files += n
        except OSError as e:
            logger.warning("删除学生网盘文件失败: %s - %s", rel, e)
            skipped.append(rel)

    if deleted_files == 0 and deleted_dirs == 0:
        raise HTTPException(404, "所选内容不存在或无法删除")
    _invalidate_ws_cache(student_id)  # 终审十八批：删除后详情页用量即时生效
    return {"ok": True, "deleted_files": deleted_files, "deleted_dirs": deleted_dirs,
            "skipped": skipped}


@router.get("/students/{student_id}/preview-url")
def admin_preview_url(student_id: str, path: str = Query(...), _=Depends(get_current_admin)):
    """获取学生网盘文件的 JitViewer 预览 URL（管理员专用）。"""
    if len(student_id) != 24 or not all(c in '0123456789abcdefABCDEF' for c in student_id):
        raise HTTPException(400, "非法的学生 ID")
    ws_base = (BASE / student_id).resolve()
    try:
        ws_base.relative_to(BASE.resolve())
    except ValueError:
        raise HTTPException(403, "路径穿越拒绝")
    target = (ws_base / path).resolve()
    try:
        target.relative_to(ws_base)
    except ValueError:
        raise HTTPException(403, "路径非法")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "文件不存在")

    import time
    from config import settings
    token = make_signed_token("raw", {"s": student_id, "fp": path, "t": int(time.time())})
    base = (settings.PUBLIC_BASE_URL or "").rstrip("/")
    raw_url = f"{base}/student/workspace/raw?token={token}&fp={urllib.parse.quote(path, safe='/')}&fullfilename={urllib.parse.quote(target.name)}"
    return {"url": raw_url, "mode": "jit-viewer", "filename": target.name}


@router.post("/batch-cleanup-media")
def batch_cleanup_student_media(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """批量删除多个学生网盘中的图像和音频文件。"""
    student_ids = _require_student_ids(body.get("student_ids", []))
    total_files = 0
    total_mb = 0.0
    results = []
    for sid in student_ids:
        if len(sid) != 24 or not all(c in '0123456789abcdefABCDEF' for c in sid):
            continue
        ws = (BASE / sid).resolve()
        try:
            ws.relative_to(BASE.resolve())
        except ValueError:
            continue
        if not ws.exists():
            continue
        r = _cleanup_media_files(ws, dry_run=False)
        if r["files_count"] > 0:
            total_files += r["files_count"]
            total_mb += r["total_size_mb"]
            results.append({"student_id": sid, "files_count": r["files_count"], "total_size_mb": r["total_size_mb"]})
    return {"deleted_files": total_files, "total_size_mb": round(total_mb, 2), "students_affected": len(results), "details": results}


@router.post("/cleanup")
def manual_cleanup(database=Depends(get_db), _=Depends(get_current_admin)):
    """手动清理：仅清理各学生网盘 AI 生成的媒体文件（generated_images/、
    generated_audio/ 两个子目录），与 /students/{id}/cleanup-media 口径一致。

    终审修复（V4.4.7）：原实现复用 _run_cleanup 全盘删除（删除所有超期文件，
    仅排除作业/admin 目录）且不受 auto_cleanup_enabled 开关限制——教师点击
    一次"清理"即连带删除学生自建项目/笔记等非媒体文件。手动端点只清理
    生成媒体；周期任务仍走 _run_cleanup 全盘逻辑（受开关与天数约束）。
    """
    return _run_media_cleanup(database, dry_run=False)


@router.post("/cleanup/preview")
def preview_cleanup(database=Depends(get_db), _=Depends(get_current_admin)):
    """手动清理预览：与 /cleanup 一致，仅预览生成媒体文件（不实际删除）。"""
    return _run_media_cleanup(database, dry_run=True)


def _run_cleanup(database, dry_run: bool) -> dict:
    settings = _get_settings(database)
    # 终审修复（V4.4.7）：auto_cleanup_days 下限由 1 天提高到 7 天——1 天的
    # 周期清理会误删学生隔天未触碰的自建文件；历史遗留的 1~6 天旧配置在此
    # 钳制到 7 天（max），写入端校验见 update_settings（min=7）
    days = max(7, _require_number(settings.get("auto_cleanup_days", 30), "auto_cleanup_days", 1, 3650))
    cutoff = time.time() - days * 86400
    cleaned = []; total_size = 0
    if BASE.exists():
        for student_dir in BASE.iterdir():
            if not student_dir.is_dir(): continue
            # 修复：跳过教师目录 admin/（教师下发的资源库文件不应被自动清理删除）
            if student_dir.name == "admin":
                continue
            for root, dirs, files in os.walk(student_dir):
                # 修复：跳过"作业"目录——作业文件（含教师下发模板与学生提交）
                # 是教学记录，清理生成媒体时不得删除；dirs 原地修改使 os.walk 不进入
                dirs[:] = [d for d in dirs if d != "作业"]
                for f in files:
                    fp = Path(root) / f
                    try:
                        if fp.stat().st_mtime < cutoff:
                            total_size += fp.stat().st_size
                            cleaned.append(str(fp.relative_to(BASE)))
                            if not dry_run: fp.unlink()
                    except OSError: pass
    # 终审修复（P1）：删除前记录受影响学生与文件清单日志——此前静默删除，
    # 误删后无法追溯；每次清理无论 dry_run 都输出受影响学生分布与总量
    if cleaned:
        by_student: dict[str, int] = {}
        for rel in cleaned:
            by_student[rel.split(os.sep)[0]] = by_student.get(rel.split(os.sep)[0], 0) + 1
        action = "预览（未删除）" if dry_run else "已删除"
        logger.info("网盘清理%s：%d 天前文件 %d 个（%.2f MB），按学生分布 %s",
                    action, days, len(cleaned), total_size / (1024 * 1024),
                    dict(sorted(by_student.items(), key=lambda kv: -kv[1])[:20]))
        if not dry_run:
            logger.info("网盘清理已删除文件清单（前 200 个）：%s", cleaned[:200])
    return {
        "dry_run": dry_run, "files_count": len(cleaned),
        "total_size_mb": round(total_size/(1024*1024), 2), "files": cleaned[:200],
    }


def _run_media_cleanup(database, dry_run: bool) -> dict:
    """手动清理各学生网盘中 AI 生成的媒体文件（仅 generated_images/ 与
    generated_audio/ 两个子目录，与 _cleanup_media_files /students/{id}/
    cleanup-media 口径一致），不触碰学生自建项目/笔记等其他文件。

    返回值结构与 _run_cleanup 相同（dry_run/files_count/total_size_mb/files），
    前端"清理预览/清理"按钮按既有字段展示，无需改动前端。
    """
    cleaned = []
    total_size = 0
    if BASE.exists():
        for student_dir in BASE.iterdir():
            if not student_dir.is_dir():
                continue
            # 修复：跳过教师目录 admin/（与 _run_cleanup 一致）
            if student_dir.name == "admin":
                continue
            for subdir in _GENERATED_MEDIA_SUBDIRS:
                target_dir = student_dir / subdir
                if not target_dir.is_dir():
                    continue
                for f in target_dir.iterdir():
                    if not f.is_file():
                        continue
                    try:
                        total_size += f.stat().st_size
                        cleaned.append(str(f.relative_to(BASE)))
                        if not dry_run:
                            f.unlink()
                    except OSError:
                        pass
    if cleaned:
        by_student: dict[str, int] = {}
        for rel in cleaned:
            by_student[rel.split(os.sep)[0]] = by_student.get(rel.split(os.sep)[0], 0) + 1
        action = "预览（未删除）" if dry_run else "已删除"
        logger.info("网盘媒体清理%s：%d 个文件（%.2f MB），按学生分布 %s",
                    action, len(cleaned), total_size / (1024 * 1024),
                    dict(sorted(by_student.items(), key=lambda kv: -kv[1])[:20]))
    return {
        "dry_run": dry_run, "files_count": len(cleaned),
        "total_size_mb": round(total_size/(1024*1024), 2), "files": cleaned[:200],
    }


# 终审修复（P2-16）：目录树递归深度上限——恶意/异常深目录（如循环挂载、
# 构造超长嵌套）可触发 RecursionError → 500；超过上限不再向下展开
_TREE_MAX_DEPTH = 64


def _tree(path: Path, root: Path, depth: int = 0) -> list[dict]:
    if depth >= _TREE_MAX_DEPTH:
        return []
    items = []
    try:
        for entry in sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name)):
            rel = entry.relative_to(root).as_posix()  # 统一用 / 分隔，避免 Windows 反斜杠导致前端按 / 切分失败
            node = {"name": entry.name, "path": rel,
                    "type": "dir" if entry.is_dir() else "file",
                    "size": entry.stat().st_size if entry.is_file() else 0,
                    "mtime": entry.stat().st_mtime}
            if entry.is_dir(): node["children"] = _tree(entry, root, depth + 1)
            items.append(node)
    except PermissionError: pass
    return items


def _dir_size(path: Path) -> int:
    """目录总大小（全量口径，含隐藏后缀）。

    终审十八批补充（性能收敛）：原为本文件私有实现（无缓存重复扫描），
    与 student_workspace._dir_size / proxy_common._workspace_dir_size 三套
    并存、口径不一。现委托 student_workspace 版本（include_hidden=True，
    与配额判定同口径——教师看到的"已用"即配额实际扣减量），白得 5s TTL
    缓存与学生写路径的失效联动。延迟导入避免循环依赖。
    """
    from routers.student_workspace import _dir_size as _sw_dir_size
    return _sw_dir_size(path, include_hidden=True)


def _get_class_name(class_id, database) -> str:
    if not class_id: return ""
    try:
        c = database["classes"].find_one({"_id": ObjectId(class_id)})
        return c["class_name"] if c else ""
    except Exception: return ""


def _safe_teacher_path(rel: str) -> Path:
    TEACHER_DIR.mkdir(parents=True, exist_ok=True)
    target = (TEACHER_DIR / rel).resolve()
    try:
        target.relative_to(TEACHER_DIR.resolve())
    except ValueError:
        raise HTTPException(403, "路径非法")
    return target


@router.get("/teacher-files")
def list_teacher_files(_=Depends(get_current_admin)):
    TEACHER_DIR.mkdir(parents=True, exist_ok=True)
    return _tree(TEACHER_DIR, TEACHER_DIR)


@router.get("/teacher-raw")
def download_teacher_file(path: str = Query(...), _=Depends(get_current_admin)):
    """获取教师资源库文件内容（前端预览/下载，带鉴权头 fetch 为 Blob）。"""
    target = _safe_teacher_path(path)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(
        str(target),
        media_type=safe_preview_media_type(target.name),
        headers=preview_security_headers(target.name),
    )


@router.post("/teacher-upload")
async def teacher_upload(file: UploadFile = File(...), path: str = Query(""), _=Depends(get_current_admin)):
    if not file.filename:
        raise HTTPException(400, "文件名不能为空")
    try:
        filename = safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # V4.4.6（P1）：边读边计数限制大小（此前先全量 read() 再检查，超大文件可耗空内存）
    from utils import read_upload_limited
    content = await read_upload_limited(file, 20 * 1024 * 1024)
    dest_dir = _safe_teacher_path(path) if path else TEACHER_DIR
    if not dest_dir.is_dir():
        dest_dir.mkdir(parents=True, exist_ok=True)
    root = TEACHER_DIR.resolve()
    dest = (dest_dir / filename).resolve()
    try:
        dest.relative_to(root)
    except ValueError:
        raise HTTPException(403, "路径非法")
    if dest.exists():
        dest.unlink()
    # 终审九批（P3）：最多 20MB 的同步写盘移入线程池——原实现直接在 async 路由
    # 上阻塞写盘，机械盘/网络盘可达数十至数百毫秒，单 worker 下影响全站
    await asyncio.to_thread(dest.write_bytes, content)
    return {"ok": True, "path": dest.relative_to(TEACHER_DIR).as_posix()}


@router.post("/teacher-mkdir")
def teacher_mkdir(body: dict, _=Depends(get_current_admin)):
    # 终审十三批（P3）：path 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    if not isinstance(_path_raw, str):
        raise HTTPException(400, "path 必须为字符串")
    path = _path_raw.strip()
    if not path:
        raise HTTPException(400, "path 不能为空")
    target = _safe_teacher_path(path)
    target.mkdir(parents=True, exist_ok=True)
    return {"ok": True}


@router.post("/teacher-rename")
def teacher_rename(body: dict, _=Depends(get_current_admin)):
    # 终审十三批（P3）：path/new_name 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    _name_raw = body.get("new_name", "")
    if not isinstance(_path_raw, str) or not isinstance(_name_raw, str):
        raise HTTPException(400, "path 和 new_name 必须为字符串")
    path = _path_raw.strip()
    new_name = _name_raw.strip()
    if not path or not new_name:
        raise HTTPException(400, "path 和 new_name 不能为空")
    if "/" in new_name or "\\" in new_name:
        raise HTTPException(400, "名称不能包含路径分隔符")
    # 修复：原仅拒绝路径分隔符，传 ".." 时 target.parent/".." 解析到工作区之外，
    # shutil 移动文件后 relative_to 抛 500（路径穿越）。用 safe_filename 统一校验，
    # 拒绝 ".."、"."、空名、控制字符与系统保留名。
    try:
        new_name = safe_filename(new_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    target = _safe_teacher_path(path)
    if not target.exists():
        raise HTTPException(404, "路径不存在")
    new_target = target.parent / new_name
    if new_target.exists():
        raise HTTPException(400, "目标名称已存在")
    target.rename(new_target)
    # 修复：TEACHER_DIR 与 target 均 resolve 后比对，避免 Windows 8.3 短名
    # （如 ADMINI~1 vs AppData）导致 relative_to 误判 500
    return {"ok": True, "new_path": new_target.relative_to(TEACHER_DIR.resolve()).as_posix()}


@router.post("/teacher-delete")
def teacher_delete_post(body: dict, _=Depends(get_current_admin)):
    # 终审十三批（P3）：path 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    if not isinstance(_path_raw, str):
        raise HTTPException(400, "path 必须为字符串")
    path = _path_raw.strip()
    if not path:
        raise HTTPException(400, "path 不能为空")
    target = _safe_teacher_path(path)
    if not target.exists():
        raise HTTPException(404, "路径不存在")
    if target.is_dir():
        _rmtree_force(target)
    else:
        target.unlink()
    return {"ok": True}


def _copy_with_quota(sid: str, stu_dir: Path, paths: list, errors: list) -> int:
    """下发文件/文件夹到学生网盘，逐项校验配额（审查 P2）。

    原实现直接 copytree/copy2 写入，不校验学生网盘配额——教师下发的文件
    可撑爆学生配额（显示超限/负剩余）。目标已存在/配额不足均记录错误
    并跳过，不中断其余项目。返回成功复制项数。
    """
    copied = 0
    try:
        from routers.student_workspace import _get_quota_mb, _dir_size
        quota_mb = _get_quota_mb(sid)
    except Exception:
        quota_mb = 0.0  # 配额读取失败时不限制（保持原行为）
    used = 0
    if quota_mb > 0:
        try:
            # 终审五批（P1）：配额检查统一使用含隐藏后缀的全量口径（与
            # _ensure_quota 一致）——隐藏持久化文件（.pptist.json）计入占用，
            # 否则教师下发的配额校验可被隐藏文件绕过。
            # 终审十八批（P1）：统计路径改为学生网盘根 BASE/sid——原写法
            # stu_dir.parent / sid 得到 BASE/{sid}/{sid}（不存在，恒为 0），
            # 已有用量完全不参与比较：学生已用 45MB（50MB 配额）时再下发
            # 40MB 资料包仍放行，实际占用 85MB 严重超限，正是本函数注释
            # 声称要防止的场景。直接从 sid 构造根路径，与调用方传参解耦。
            used = _dir_size(BASE / sid, include_hidden=True)
        except Exception:
            used = 0
    quota_bytes = int(quota_mb * 1024 * 1024) if quota_mb > 0 else 0

    def _tree_size(p: Path) -> int:
        if p.is_file():
            try:
                return p.stat().st_size
            except OSError:
                return 0
        total = 0
        for _root, _dirs, _files in os.walk(p):
            for _f in _files:
                try:
                    total += (Path(_root) / _f).stat().st_size
                except OSError:
                    pass
        return total

    # 终审十八批（P3）：整个「读已用 → 校验 → 复制」段持学生粒度写锁——
    # 原实现与学生并发上传/write_file 的配额检查存在窄竞态（两边同时读到
    # 相同余量后都放行，合计超限）。复用 student_workspace 的 per-student
    # 锁（与上传/write_file 同一把），锁内无 await/再获取，无死锁面；
    # 大目录复制期间该学生的并发写请求短暂排队，属预期串行化。
    try:
        from routers.student_workspace import _get_ws_lock
        _ws_lock = _get_ws_lock(sid)
    except Exception:
        _ws_lock = None  # 锁不可用时退化为无锁（保持可用性）
    with _ws_lock if _ws_lock is not None else contextlib.nullcontext():
        for rel_path in paths:
            src = _safe_teacher_path(rel_path)
            if not src.exists():
                continue
            dst = stu_dir / src.name
            if dst.exists():
                errors.append(f"目标目录已存在：{rel_path}")
                continue
            size = _tree_size(src)
            if quota_bytes > 0 and used + size > quota_bytes:
                remain_kb = max(0, quota_bytes - used) // 1024
                errors.append(f"配额不足，跳过：{rel_path}（需 {size // 1024}KB，剩余 {remain_kb}KB）")
                continue
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
            copied += 1
            used += size
    if copied:
        _invalidate_ws_cache(sid)  # 终审十八批：下发后详情页/列表用量即时生效
    return copied


@router.post("/distribute", dependencies=[Depends(_limit_body)])
def distribute_files(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """将教师资源库中的文件/文件夹下发到指定学生的网盘，保持原始名称。
    body: { paths: ["file.py", "资料/"], student_ids: ["xxx"], dest_dir: "下发资料" }
    - paths: 教师资源库中的相对路径列表
    - student_ids: 目标学生 ID 列表
    - dest_dir: 学生网盘中的目标目录（默认 "下发资料"）
    """
    paths = body.get("paths", [])
    student_ids = body.get("student_ids", [])
    # 终审十一批（P3）：类型防护——dest_dir 非字符串（脚本传 int/list）时
    # .strip() 抛 AttributeError → 500；非字符串按缺省值处理
    _raw_dest = body.get("dest_dir", "下发资料")
    dest_dir_name = (_raw_dest.strip() if isinstance(_raw_dest, str) else "") or "下发资料"
    if not paths:
        raise HTTPException(400, "请选择要下发的文件或文件夹")
    student_ids = _require_student_ids(student_ids)

    dest_dir_name = _safe_name(dest_dir_name)

    results = []
    for sid in student_ids:
        stu_dir = BASE / sid / dest_dir_name
        errors = []
        try:
            stu_dir.mkdir(parents=True, exist_ok=True)
            copied = _copy_with_quota(sid, stu_dir, paths, errors)
            results.append({"student_id": sid, "copied": copied, "error": "; ".join(errors) if errors else None})
        except Exception as e:
            results.append({"student_id": sid, "copied": 0, "error": str(e)})

    success = sum(1 for r in results if r["error"] is None)
    failed = len(results) - success
    return {"results": results, "success": success, "failed": failed, "total": len(student_ids)}


@router.post("/distribute-by-class", dependencies=[Depends(_limit_body)])
def distribute_by_class(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """按班级下发文件/文件夹到学生网盘。
    body: { paths: [...], class_ids: ["xxx"], dest_dir: "下发资料" }
    """
    paths = body.get("paths", [])
    class_ids = body.get("class_ids", [])
    # 终审十一批（P3）：类型防护——dest_dir 非字符串（脚本传 int/list）时
    # .strip() 抛 AttributeError → 500；非字符串按缺省值处理
    _raw_dest = body.get("dest_dir", "下发资料")
    dest_dir_name = (_raw_dest.strip() if isinstance(_raw_dest, str) else "") or "下发资料"
    if not paths:
        raise HTTPException(400, "请选择要下发的文件或文件夹")
    if not class_ids:
        raise HTTPException(400, "请选择目标班级")

    if not isinstance(class_ids, list):
        raise HTTPException(400, "class_ids must be a list")

    dest_dir_name = _safe_name(dest_dir_name)

    student_ids = []
    for cid in class_ids:
        oid = _to_object_id(cid)
        if oid is None:
            raise HTTPException(400, f"Invalid class_id: {cid}")
        for s in database["students"].find({"class_id": oid, "is_active": True}):
            sid = str(s["_id"])
            if sid not in student_ids:
                student_ids.append(sid)

    if not student_ids:
        raise HTTPException(400, "所选班级中没有活跃学生")

    results = []
    for sid in student_ids:
        stu_dir = BASE / sid / dest_dir_name
        errors = []
        try:
            stu_dir.mkdir(parents=True, exist_ok=True)
            copied = _copy_with_quota(sid, stu_dir, paths, errors)
            results.append({"student_id": sid, "copied": copied, "error": "; ".join(errors) if errors else None})
        except Exception as e:
            results.append({"student_id": sid, "copied": 0, "error": str(e)})

    success = sum(1 for r in results if r["error"] is None)
    failed = len(results) - success
    return {"results": results, "success": success, "failed": failed, "total": len(student_ids)}
