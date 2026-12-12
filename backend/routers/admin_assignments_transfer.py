"""作业批量导入/导出（项目数据迁移）。

导出：全部作业打包为 zip（manifest.json 含作业配置 + attachments/ 附件二进制），
导入：上传 zip 批量创建草稿作业，返回导入报告。

zip 格式（MANIFEST_VERSION=1，字段集合冻结；后续新增字段必须向后兼容，
升级到 v2 时须显式拒绝并提示使用新版本导出，不允许原地改 v1 字段含义）：

    assignments_export_YYYYMMDD.zip
    ├── manifest.json    # {format:"aitp-assignments", version:1, exported_at, assignments:[...]}
    └── attachments/
        └── <磁盘文件名(fid)>   # 附件原文件（共享 fid 去重只写一次）

manifest 每作业导出字段（12 个）：title, description, due_date, template_files,
reference_solution, excellent_threshold, excellent_threshold_mode, assignment_type,
fill_blank_items, max_score, attachments（重写为 {name, size, mime, file}，
附件文件缺失时加 "missing": true）。不导出 _id/created_at/created_by/status/
target_class_ids/target_student_ids（班级/学生引用由教师导入后手动调整）。

安全设计：
- zip slip：条目名白名单（manifest.json / attachments/*）+ PurePosixPath 成分检查
  （拒绝 ..、绝对路径、反斜杠、盘符），落盘再经 _safe_attachment_path 二次把关；
- zip bomb：条目数 / 单条目 / 解压总量 / 上传字节 四重上限，全部在任何写盘前完成；
- 附件 fid 冲突：导入时重新生成 aid（时间戳+随机 hex），绝不沿用 manifest fid；
- 附件落盘与 insert_one 非原子：单作业插入失败时回滚删除已写附件文件。
"""
import json
import os
import re
import secrets
import tempfile
import zipfile
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from auth import get_current_admin
from cache import assignment_cache
from database import get_db
from utils import mime_type

from .admin_assignments_common import (
    ATTACH_DIR, _safe_attachment_path, _coerce_safe_filename, logger,
)
from .admin_assignments_crud import _normalize_assignment_payload

router = APIRouter(prefix="/admin/assignments", tags=["admin-assignments"])

MANIFEST_FORMAT = "aitp-assignments"
MANIFEST_VERSION = 1
MAX_ZIP_ENTRIES = 500          # zip 内条目数上限
MAX_ENTRY_BYTES = 20 * 1024 * 1024      # 单文件上限（与附件上传 20MB 一致）
MAX_UNCOMPRESSED = 200 * 1024 * 1024    # 解压总量上限（zip bomb 防御）
MAX_ZIP_BYTES = 300 * 1024 * 1024       # 上传字节上限
# 修复（P2）：导出 zip 总量上限（1GB，按附件实际写入字节累计）——防止超大
# 附件库一次打包占满磁盘 / 长时间占用导出通道，超限直接拒绝并提示清理
MAX_EXPORT_TOTAL_BYTES = 1024 * 1024 * 1024

# 导出的作业字段（12 个；不含 _id/created_at/created_by/status/target_*）
_EXPORT_FIELDS = (
    "title", "description", "due_date", "template_files", "reference_solution",
    "excellent_threshold", "excellent_threshold_mode", "assignment_type",
    "fill_blank_items", "max_score",
)


# ── 导出 ─────────────────────────────────────────────────────────────────

def _cleanup_tmp(path: str) -> None:
    """后台清理临时导出文件（响应发送完成后执行）。"""
    try:
        os.unlink(path)
    except OSError:
        pass


def build_export_zip(database) -> tuple[str, str]:
    """导出全部作业为 zip。返回 (临时文件路径, 文件名)。

    终审修复（P2-8）：原实现全部附件解压进 io.BytesIO 后整体返回——几百份
    大附件作业可占数 GB 内存；改为磁盘临时文件，由 FileResponse 分块流式回传
    （响应结束后 BackgroundTask 清理临时文件）。
    """
    docs = list(database["assignments"].find().sort("created_at", 1))
    if not docs:
        raise HTTPException(404, "暂无作业可导出")

    assignments = []
    written: set[str] = set()  # 已写入 zip 的附件 fid（去重）
    _export_total = 0          # 已写入 zip 的附件字节累计（总量上限校验）
    tmp = tempfile.NamedTemporaryFile(prefix="aitp_export_", suffix=".zip", delete=False)
    tmp_path = tmp.name
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for m in docs:
                entry = {f: m.get(f) for f in _EXPORT_FIELDS}
                atts = []
                for att in m.get("attachments", []) or []:
                    fid = att.get("id")
                    name = att.get("name", "attachment")
                    if not fid:
                        continue
                    ref = {
                        "name": name,
                        "size": att.get("size", 0),
                        "mime": att.get("mime", ""),
                        "file": f"attachments/{fid}",
                        # V6.1：保留原 fid，导入时重写题目描述中的
                        # attachment:<fid> 图片引用（导入会生成新 aid）
                        "old_id": fid,
                    }
                    fpath = _safe_attachment_path(fid)
                    if fpath.exists():
                        if fid not in written:
                            # 修复（P2）：导出总量上限——写入前按磁盘实际大小
                            # 累计，超 1GB 立即中止（zip 已完成写入的部分由
                            # 下方 finally 清理临时文件）
                            _export_total += fpath.stat().st_size
                            if _export_total > MAX_EXPORT_TOTAL_BYTES:
                                raise HTTPException(
                                    400, "导出内容超过 1GB 上限（附件累计），请清理部分附件后重试")
                            zf.write(fpath, f"attachments/{fid}")
                            written.add(fid)
                    else:
                        # 附件文件缺失：保留引用并标记，导入侧跳过并在报告提示
                        ref["missing"] = True
                        logger.warning("作业导出：附件文件缺失 fid=%s name=%s", fid, name)
                    atts.append(ref)
                entry["attachments"] = atts
                assignments.append(entry)

            manifest = {
                "format": MANIFEST_FORMAT,
                "version": MANIFEST_VERSION,
                "exported_at": datetime.now().isoformat(timespec="seconds"),
                "assignments": assignments,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        # 关闭文件句柄后再返回路径——Windows 下句柄未关会独占文件，
        # FileResponse 无法打开读取
        tmp.close()
    except Exception:
        tmp.close()
        _cleanup_tmp(tmp_path)
        raise

    filename = f"assignments_export_{datetime.now().strftime('%Y%m%d')}.zip"
    return tmp_path, filename


@router.get("/export-all")
def export_all_assignments(database=Depends(get_db), _=Depends(get_current_admin)):
    """导出全部作业（zip：manifest.json + attachments/）。磁盘临时文件流式回传。"""
    tmp_path, filename = build_export_zip(database)
    return FileResponse(
        tmp_path,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
        background=BackgroundTask(_cleanup_tmp, tmp_path),
    )


# ── 导入 ─────────────────────────────────────────────────────────────────

def _validate_zip_entry(name: str) -> bool:
    """zip 条目名校验（zip slip 防护）：
    只允许 manifest.json 与 attachments/<fid>；拒绝 ..、绝对路径、反斜杠、盘符。
    """
    if name == "manifest.json":
        return True
    if not name.startswith("attachments/"):
        return False
    if name.startswith("/") or ":" in name:
        return False
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if ".." in parts:
        return False
    return True


def _unique_title(database, title: str) -> str:
    """同标题查重：追加 " (1)"/" (2)" 后缀；基名超 120 字符时截断。"""
    candidate = title
    n = 0
    while database["assignments"].find_one({"title": candidate}):
        n += 1
        suffix = f" ({n})"
        base = title[: 120 - len(suffix)] if len(title) + len(suffix) > 120 else title
        candidate = f"{base}{suffix}"
    return candidate


def _new_attachment_aid(name: str) -> str:
    """生成新附件文件名（时间戳+随机 hex+安全文件名，与 upload_attachment 同构）。"""
    safe_name = _coerce_safe_filename(name, "attachment")
    return f"{datetime.now().strftime('%Y%m%d%H%M%S%f')}_{secrets.token_hex(4)}_{safe_name}"


def _read_zip_member_limited(zf: zipfile.ZipFile, name: str, limit: int, total_budget: int, used: int) -> tuple[bytes, int]:
    """流式读取 zip 成员并实时校验实际解压字节，返回 (数据, 累计解压量)。

    终审修复（P2-7）：结构校验的 file_size 取自 zip 中央目录的**声明值**，
    攻击者可伪造头把实际内容声明为极小值绕过预算——zf.read() 会在 CRC 校验
    （失败即抛错）**之前**就把整个成员解压进内存。改为逐块流式读取并实时
    累计实际字节（单成员与解压总量双上限），超限立即中止。
    """
    chunks: list[bytes] = []
    member_total = 0
    with zf.open(name) as src:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            member_total += len(chunk)
            if member_total > limit:
                raise HTTPException(400, f"zip 内单个文件解压后超过 {limit // (1024 * 1024)}MB")
            used += len(chunk)
            if used > total_budget:
                raise HTTPException(400, f"zip 解压后总大小超过 {total_budget // (1024 * 1024)}MB")
            chunks.append(chunk)
    return b"".join(chunks), used


def import_zip_bytes(content: bytes, database) -> dict:
    """从 zip 字节导入作业（草稿）。返回 {ok, total, imported, skipped}。

    修复（P2）：仅保留为测试与内部 bytes 调用方服务——字节先落磁盘临时文件
    （不驻留内存），再交由 _import_zip_file 执行校验与导入。
    """
    if len(content) > MAX_ZIP_BYTES:
        raise HTTPException(400, f"上传文件不能超过 {MAX_ZIP_BYTES // (1024 * 1024)}MB")

    # 审查 P2：原 io.BytesIO 让 300MB 级 zip 全量驻留内存；改磁盘临时文件
    #（zipfile 需随机访问中央目录，文件对象同样满足且内存归零）
    tmp = tempfile.NamedTemporaryFile(prefix="aitp_import_", suffix=".zip", delete=False)
    try:
        tmp.write(content)
        tmp.flush()
        tmp.close()
    except Exception:
        tmp.close()
        _cleanup_tmp(tmp.name)
        raise
    # 校验/导入主体在 _import_zip_file（内部负责清理临时文件）
    return _import_zip_file(tmp.name, database)


def _import_zip_file(zip_path: str, database) -> dict:
    """从磁盘 zip 文件导入作业（草稿）。返回 {ok, total, imported, skipped}。

    修复（P2）：校验与导入主体从 import_zip_bytes 抽出——HTTP 入口改为分块
    流式写临时文件（不再全量驻留内存），与 bytes 入口共用同一套校验/导入
    逻辑，避免两处实现漂移。
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        _cleanup_tmp(zip_path)
        raise HTTPException(400, "不是有效的 zip 文件")

    try:
        # ── 结构校验（全部在任何解压/写盘前完成）──
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise HTTPException(400, f"zip 内文件数不能超过 {MAX_ZIP_ENTRIES} 个")
        names = [i.filename for i in infos]
        if "manifest.json" not in names:
            raise HTTPException(400, "zip 内缺少 manifest.json（请使用本平台导出的作业备份）")
        if len(set(names)) != len(names):
            raise HTTPException(400, "zip 内存在重名文件")
        for i in infos:
            if not _validate_zip_entry(i.filename):
                raise HTTPException(400, f"zip 内含非法路径：{i.filename}")
            if i.file_size > MAX_ENTRY_BYTES:
                raise HTTPException(400, f"zip 内单个文件不能超过 {MAX_ENTRY_BYTES // (1024 * 1024)}MB")
        if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
            raise HTTPException(400, "zip 解压后总大小超限")

        # ── manifest 校验（流式读取，防伪造声明大小的膨胀）──
        _actual_uncompressed = 0
        try:
            _manifest_raw, _actual_uncompressed = _read_zip_member_limited(
                zf, "manifest.json", MAX_ENTRY_BYTES, MAX_UNCOMPRESSED, _actual_uncompressed)
            manifest = json.loads(_manifest_raw)
        except HTTPException:
            raise
        except (json.JSONDecodeError, ValueError):
            raise HTTPException(400, "manifest.json 解析失败")
        if not isinstance(manifest, dict) or manifest.get("format") != MANIFEST_FORMAT:
            raise HTTPException(400, "不是本平台导出的作业备份（format 不匹配）")
        if manifest.get("version") != MANIFEST_VERSION:
            raise HTTPException(400, f"备份版本不受支持（仅支持 {MANIFEST_FORMAT} version {MANIFEST_VERSION}，请使用新版本平台导出）")
        assignments = manifest.get("assignments")
        if not isinstance(assignments, list):
            raise HTTPException(400, "manifest.json 中 assignments 必须为数组")
        # V5.0（P2-6）：manifest 内作业条数上限——zip 条目上限（500）不约束
        # manifest 内声明的作业数，20MB manifest 可声明数万条 → 数万次
        # find_one+insert_one 同步执行，导入耗时数分钟且线程池占位
        if len(assignments) > 1000:
            raise HTTPException(400, f"备份中作业数不能超过 1000 个（当前 {len(assignments)} 个）")

        # ── 逐作业导入（单作业失败不影响其他）──
        imported = []
        skipped = []
        zip_names = set(names)
        for item in assignments:
            if not isinstance(item, dict):
                skipped.append({"title": str(item)[:50], "reason": "作业数据格式错误"})
                continue
            original_title = str(item.get("title", "")).strip()
            try:
                payload = _normalize_assignment_payload(item)
            except HTTPException as e:
                skipped.append({"title": original_title or "(无标题)", "reason": e.detail})
                continue
            except Exception as e:
                logger.exception("作业导入：字段校验异常 title=%s", original_title)
                skipped.append({"title": original_title or "(无标题)", "reason": f"字段校验异常：{type(e).__name__}"})
                continue

            payload["title"] = _unique_title(database, payload["title"])

            # 附件重建（新 aid，防 fid 冲突；missing/缺失附件跳过并在报告提示）
            new_attachments = []
            skipped_att = []
            written_files = []  # 本作业已写盘的附件（失败回滚用）
            old_to_new: dict[str, str] = {}
            try:
                for att in payload.get("attachments", []) or []:
                    name = str(att.get("name", "attachment"))
                    ref_file = str(att.get("file", ""))
                    if att.get("missing") or not ref_file or ref_file not in zip_names:
                        skipped_att.append(name)
                        continue
                    # 终审修复（P2-7）：流式解压 + 实际字节实时校验（见 helper）
                    data, _actual_total = _read_zip_member_limited(
                        zf, ref_file, MAX_ENTRY_BYTES, MAX_UNCOMPRESSED, _actual_uncompressed)
                    _actual_uncompressed = _actual_total
                    new_aid = _new_attachment_aid(name)
                    ATTACH_DIR.mkdir(parents=True, exist_ok=True)
                    fpath = _safe_attachment_path(new_aid)
                    # 说明：_import_zip_file 为同步函数（FastAPI 对 sync def 自动
                    # 在线程池执行），写盘不阻塞事件循环，无需 asyncio.to_thread
                    fpath.write_bytes(data)
                    written_files.append(fpath)
                    new_attachments.append({
                        "id": new_aid,
                        "name": name,
                        "size": len(data),
                        "mime": str(att.get("mime", "")) or mime_type(name),
                        "url": f"/admin/assignments/attachment/{quote(new_aid, safe='')}",
                    })
                    _old_id = str(att.get("old_id") or "")
                    if _old_id:
                        old_to_new[_old_id] = new_aid
                payload["attachments"] = new_attachments
                # V6.1：题目描述里的 attachment:<旧fid> 改写为新 fid，图片不丢
                if old_to_new and payload.get("description"):
                    payload["description"] = re.sub(
                        r"attachment:(?://)?([A-Za-z0-9%._~-]+)",
                        lambda mm: (f"attachment:{old_to_new[unquote(mm.group(1))]}"
                                    if unquote(mm.group(1)) in old_to_new else mm.group(0)),
                        str(payload["description"]),
                    )
            except Exception as e:
                logger.exception("作业导入：附件重建失败 title=%s", payload["title"])
                for fp in written_files:
                    try:
                        fp.unlink(missing_ok=True)
                    except OSError:
                        pass
                skipped.append({"title": payload["title"], "reason": f"附件重建失败：{type(e).__name__}"})
                continue

            # 班级/学生引用：导入后由教师手动调整；状态为草稿
            payload["target_class_ids"] = []
            payload["target_student_ids"] = []
            payload["status"] = "draft"
            payload["created_by"] = "admin"
            payload["created_at"] = datetime.now()

            try:
                database["assignments"].insert_one(payload)
            except Exception as e:
                logger.exception("作业导入：插入失败 title=%s", payload["title"])
                for fp in written_files:  # 回滚已写附件，防孤儿文件
                    try:
                        fp.unlink(missing_ok=True)
                    except OSError:
                        pass
                skipped.append({"title": payload["title"], "reason": f"写入数据库失败：{type(e).__name__}"})
                continue

            imported.append({
                "title": original_title,
                "new_title": payload["title"],
                "attachments_skipped": skipped_att,
            })

        assignment_cache.invalidate_prefix("assignment:list:")
        return {
            "ok": True,
            "total": len(assignments),
            "imported": imported,
            "skipped": skipped,
        }

    finally:
        # 审查 P2：zip 导入使用磁盘临时文件，任何路径（含异常）都必须
        # 关闭句柄并清理磁盘残留（原 BytesIO 版本无此问题）
        try:
            zf.close()
        except Exception:
            pass
        _cleanup_tmp(zip_path)

# 修复（P2）：导入分块流式写临时文件——上传包 1MB 一块读入并落盘，不再
# await file.read() 全量驻留内存（300MB 级备份 zip 曾整体进内存，见 P2 清单）
_IMPORT_CHUNK_SIZE = 1024 * 1024


@router.post("/import")
async def import_assignments(file: UploadFile = File(...), database=Depends(get_db),
                             _=Depends(get_current_admin)):
    """导入作业备份 zip（批量创建草稿作业）。"""
    # V4.4.6（P1）：此前 file.read() 无大小限制——作业 zip 备份（含附件）全量
    # 入内存，超大包可耗空后端内存。限制 200MB（zip 含附件，超出按备份异常处理）。
    # 终审修复（P2）：改为分块流式写入磁盘临时文件（1MB/块），累计超过
    # MAX_ZIP_BYTES 立即 413 中止并清理；写完后由 _import_zip_file 直接读
    # 磁盘导入（zipfile 需随机访问中央目录，流式对象不满足）。
    tmp = tempfile.NamedTemporaryFile(prefix="aitp_import_", suffix=".zip", delete=False)
    total = 0
    try:
        while True:
            chunk = await file.read(_IMPORT_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ZIP_BYTES:
                raise HTTPException(413, f"上传文件不能超过 {MAX_ZIP_BYTES // (1024 * 1024)}MB")
            tmp.write(chunk)
        if total == 0:
            raise HTTPException(400, "不能上传空文件（文件大小为 0 字节）")
        tmp.flush()
        tmp.close()
    except Exception:
        tmp.close()
        _cleanup_tmp(tmp.name)
        raise
    return _import_zip_file(tmp.name, database)
