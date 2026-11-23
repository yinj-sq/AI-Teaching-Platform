"""学生网盘：文件列表、上传、读写、删除、创建目录、预览。"""
import os, shutil, urllib.parse, time, json, threading
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, UploadFile, Query, Request
from fastapi.responses import FileResponse
from auth import get_current_student
from utils import (
    make_signed_token,
    parse_signed_token,
    preview_security_headers,
    safe_filename,
    safe_preview_media_type,
)
from database import get_db

router = APIRouter(prefix="/student/workspace", tags=["student-workspace"])

# 审查 P1：请求体大小上限依赖——FastAPI/Starlette 对 JSON body 无默认上限，
# body: dict 先整体读入+解析后才做字段级校验，登录学生发数百 MB JSON 即可
# 耗尽 worker 内存（代理端点已统一修复，学生侧端点同样需要）。5MB 覆盖
# 网盘写文件 5MB 内容上限与全部字段载荷。
async def _limit_body(request: Request):
    from routers.proxy_common import _read_body_limited
    await _read_body_limited(request, 5 * 1024 * 1024)

BASE = Path(__file__).resolve().parent.parent.parent / "data" / "workspaces"

# PPTist 转换数据版本：转换器逻辑升级时递增此值，旧版本数据会自动重新转换
PPTIST_DATA_VERSION = 2

# 上传大小上限与分块大小：50MB 文件按 1MB 分块流式写入，
# 不一次性读入内存（修复：原 await file.read() 全量入内存，并发上传有 OOM 风险）
_UPLOAD_MAX_BYTES = 50 * 1024 * 1024
_CHUNK_SIZE = 1024 * 1024

# 隐藏的元数据文件后缀（文件树与目录统计均跳过）：
# .pptist.json（PPTist 转换数据）、.syncmeta（同步元数据）、.lock（占用标记）、
# .part（上传中的临时文件——流式上传先写同目录隐藏临时文件，完成后原子改名）
_HIDDEN_SUFFIXES = (".pptist.json", ".syncmeta", ".lock", ".part")

# ── 目录大小缓存（P3：避免每次上传全量递归统计，5 秒 TTL，写操作后失效）──
# 修复：缓存无上限——学生基数增长时条目（路径→大小）永不清除。超过 500 项时
# 惰性清除过期条目（TTL 5 秒，过期项必然是死数据）；全部新鲜则整体清空兜底。
_DIR_SIZE_TTL = 5.0
_DIR_SIZE_CACHE_MAX = 500
_dir_size_cache: dict[str, tuple[float, int]] = {}
_dir_size_guard = threading.Lock()


def _trim_dir_size_cache() -> None:
    """缓存超限时清理过期条目（写入侧调用，持有锁）。"""
    if len(_dir_size_cache) <= _DIR_SIZE_CACHE_MAX:
        return
    now = time.time()
    for k in [k for k, (ts, _) in _dir_size_cache.items() if now - ts >= _DIR_SIZE_TTL]:
        _dir_size_cache.pop(k, None)
    if len(_dir_size_cache) > _DIR_SIZE_CACHE_MAX:
        _dir_size_cache.clear()


def _invalidate_dir_size(student_id: str) -> None:
    """写操作后失效目录大小缓存，下次统计取真实值。

    终审五批（P1）：同时清除两种统计口径的缓存 key——include_hidden 口径
    （key 带 +h 后缀）此前不清除，隐藏文件写入后配额检查仍命中旧值
    （_ensure_quota 用含隐藏口径，写后失效不彻底会使配额检查滞后一次写入）。
    """
    base_key = str((BASE / student_id).resolve())
    with _dir_size_guard:
        _dir_size_cache.pop(base_key, None)
        _dir_size_cache.pop(base_key + "+h", None)
        _trim_dir_size_cache()


def _dir_size(path: Path, include_hidden: bool = False) -> int:
    """目录总大小（带 5 秒 TTL 缓存）。

    include_hidden=False（默认）：跳过隐藏元数据/临时文件（.pptist.json/
    .syncmeta/.lock/.part）——用于 /capacity 展示等"学生可见占用"口径；
    include_hidden=True：全量统计——用于配额检查（_ensure_quota）。终审
    五批（P1）：此前配额检查沿用排除口径，隐藏持久化文件（.pptist.json）
    永不进入占用统计，导致 pptist-save 每次对新文件保存都消耗 0 配额头寸、
    可无限占满磁盘；配额语义应为"学生占用的全部磁盘空间"。
    注意：缓存 key 区分两种口径，避免互相污染。
    """
    key = str(path.resolve()) + ("+h" if include_hidden else "")
    now = time.time()
    with _dir_size_guard:
        hit = _dir_size_cache.get(key)
        if hit is not None and now - hit[0] < _DIR_SIZE_TTL:
            return hit[1]
    total = 0
    if not path.exists():
        with _dir_size_guard:
            _dir_size_cache[key] = (now, 0)
            _trim_dir_size_cache()
        return 0
    for root, dirs, files in os.walk(path):
        for f in files:
            if not include_hidden and f.endswith(_HIDDEN_SUFFIXES):
                continue  # 展示口径排除上传中的 .part 临时文件；配额口径全计
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    with _dir_size_guard:
        _dir_size_cache[key] = (now, total)
        _trim_dir_size_cache()
    return total


# ── 配额并发互斥（S5：并发上传/写入同账号时的检查→写入竞态）──
# 锁为 per-student 全局互斥：async 上传端点在锁内只做同步段（无 await，
# 不阻塞事件循环）；sync 端点（write_file 等）在线程池中执行，同样持锁。
# 修复：锁条目无上限且从不回收——学生基数增长时内存持续增长。带最后使用
# 时间戳，超过 1 小时未使用且未被持有的锁在条目数超限时惰性回收。
_ws_locks: dict[str, tuple[threading.Lock, float]] = {}
_ws_locks_guard = threading.Lock()
_WS_LOCKS_MAX_IDLE = 3600.0   # 1 小时未使用视为空闲
_WS_LOCKS_MAX_ENTRIES = 500   # 超过后触发回收


def _get_ws_lock(student_id: str) -> threading.Lock:
    now = time.time()
    with _ws_locks_guard:
        entry = _ws_locks.get(student_id)
        if entry is None:
            lock = threading.Lock()
            _ws_locks[student_id] = (lock, now)
            return lock
        lock, _last = entry
        _ws_locks[student_id] = (lock, now)
        if len(_ws_locks) > _WS_LOCKS_MAX_ENTRIES:
            for k in [k for k, (lk, ts) in _ws_locks.items()
                      if now - ts > _WS_LOCKS_MAX_IDLE and not lk.locked()]:
                _ws_locks.pop(k, None)
        return lock


def _ensure_dir(path: Path):
    path.mkdir(parents=True, exist_ok=True)


def _safe_content_disposition(filename: str, *, attachment: bool = False) -> str:
    """生成安全的 Content-Disposition 头，支持中文等非 ASCII 文件名（RFC 5987）。"""
    disp = "attachment" if attachment else "inline"
    # ASCII 后备名：移除非 ASCII 字符，若为空则用 "file"
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip() or "file"
    # 保留扩展名
    if "." in filename and "." not in ascii_name:
        ext = Path(filename).suffix
        ascii_name = f"file{ext}"
    encoded = urllib.parse.quote(filename, safe="")
    return f'{disp}; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded}'


# ── 设置/配额查询缓存（V4.4.7：上传分块逐块调用 _ensure_quota → _get_quota_mb，
# 每次 2 次 find_one；50MB 文件按 1MB 分块即有 100 次查询。短 TTL 缓存消除
# 热点查询，管理员修改配置最迟 3 秒生效——与 proxy_common._get_rate_config
# 的 3 秒双重检查锁模式同口径；条目超限时惰性清理过期项，防止内存膨胀）──
_WS_CONFIG_TTL = 3.0
_WS_CONFIG_CACHE_MAX = 500
_ws_config_cache: dict[str, tuple[float, dict]] = {}
_ws_config_guard = threading.Lock()


def _get_student_ws_config(student_id: str) -> dict:
    """读取学生网盘有效配置（enabled/upload_enabled/quota_mb），3 秒 TTL 缓存。"""
    now = time.time()
    key = str(student_id)
    with _ws_config_guard:
        hit = _ws_config_cache.get(key)
        if hit is not None and now - hit[0] < _WS_CONFIG_TTL:
            return hit[1]
    db = get_db()
    global_settings = db["workspace_settings"].find_one({"_id": "global"}) or {}
    student_settings = db["workspace_student_settings"].find_one({"student_id": student_id}) or {}
    if student_settings.get("enabled") is not None:
        enabled = student_settings["enabled"]
    else:
        enabled = global_settings.get("enabled", True)
    if student_settings.get("upload_enabled") is not None:
        upload_enabled = student_settings["upload_enabled"]
    else:
        upload_enabled = global_settings.get("upload_enabled", True)
    if student_settings.get("quota_mb") is not None:
        quota = student_settings.get("quota_mb")
    else:
        quota = global_settings.get("default_quota_mb", 50)
    try:
        quota_f = float(quota)
    except (TypeError, ValueError):
        quota_f = 50.0
    config = {
        "enabled": bool(enabled),
        "upload_enabled": bool(upload_enabled),
        "quota_mb": quota_f,
    }
    with _ws_config_guard:
        _ws_config_cache[key] = (now, config)
        if len(_ws_config_cache) > _WS_CONFIG_CACHE_MAX:
            for k in [k for k, (ts, _) in _ws_config_cache.items() if now - ts >= _WS_CONFIG_TTL]:
                _ws_config_cache.pop(k, None)
            if len(_ws_config_cache) > _WS_CONFIG_CACHE_MAX:
                _ws_config_cache.clear()
    return config


def _get_upload_enabled(student_id: str) -> bool:
    """检查学生上传权限：优先学生个人设置，其次全局设置（3 秒 TTL 缓存）。"""
    return _get_student_ws_config(student_id)["upload_enabled"]


def _get_workspace_enabled(student_id: str) -> bool:
    """检查学生网盘开关：优先学生个人设置，其次全局设置（3 秒 TTL 缓存）。"""
    return _get_student_ws_config(student_id)["enabled"]


def _require_workspace_enabled(student_id: str) -> None:
    if not _get_workspace_enabled(student_id):
        raise HTTPException(403, "网盘功能已被禁用")


def _get_quota_mb(student_id: str) -> float:
    """获取学生有效配额：个人设置优先，其次全局默认。0 或负数表示不限额（3 秒 TTL 缓存）。"""
    return _get_student_ws_config(student_id)["quota_mb"]


def _ensure_quota(student_id: str, new_size: int, replacing: Path | None = None) -> None:
    quota_mb = _get_quota_mb(student_id)
    if quota_mb <= 0:
        return
    root = (BASE / student_id).resolve()
    # 终审五批（P1）：配额检查必须使用含隐藏后缀的全量口径——.pptist.json 等
    # 持久化隐藏文件计入学生实际占用（原排除口径使每次对新文件保存消耗 0
    # 头寸，pptist-save 可无限占满磁盘）
    current_used = _dir_size(root, include_hidden=True)
    old_size = 0
    if replacing and replacing.exists() and replacing.is_file():
        try:
            old_size = replacing.stat().st_size
        except OSError:
            old_size = 0
    quota_bytes = int(quota_mb * 1024 * 1024)
    projected = max(0, current_used - old_size) + max(0, new_size)
    if projected > quota_bytes:
        used_mb = round(current_used / (1024 * 1024), 2)
        new_mb = round(new_size / (1024 * 1024), 2)
        raise HTTPException(400, f"网盘空间不足：已用 {used_mb}MB / {quota_mb:g}MB，此文件大小 {new_mb}MB 超出剩余配额")


def _safe_path(student_id: str, rel: str) -> Path:
    """将相对路径解析到学生网盘内，防止目录穿越。

    HIGH-3 修复：使用 Path.relative_to 而非字符串 startswith，
    修复 Windows 下 student_id 前缀攻击（如 "abc123" → "abc1234"）。
    注意（终审修复 P2-17）：本函数仅完成"解析时刻"的路径校验，读取文件
    内容的端点（/raw 等）须配合 _open_checked_fd 做打开后 fstat 比对，
    防"校验通过后被替换"的 TOCTOU 竞态；写/上传/删除等调用点写入的是
    学生自己的数据（无跨租户可读内容，攻击面低），不再逐点重复校验。
    """
    root = (BASE / student_id).resolve()
    _ensure_dir(root)
    if rel is None:
        rel = ""
    rel = str(rel).replace("\\", "/").lstrip("/")
    # 拒绝空字节与控制字符
    if "\x00" in rel or any(ord(c) < 32 for c in rel):
        raise HTTPException(403, "路径非法")
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise HTTPException(403, "路径非法")
    return target


def _open_checked_fd(target: Path):
    """终审修复（P2-17）：TOCTOU 加固——校验后打开文件并验证身份。

    防"路径校验通过后文件被替换"竞态（学生可写自己的网盘目录，rename/
    符号链接替换与请求处理交错时，可能把读取路径指向其它学生目录或任意
    文件）：打开前 stat 记录 (st_dev, st_ino)；O_NOFOLLOW（POSIX）拒绝
    最终组件为符号链接（Windows 普通账户无创建符号链接权限，标志不存在
    自动降级）；打开后 fstat 与打开前比对，不一致说明已被替换，拒绝访问。
    返回已打开的 fd，调用方负责 close。
    """
    import errno
    try:
        st_before = target.stat()
    except OSError:
        raise HTTPException(404, "文件不存在")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError as e:
        # ELOOP：O_NOFOLLOW 命中符号链接；ENOENT：文件在校验与打开间被删除
        if e.errno in (getattr(errno, "ELOOP", 2), errno.ENOENT):
            raise HTTPException(403, "文件访问被拒绝")
        raise HTTPException(404, "文件不存在")
    ok = False
    try:
        st_fd = os.fstat(fd)
        ok = (st_before.st_dev, st_before.st_ino) == (st_fd.st_dev, st_fd.st_ino)
    except OSError:
        ok = False
    if not ok:
        os.close(fd)
        raise HTTPException(403, "文件访问被拒绝")
    return fd


def _make_raw_token(student_id: str, path: str, ts: int | None = None) -> str:
    """生成网盘原始文件访问 token。签名消息包含 raw| 前缀和 fp，防止跨端点复用与路径篡改。"""
    ts = int(time.time()) if ts is None else int(ts)
    return make_signed_token("raw", {"s": student_id, "fp": path, "t": ts})


def _tree(path: Path, _depth: int = 0) -> list[dict]:
    """递归列出目录树。

    审查 P2：递归无深度限制——学生可创建 1000+ 层目录后访问 /tree，
    触发 Python 递归深度 RecursionError → 500。限 64 层（正常教学目录
    远低于此），超深子树仅标记不展开。
    """
    if _depth >= 64:
        return [{"name": "...(目录层级过深，已截断)", "type": "dir", "size": 0}]
    items = []
    try:
        for entry in sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name)):
            if entry.is_file() and entry.name.endswith(_HIDDEN_SUFFIXES):
                continue
            node = {
                "name": entry.name,
                "type": "dir" if entry.is_dir() else "file",
                "size": entry.stat().st_size if entry.is_file() else 0,
            }
            if entry.is_dir():
                node["children"] = _tree(entry, _depth + 1)
            items.append(node)
    except PermissionError:
        pass
    return items


@router.get("/tree")
def file_tree(s: dict = Depends(get_current_student)):
    """获取网盘文件树。"""
    ws_enabled = _get_workspace_enabled(s["id"])
    upload_enabled = _get_upload_enabled(s["id"])
    root = (BASE / s["id"]).resolve()
    if not ws_enabled:
        return {"files": [], "ws_enabled": False, "upload_enabled": upload_enabled}
    _ensure_dir(root)
    return {"files": _tree(root), "ws_enabled": ws_enabled, "upload_enabled": upload_enabled}


@router.get("/read")
def read_file(path: str, s: dict = Depends(get_current_student)):
    """读取文件内容（文本）。"""
    _require_workspace_enabled(s["id"])
    target = _safe_path(s["id"], path)
    if not target.exists():
        raise HTTPException(404, "文件不存在")
    if target.is_dir():
        raise HTTPException(400, "路径是目录")
    root = (BASE / s["id"]).resolve()
    token = _make_raw_token(s["id"], str(target.relative_to(root).as_posix()))
    base = _get_public_base()
    # 审查 P2：raw_url 的 fp 用规范化路径（与 token 内一致）——原实现用原始
    # path，客户端传 a/../b.txt 时 token_fp != fp 触发 403
    norm_fp = str(target.relative_to(root).as_posix())
    raw_url = f"{base}/student/workspace/raw?token={token}&fp={urllib.parse.quote(norm_fp, safe='/')}&fullfilename={urllib.parse.quote(Path(path).name)}"
    # 审查 P2：read_file 全量读入无上限——50MB 文本文件每次 read_text 全量
    # 驻留并返回；读前 stat 限长（预览走 /read，大文件可用编辑器分片/下载）
    # V5.0（P2-4）：打开后用 fd 读取（_open_checked_fd TOCTOU 校验，与 /raw
    # 口径一致）——原实现 read_text() 在 _safe_path 校验后按路径重开，
    # 校验与读取间被替换（符号链接/rename）可跨租户读到他人文件
    fd = _open_checked_fd(target)
    try:
        st_fd = os.fstat(fd)
        if st_fd.st_size > 50 * 1024 * 1024:
            raise HTTPException(413, "文件过大（超过 50MB），请使用编辑器或下载查看")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            content = fh.read()
        return {"path": path, "content": content, "raw_url": raw_url}
    except UnicodeDecodeError:
        return {"path": path, "content": "", "raw_url": raw_url}
    except HTTPException:
        os.close(fd)  # 413 等：fd 尚未进入 fdopen，手动关闭防泄漏
        raise
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        raise HTTPException(404, "文件不存在")


@router.post("/write", dependencies=[Depends(_limit_body)])
def write_file(body: dict, s: dict = Depends(get_current_student)):
    """写入/更新文件内容。"""
    _require_workspace_enabled(s["id"])
    if not _get_upload_enabled(s["id"]):
        raise HTTPException(403, "上传功能已被禁用")
    # 终审十三批（P3）：path 类型防护——非字符串（脚本直调传 int/list）时
    # 原 .strip() 抛 AttributeError → 500，显式 400（与 content 口径一致）
    _path_raw = body.get("path", "")
    if not isinstance(_path_raw, str):
        raise HTTPException(400, "path 必须为字符串")
    path = _path_raw.strip()
    content = body.get("content", "")
    if not path:
        raise HTTPException(400, "path 不能为空")
    if not isinstance(content, str):
        raise HTTPException(400, "content 必须为字符串")
    target = _safe_path(s["id"], path)
    if target.exists() and target.is_dir():
        raise HTTPException(400, "路径是目录")
    # 终审修复（P1）：write_file 此前无内容大小上限（body: dict 直读 + 全量
    # encode），数百 MB JSON 即可 OOM 打挂 worker——限制单次写入 5MB。
    # 终审修复：上限按 UTF-8 字节数而非字符数——CJK 内容 1 字符 3 字节，
    # 原 len(content) 字符口径下实际写入可达 3 倍上限（与下方 encode 口径一致）
    if len(content.encode("utf-8")) > 5 * 1024 * 1024:
        raise HTTPException(413, "内容过大，单次写入上限 5MB")
    # 终审修复（P1）：禁止写入隐藏元数据后缀（_dir_size 统计跳过这些后缀，
    # 写入后文件从用量中消失 → 配额绕过、无限占盘）
    if target.name.endswith(_HIDDEN_SUFFIXES):
        raise HTTPException(400, "不允许使用该文件名后缀")
    content_bytes = content.encode("utf-8")
    # 检查→写入在 per-student 锁内执行，消除并发写入同账号的配额竞态
    lock = _get_ws_lock(s["id"])
    with lock:
        _ensure_quota(s["id"], len(content_bytes), replacing=target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _invalidate_dir_size(s["id"])
    return {"ok": True, "path": path}


@router.post("/upload")
async def upload_file(file: UploadFile, path: str = "", s: dict = Depends(get_current_student)):
    """上传文件（分块流式写入，不一次性读入内存）。

    实现要点（修复：原 await file.read() 全量读入内存，并发上传有 OOM 风险；
    配额检查→写入存在竞态，并发同账号上传可超配额）：
    - 按 1MB 分块读入并写入同目录隐藏临时文件（.part，文件树/统计均跳过），
      边写边累计大小，超 50MB 上限或配额立即中止并清理临时文件；
    - 完成后在 per-student 锁内做精确配额校验 + 原子改名落盘（锁内无 await，
      不阻塞事件循环；与 sync 端点 write_file 等互斥，消除并发竞态）。
    """
    _require_workspace_enabled(s["id"])
    if not _get_upload_enabled(s["id"]):
        raise HTTPException(403, "上传功能已被禁用")
    if not file.filename:
        raise HTTPException(400, "文件名不能为空")
    try:
        filename = safe_filename(file.filename)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # 终审修复（P1）：禁止上传隐藏元数据后缀文件名（与 write/rename 同口径，
    # 直接上传 "x.part" 即可绕过 _dir_size 用量统计 → 配额绕过、无限占盘）
    if filename.endswith(_HIDDEN_SUFFIXES):
        raise HTTPException(400, "不允许使用该文件名后缀")
    root = (BASE / s["id"]).resolve()
    dest_dir = _safe_path(s["id"], path) if path else root
    if dest_dir.exists() and not dest_dir.is_dir():
        raise HTTPException(400, "上传路径必须是目录")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = (dest_dir / filename).resolve()
    try:
        dest.relative_to(root)
    except ValueError:
        raise HTTPException(403, "路径非法")
    if dest.exists() and dest.is_dir():
        raise HTTPException(400, "目标路径是目录")

    # 临时文件与目标同目录（保证同盘原子 rename），隐藏后缀 .part
    tmp = dest.with_name(f".{dest.name}.{int(time.time_ns())}.part")
    total = 0
    lock = _get_ws_lock(s["id"])

    def _write_and_check(f, chunk):
        with lock:
            f.write(chunk)
            f.flush()
            # 配额统计包含 .part，因此已写字节不能再次作为 new_size 加上。
            _invalidate_dir_size(s["id"])
            _ensure_quota(s["id"], 0, replacing=dest)

    def _finish_upload():
        with lock:
            _invalidate_dir_size(s["id"])
            _ensure_quota(s["id"], 0, replacing=dest)
            tmp.replace(dest)
            _invalidate_dir_size(s["id"])

    import asyncio
    try:
        with tmp.open("wb") as f:
            while True:
                chunk = await file.read(_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > _UPLOAD_MAX_BYTES:
                    raise HTTPException(400, "文件大小不能超过 50MB")
                await asyncio.to_thread(_write_and_check, f, chunk)
        if total == 0:
            raise HTTPException(400, "不能上传空文件（文件大小为 0 字节）")
        await asyncio.to_thread(_finish_upload)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        _invalidate_dir_size(s["id"])

    # PPT/PPTX 文件不在此处转换。首次预览时由 PPTist 浏览器内解析（pptxtojson）
    # 高保真生成 JSON，再回传后端保存为 .pptist.json。此处仅保留原始文件供下载。
    result = {"ok": True, "path": dest.relative_to(BASE / s["id"]).as_posix()}
    return result


@router.delete("/delete", dependencies=[Depends(_limit_body)])
def delete_file(body: dict, s: dict = Depends(get_current_student)):
    """删除文件或目录。"""
    _require_workspace_enabled(s["id"])
    # 终审十三批（P3）：path 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    if not isinstance(_path_raw, str):
        raise HTTPException(400, "path 必须为字符串")
    path = _path_raw.strip()
    if not path:
        raise HTTPException(400, "path 不能为空")
    target = _safe_path(s["id"], path)
    if not target.exists():
        raise HTTPException(404, "路径不存在")

    def _unlink_with_retry(p: Path):
        """删除文件，遇到占用（Windows WinError 32）时短暂重试。"""
        import time as _time
        last_err = None
        for _ in range(3):
            try:
                p.unlink()
                return
            except PermissionError as e:
                last_err = e
                _time.sleep(0.3)
            except FileNotFoundError:
                return
        if last_err:
            raise last_err

    if target.is_dir():
        try:
            shutil.rmtree(target)
        except PermissionError:
            raise HTTPException(409, "目录中有文件正被占用（可能正在预览/播放），请关闭预览窗口后重试")
    else:
        try:
            _unlink_with_retry(target)
        except PermissionError:
            raise HTTPException(409, "文件正被占用（可能正在预览/播放），请关闭预览窗口后重试")
        # 同步清除关联的元数据文件（如 .pptist.json）
        for meta_suffix in (".pptist.json", ".syncmeta"):
            meta_path = target.with_suffix(target.suffix + meta_suffix)
            if meta_path.exists():
                try:
                    meta_path.unlink()
                except OSError:
                    pass
    _invalidate_dir_size(s["id"])
    return {"ok": True}


@router.post("/rename", dependencies=[Depends(_limit_body)])
def rename_file(body: dict, s: dict = Depends(get_current_student)):
    """重命名文件或目录。"""
    _require_workspace_enabled(s["id"])
    if not _get_upload_enabled(s["id"]):
        raise HTTPException(403, "网盘上传功能已关闭")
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
    try:
        new_name = safe_filename(new_name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    # 终审修复（P1）：禁止改名为隐藏元数据后缀（.part/.syncmeta/.lock/.pptist.json）——
    # _dir_size 统计跳过这些后缀，改名后文件从用量中消失 → 配额绕过、无限占盘
    if new_name.endswith(_HIDDEN_SUFFIXES):
        raise HTTPException(400, "不允许使用该文件名后缀")
    target = _safe_path(s["id"], path)
    if not target.exists():
        raise HTTPException(404, "路径不存在")
    new_target = target.parent / new_name
    if new_target.exists():
        raise HTTPException(400, "目标名称已存在")
    target.rename(new_target)
    return {"ok": True, "new_path": new_target.relative_to(BASE / s["id"]).as_posix()}


@router.post("/move", dependencies=[Depends(_limit_body)])
def move_file(body: dict, s: dict = Depends(get_current_student)):
    """移动文件或目录到目标目录。"""
    _require_workspace_enabled(s["id"])
    if not _get_upload_enabled(s["id"]):
        raise HTTPException(403, "网盘上传功能已关闭")
    # 终审十三批（P3）：path/dest_dir 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    _dest_raw = body.get("dest_dir", "")
    if not isinstance(_path_raw, str) or not isinstance(_dest_raw, str):
        raise HTTPException(400, "path 和 dest_dir 必须为字符串")
    path = _path_raw.strip()
    dest_dir = _dest_raw.strip()
    if not path:
        raise HTTPException(400, "path 不能为空")
    target = _safe_path(s["id"], path)
    if not target.exists():
        raise HTTPException(404, "源路径不存在")
    dest = _safe_path(s["id"], dest_dir) if dest_dir else (BASE / s["id"]).resolve()
    if not dest.exists() or not dest.is_dir():
        raise HTTPException(400, "目标目录不存在")
    # 终审九批（P3）：预检"把目录移入自身子目录/根目录移入子目录"等非法移动——
    # 原实现 shutil.move 直接抛 OSError → 未捕获 500（学生可控触发错误状态码）
    if target.is_dir() and dest.is_relative_to(target):
        raise HTTPException(400, "不能将目录移动到其自身或其子目录中")
    new_target = dest / target.name
    if new_target.exists():
        raise HTTPException(400, "目标目录中已存在同名文件")
    try:
        shutil.move(str(target), str(new_target))
    except OSError as e:
        # 兜底：其余平台相关移动失败（跨盘、权限等）转 400，不再以 500 泄露
        raise HTTPException(400, f"移动失败：{e}")
    return {"ok": True, "new_path": new_target.relative_to(BASE / s["id"]).as_posix()}


@router.get("/capacity")
def get_capacity(s: dict = Depends(get_current_student)):
    """获取网盘容量使用情况。"""
    ws = BASE / s["id"]
    quota_mb = _get_quota_mb(s["id"])
    used = _dir_size(ws)
    return {
        "used_bytes": used,
        "used_mb": round(used / (1024 * 1024), 2),
        "quota_mb": quota_mb,
        "usage_pct": round(used / (quota_mb * 1024 * 1024) * 100, 1) if quota_mb > 0 else 0,
    }


@router.post("/mkdir", dependencies=[Depends(_limit_body)])
def mkdir(body: dict, s: dict = Depends(get_current_student)):
    """创建目录。"""
    _require_workspace_enabled(s["id"])
    if not _get_upload_enabled(s["id"]):
        raise HTTPException(403, "网盘上传功能已关闭")
    # 终审十三批（P3）：path 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    if not isinstance(_path_raw, str):
        raise HTTPException(400, "path 必须为字符串")
    path = _path_raw.strip()
    if not path:
        raise HTTPException(400, "path 不能为空")
    target = _safe_path(s["id"], path)
    # 终审修复：mkdir 无深度限制——Windows MAX_PATH(260) 下超深路径抛 OSError
    # 未捕获转 500（学生可控）；与 _tree 的文件树 64 层上限对齐
    if len(target.relative_to(BASE / s["id"]).parts) > 64:
        raise HTTPException(400, "目录层级过深（上限 64 层）")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise HTTPException(400, f"创建目录失败：{e}")
    return {"ok": True}


@router.get("/raw")
def raw_file(token: str = Query(...), fp: str = Query(""), dl: bool = Query(False)):
    """公开文件访问。token 做认证（10分钟有效），fp 单独传递避免中文编码问题。

    dl=True 时使用 attachment 强制下载；默认使用 inline 以便在浏览器/iframe 中预览。"""
    try:
        payload = parse_signed_token("raw", token)
    except ValueError as e:
        raise HTTPException(403, str(e))
    student_id, ts, token_fp = payload.get("s"), payload.get("t"), payload.get("fp")
    if not all([student_id, ts, token_fp]):
        raise HTTPException(403, "token 不完整")
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        raise HTTPException(403, "token 时间非法")
    if token_fp != fp:
        raise HTTPException(403, "token 与文件不匹配")
    # 修复（P2）：token 只允许过去时间窗口——原 abs(now - ts) > 600 会把
    # 未来 10 分钟内签发的 token 也放行（clock skew 容忍可被滥用来伪造"未来
    # 签发"的链接），改为严格 0 ≤ now - ts ≤ 600：过期或未来时间一律拒绝
    if not (0 <= time.time() - ts <= 600):
        raise HTTPException(403, "预览链接已过期")
    # 签名 token 已验证（HMAC + 时效），无需额外检查 workspace 启用状态
    target = _safe_path(student_id, fp)
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "文件不存在")
    filename = target.name
    ext = Path(fp).suffix.lower()
    text_exts = {".txt", ".py", ".java", ".c", ".cpp", ".h", ".css", ".js", ".html", ".xml", ".json", ".csv", ".log", ".md", ".sql", ".sh", ".bat", ".ini", ".cfg", ".conf", ".properties"}
    if ext in text_exts:
        # 终审四批（P3）：文本预览内存分级——原实现全量读入（配额内最大文件
        # 可达百 MB 级，多学生并发预览时内存压力大）。>8MB 的文件：下载场景改走
        # FileResponse 流式（不占内存），inline 预览只读前 8MB 并追加截断提示。
        try:
            _st_size = target.stat().st_size
        except OSError:
            raise HTTPException(404, "文件不存在")
        _TEXT_PREVIEW_LIMIT = 8 * 1024 * 1024
        _preview_truncated = False
        if _st_size > _TEXT_PREVIEW_LIMIT:
            _vfd = _open_checked_fd(target)
            os.close(_vfd)
            mime = safe_preview_media_type(target.name) or "text/plain"
            security_headers = preview_security_headers(target.name)
            if dl:
                return FileResponse(
                    str(target), media_type=mime,
                    headers={**security_headers, "Content-Disposition": _safe_content_disposition(filename, attachment=True)},
                )
            fd = _open_checked_fd(target)
            try:
                with os.fdopen(fd, "rb") as fh:
                    content = fh.read(_TEXT_PREVIEW_LIMIT)
            except OSError:
                raise HTTPException(404, "文件不存在")
            _preview_truncated = True
            probe = content[: 64 * 1024]
        else:
            # 终审修复（P2-17）：TOCTOU 校验——经 _open_checked_fd 打开并 fstat
            # 比对后经 fd 读取，原 read_bytes 按路径直接读（校验与读取之间可被替换）
            fd = _open_checked_fd(target)
            probe = b""
            try:
                with os.fdopen(fd, "rb") as fh:
                    # 终审修复（P2-13）：charset_normalizer 对全量内容做统计探测，
                    # MB 级文本文件会吃满单核 CPU——只喂前 64KB 样本探测编码，
                    # 确定编码后再全量读取解码（内容仍需全量读入以完整返回）。
                    probe = fh.read(64 * 1024)
                    content = probe + fh.read()
            except OSError:
                raise HTTPException(404, "文件不存在")
        mime = safe_preview_media_type(target.name) or "text/plain"
        security_headers = preview_security_headers(target.name)
        if not content:
            from fastapi.responses import Response
            return Response(
                content=b"", media_type=f"{mime}; charset=utf-8",
                headers={**security_headers, "Content-Disposition": _safe_content_disposition(filename, attachment=dl)},
            )
        from charset_normalizer import from_bytes
        detected = from_bytes(probe).best()
        detected_enc = detected.encoding if detected else None
        if detected_enc is None:
            try:
                content.decode("utf-8")
                detected_enc = "utf-8"
            except UnicodeDecodeError:
                try:
                    content.decode("gbk")
                    detected_enc = "gbk"
                except UnicodeDecodeError:
                    detected_enc = "utf-8"
        if detected_enc.lower() != "utf-8":
            # 终审修复：探测样本仅 64KB，全文混合编码时 decode 可能失败
            # （编码检测误判）→ 未捕获 500；失败后回退 utf-8/gbk 链再试
            try:
                content = content.decode(detected_enc).encode("utf-8")
            except (UnicodeDecodeError, LookupError):
                try:
                    content = content.decode("utf-8")
                except UnicodeDecodeError:
                    content = content.decode("gbk")
                content = content.encode("utf-8")
        # 终审四批（P3）：截断提示在编码探测/转换之后拼接——原文为 ASCII 等
        # 单字节编码时，提示（UTF-8 多字节）若在转换前拼入会导致 decode 失败
        if _preview_truncated:
            content += "\n\n...（文件过大，仅预览前 8MB，完整内容请下载查看）\n".encode("utf-8")
        from fastapi.responses import Response
        return Response(
            content=content, media_type=f"{mime}; charset=utf-8",
            headers={**security_headers, "Content-Disposition": _safe_content_disposition(filename, attachment=dl)},
        )
    mime = safe_preview_media_type(target.name) or "application/octet-stream"
    security_headers = preview_security_headers(target.name)
    # JitViewer/浏览器内联预览时不应带 Content-Disposition，
    # 否则 JitViewer 的 fetchWithProxy 会因该头无法正确检测文件格式
    # （"未获取到数据，可能文件格式不正确或文件已损坏"）。
    # 仅 dl=True（显式下载）时添加 Content-Disposition。
    if dl:
        cd_header = _safe_content_disposition(filename, attachment=True)
        # 终审修复（P2-17）：FileResponse 内部自行打开文件无法挂 fd——返回前
        # 先经 _open_checked_fd 校验一次身份（dev/ino），压缩"校验→实际读取"
        # 之间的替换窗口（残余窗口极小，见 _open_checked_fd 注释）
        _vfd = _open_checked_fd(target)
        os.close(_vfd)
        return FileResponse(
            str(target), media_type=mime,
            headers={**security_headers, "Content-Disposition": cd_header},
        )
    # 终审修复（P2-17）：同上，inline 预览路径返回前同样校验一次
    _vfd = _open_checked_fd(target)
    os.close(_vfd)
    return FileResponse(str(target), media_type=mime, headers=security_headers)


@router.get("/preview-url")
def preview_url(path: str, s: dict = Depends(get_current_student)):
    """获取文件预览信息（JitViewer 前端渲染，无需外部服务）。"""
    _require_workspace_enabled(s["id"])
    target = _safe_path(s["id"], path)
    if not target.exists():
        raise HTTPException(404, "文件不存在")
    token = _make_raw_token(s["id"], path)
    base = _get_public_base()
    raw_url = f"{base}/student/workspace/raw?token={token}&fp={urllib.parse.quote(path, safe='/')}&fullfilename={urllib.parse.quote(Path(path).name)}"
    return {"url": raw_url, "mode": "jit-viewer", "filename": Path(path).name}


# ── PPTist 集成接口 ──────────────────────────────────

@router.get("/pptist-data")
def get_pptist_data(path: str, s: dict = Depends(get_current_student)):
    """获取 PPTist JSON 数据（用于预览/编辑）。

    若 JSON 不存在或为旧版本（缺少 _v 标记），返回 404，
    前端会自动传入原始 PPTX URL 让 PPTist 浏览器内高保真解析。"""
    _require_workspace_enabled(s["id"])
    target = _safe_path(s["id"], path)
    json_path = target.with_suffix(target.suffix + ".pptist.json")

    if not json_path.exists():
        raise HTTPException(404, "PPTist 数据尚未生成，请预览此文件以自动解析")

    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:
        raise HTTPException(500, "PPTist 数据读取失败，请删除此文件并重新上传")

    # 旧版本数据（python-pptx 生成的，缺少 _v）→ 拒绝使用，触发浏览器重新解析
    if data.get("_v") != PPTIST_DATA_VERSION:
        raise HTTPException(404, "PPTist 数据版本过旧，请预览此文件以重新解析")

    return {"ok": True, "data": data}


# PPTist 数据文件大小上限（V4.4.6 修复 P1：.pptist.json 属隐藏后缀不计入
# 配额统计，此前无大小限制，学生可循环写入任意大 JSON 绕配额并占磁盘）。
_PPTIST_MAX_BYTES = 10 * 1024 * 1024


@router.post("/pptist-save", dependencies=[Depends(_limit_body)])
def save_pptist_data(body: dict, s: dict = Depends(get_current_student)):
    """保存 PPTist 编辑后的 JSON 数据。"""
    _require_workspace_enabled(s["id"])
    # 终审十三批（P3）：path 类型防护（非字符串 → 400，原 .strip() 抛 500）
    _path_raw = body.get("path", "")
    if not isinstance(_path_raw, str):
        raise HTTPException(400, "path 必须为字符串")
    path = _path_raw.strip()
    if not path:
        raise HTTPException(400, "path 不能为空")
    data = body.get("data")
    # 终审四批（P2/P3）：非 dict 的 data（list/str/数字）此前直接 data["_v"]=...
    # 抛 TypeError → 500；改为显式 400
    if not isinstance(data, dict):
        raise HTTPException(400, "data 必须是对象")
    if not data:
        raise HTTPException(400, "data 不能为空")
    # 终审四批（P2）：尊重上传开关——上传被禁用时 PPTist 保存同样拒绝
    # （此前仅检查网盘总开关，上传开关为关闭状态时仍可写入任意大小数据）
    if not _get_upload_enabled(s["id"]):
        raise HTTPException(403, "文件上传已被禁用")
    # V4.4.6（P1）：序列化后限制大小（≤10MB）——超过即拒绝，防绕配额占磁盘
    data["_v"] = PPTIST_DATA_VERSION
    payload = json.dumps(data, ensure_ascii=False)
    payload_bytes = len(payload.encode("utf-8"))
    if payload_bytes > _PPTIST_MAX_BYTES:
        raise HTTPException(413, "PPTist 数据过大（最大 10MB），请精简后保存")
    target = _safe_path(s["id"], path)
    # 终审四批（P2）：原文件必须存在——.pptist.json 属隐藏后缀（_dir_size 不统计），
    # 此前对任意 path（即使无对应 PPT 文件）可循环写入 ≤10MB 文件且无配额/数量
    # 上限，学生可无限放大直到占满后端磁盘。现在要求 path 指向真实存在的文件，
    # 并通过 _ensure_quota 将本次写入计入配额（_ensure_quota 的 current_used
    # 虽不含隐藏后缀文件，但每次保存都会把新写入字节计入 projected 比较，
    # 多次保存不同文件会累积触发配额，替换保存时 replacing 扣减旧文件大小）。
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "原文件不存在")
    json_path = target.with_suffix(target.suffix + ".pptist.json")
    # 终审五批（P1）：配额检查与写入持 per-student 锁（与 write_file/上传一致）——
    # 并发保存时配额检查→写入存在 TOCTOU 窗口，锁消除竞态放大
    lock = _get_ws_lock(s["id"])
    with lock:
        _ensure_quota(s["id"], payload_bytes, replacing=json_path)
        json_path.write_text(payload, encoding="utf-8")
    _invalidate_dir_size(s["id"])
    return {"ok": True, "path": path}


@router.get("/pptist-info")
def get_pptist_info(path: str, s: dict = Depends(get_current_student)):
    """检查文件是否有 PPTist JSON 数据，返回预览信息。"""
    _require_workspace_enabled(s["id"])
    target = _safe_path(s["id"], path)
    ext = Path(path).suffix.lower()
    if ext not in (".ppt", ".pptx"):
        raise HTTPException(400, "仅 PPT/PPTX 文件支持 PPTist 预览")
    json_path = target.with_suffix(target.suffix + ".pptist.json")
    has_pptist = json_path.exists()
    # 原始文件下载 URL
    token = _make_raw_token(s["id"], path)
    base = _get_public_base()
    raw_url = f"{base}/student/workspace/raw?token={token}&fp={urllib.parse.quote(path, safe='/')}&fullfilename={urllib.parse.quote(Path(path).name)}&dl=1"
    return {
        "ok": True,
        "has_pptist": has_pptist,
        "original_url": raw_url,
        "filename": Path(path).name,
    }


# ── 生成媒体清理 ──
# 学生在前端删除历史记录时调用此接口同步删除工作区中的实际文件，
# 也可在切换界面/清除结果时批量清理，防止生成文件无限制堆积。
# V4.4.6（轻微项）：补 videos 映射——文档注释声明支持 "videos" 但映射缺失，
# 前端传 "videos" 时静默无事发生。
GENERATED_SUBDIRS = ["generated_images", "generated_audio", "generated_videos"]
CATEGORY_MAP = {
    "images": "generated_images",
    "audio": "generated_audio",
    "videos": "generated_videos",
}


@router.post("/cleanup-generated", dependencies=[Depends(_limit_body)])
def cleanup_generated_media(body: dict, s: dict = Depends(get_current_student)):
    """清理 AI 生成的媒体文件。

    支持两种模式：
    1. paths: [\"generated_images/img_xxx.png\", ...] — 删除指定文件
    2. category: \"images\" | \"videos\" | \"audio\" | \"all\" — 清理整个类别目录

    当 path 尝试穿越到 generated_* 目录之外时，安全拒绝。
    """
    _require_workspace_enabled(s["id"])
    paths = body.get("paths") or []
    category = str(body.get("category", "")).strip()

    deleted = []
    errors = []

    # ── 模式 1：按路径删除 ──
    # ⚠️ 路径穿越三重防护：
    #   1. _safe_path 解析路径 → 拒绝逃逸学生 workspace 根目录
    #   2. 检查解析后的真实路径是否位于 generated_* 子目录下（而非仅检查字符串前缀）
    #   3. 仅允许删除文件，拒绝目录
    if paths:
        for p in paths:
            p_str = str(p).replace("\\", "/").lstrip("/")
            try:
                t = _safe_path(s["id"], p_str)
            except HTTPException:
                errors.append(f"路径非法: {p_str}")
                continue
            # 用解析后的真实路径做归属检查，彻底杜绝 ../ 绕过
            root = (BASE / s["id"]).resolve()
            try:
                rel_resolved = str(t.resolve().relative_to(root).as_posix())
            except ValueError:
                errors.append(f"路径穿越拒绝: {p_str}")
                continue
            if not any(
                rel_resolved == sd or rel_resolved.startswith(sd + "/")
                for sd in GENERATED_SUBDIRS
            ):
                errors.append(f"拒绝删除非生成目录文件: {p_str}")
                continue
            if not t.is_file():
                errors.append(f"仅支持删除文件: {p_str}")
                continue
            try:
                t.unlink()
                deleted.append(p_str)
            except OSError as e:
                errors.append(f"{p_str}: {e}")

    # ── 模式 2：按类别清理 ──
    if category:
        if category == "all":
            subdirs = list(GENERATED_SUBDIRS)
        else:
            sd = CATEGORY_MAP.get(category)
            subdirs = [sd] if sd else []

        root = BASE / s["id"]
        for sd in subdirs:
            d = (root / sd).resolve()
            if not d.exists():
                continue
            # 安全检查
            try:
                d.relative_to(root.resolve())
            except ValueError:
                errors.append(f"路径穿越拒绝: {sd}")
                continue
            for f in list(d.iterdir()):
                if not f.is_file():
                    continue
                try:
                    f.unlink()
                    deleted.append(f"{sd}/{f.name}")
                except OSError as e:
                    errors.append(f"{sd}/{f.name}: {e}")

    if deleted:
        _invalidate_dir_size(s["id"])
    return {"ok": True, "deleted": len(deleted), "errors": errors[:20]}


def _get_public_base() -> str:
    from config import settings
    if settings.PUBLIC_BASE_URL:
        return settings.PUBLIC_BASE_URL.rstrip("/")
    # 返回空字符串 → 生成相对路径 URL，浏览器自动使用当前访问域名
    # 避免 localhost 硬编码导致其他机器无法预览/下载
    return ""
