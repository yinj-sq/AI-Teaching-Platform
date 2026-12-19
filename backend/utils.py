"""工具函数：邀请码、API Key、班级缩写。"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

SAFE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 排除 0/O/I/L/1

# 邀请码总长上限 30（student_auth.login 的校验值）；固定前后缀占 11 字符
# （"INV-" + "-" + 6 位随机码），留给班级缩写段 19 字符。
INVITE_CODE_MAX_LEN = 30
_ABBR_MAX_LEN = INVITE_CODE_MAX_LEN - len("INV-") - 1 - 6

# 简易拼音首字母映射（覆盖常见专业用字）
# 终审七批（P3）：去掉字面重复键（工/数/理/化 各出现两次、值相同）——dict
# 字面量里的重复键被后者静默覆盖，虽不改变行为，但会掩盖将来"两次映射到
# 不同字母"的笔误（Python 不报错，只保留最后一个）。
_PINYIN_INITIALS = {
    "计": "J", "科": "K", "软": "R", "件": "J", "工": "G", "程": "C",
    "人": "R", "智": "Z", "能": "N", "数": "S", "据": "J",
    "信": "X", "息": "X", "电": "D", "子": "Z", "通": "T", "网": "W",
    "络": "L", "安": "A", "全": "Q", "机": "J", "械": "X", "自": "Z",
    "动": "D", "化": "H", "土": "T", "木": "M", "建": "J", "筑": "Z",
    "经": "J", "济": "J", "管": "G", "理": "L", "金": "J", "融": "R",
    "外": "W", "国": "G", "语": "Y", "英": "Y", "汉": "H", "中": "Z",
    "文": "W", "学": "X", "物": "W",
    "生": "S", "命": "M", "医": "Y", "法": "F", "律": "L", "教": "J",
    "育": "Y", "艺": "Y", "术": "S", "美": "M", "体": "T", "音": "Y",
    "高": "G", "新": "X", "班": "B", "级": "J", "年": "N",
}


def class_abbr(class_name: str) -> str:
    """班级名称→缩写：'计科2101' → 'JK2101'。"""
    letters = []
    digits = []
    for ch in class_name:
        if ch.isdigit():
            digits.append(ch)
        elif re.match(r"[A-Za-z]", ch):
            letters.append(ch.upper())
        elif ch in _PINYIN_INITIALS:
            letters.append(_PINYIN_INITIALS[ch])
    if not letters:
        letters = ["X"]
    return "".join(letters) + "".join(digits)


def rmtree_force(path, *, onerror_retries: int = 2) -> None:
    """删除目录树，兼容 Windows 只读文件/目录（attrib +R）。

    shutil.rmtree 遇到带只读属性的文件/目录会抛 PermissionError（WinError 5）。
    这类只读并非用户有意保护——网盘同步工具（OneDrive/坚果云）、zip/rar 解包
    继承、学生手工设置等都会添加只读位；作业删除/学生网盘级联删除因此 500 的
    根因即在此。实现：先尝试正常 rmtree；PermissionError 时递归清除只读位
    （文件与目录统一改为可写再删除），重试；仍失败抛原始异常。
    """
    for attempt in range(onerror_retries + 1):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            # 目标不存在：调用方已前置 exists() 校验；此处视为"已删除"幂等返回
            return
        except PermissionError:
            if attempt == onerror_retries:
                raise
            # 兜底：清除只读位（自上而下遍历，先文件后目录）
            for root, dirs, files in os.walk(path, topdown=True):
                for name in files:
                    fp = os.path.join(root, name)
                    try:
                        os.chmod(fp, stat.S_IWRITE)
                    except OSError:
                        pass
                for d in dirs:
                    dp = os.path.join(root, d)
                    try:
                        os.chmod(dp, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                    except OSError:
                        pass


def unlink_force(path) -> None:
    """删除单个文件，兼容 Windows 只读属性（与 rmtree_force 同名根因）。"""
    try:
        os.unlink(path)
    except PermissionError:
        try:
            os.chmod(path, stat.S_IWRITE)
        except OSError:
            pass
        os.unlink(path)


def random_code(n: int = 6) -> str:
    return "".join(secrets.choice(SAFE_CHARS) for _ in range(n))


def gen_invite_code(class_name: str) -> str:
    """生成班级邀请码：INV-{班级缩写}-{6 位随机码}。

    V5.1.1 修复：缩写段截断到 19 字符，保证总长 ≤30——学生登录端点按
    `len(invite_code) > 30` 拒绝（student_auth.login），而班级名含较多
    英文/数字时缩写可达 25 字符以上（如 "Computer Science 2026 Class 1"
    → 36 字符邀请码）。此前教师可正常建班、正常生成并导出邀请码，学生
    输入完全正确的邀请码却被 400 "学号或邀请码长度超出限制" 拒绝，且提示
    指向学生输入、教师无从排查。唯一性不受影响：随机段 6 位 + 库内唯一
    索引 + _unique_invite 的重试已保证。
    """
    return f"INV-{class_abbr(class_name)[:_ABBR_MAX_LEN]}-{random_code(6)}"


def gen_api_key() -> str:
    return "sk-ant-" + secrets.token_hex(16)


def mask_key(k: str) -> str:
    if not k:
        return "****"
    if len(k) <= 8:
        return k[:2] + "****"
    return k[:4] + "****" + k[-4:]


async def read_upload_limited(file, max_bytes: int) -> bytes:
    """读取上传文件并限制大小（V4.4.6 修复 P1：此前 `await file.read()` 全量
    读入内存后才检查大小，超大文件可直接耗空后端内存——尤其仅管理员可触达的
    学生导入/附件上传场景）。边读边计数，超限抛 HTTPException(413)。
    返回完整文件内容（字节）。"""
    from fastapi import HTTPException
    total = 0
    chunks = []
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(413, f"文件过大（最大 {max_bytes // (1024 * 1024)}MB）")
        chunks.append(chunk)
    return b"".join(chunks)


def _peer_in_trusted(peer: str, trusted) -> bool:
    """判断对端 IP 是否命中可信代理白名单（支持单个 IP 与 CIDR 网段）。

    V4.4.5 修复：TRUSTED_PROXY_IPS 此前仅支持精确匹配——Docker Compose 部署时
    nginx 与后端分属独立容器，后端看到的对端恒为 nginx 容器 IP（172.x），精确
    匹配 127.0.0.1 必然失配，导致限流/审计/metrics 白名单三处同时失效。现在
    支持 CIDR（如 172.28.0.0/16），配合 compose 固定 nginx 容器 IP 使用。
    V4.4.8 修复（P2）：IPv4-mapped IPv6（::ffff:127.0.0.1）此前靠精确字符串
    匹配必然失配——Python 的双栈监听下对端地址可能就是 mapped 形式，白名单
    里的 127.0.0.1/::1 全都不命中，可信代理校验失效（限流/审计/metrics 白
    名单三处受影响）。改用 ipaddress 归一化比较：mapped 形式的 IPv6 等价于
    对应 IPv4 字面量，双向归一后比较。
    """
    if not peer or peer in ("unknown", "none"):
        return False
    try:
        import ipaddress
        ip_obj = ipaddress.ip_address(peer)
        if ip_obj.version == 6 and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped  # ::ffff:127.0.0.1 → 127.0.0.1
    except ValueError:
        return False
    for c in trusted:
        if "/" in c:
            try:
                if ip_obj in ipaddress.ip_network(c, strict=False):
                    return True
            except ValueError:
                continue
        else:
            try:
                t_obj = ipaddress.ip_address(c)
                if t_obj.version == 6 and t_obj.ipv4_mapped is not None:
                    t_obj = t_obj.ipv4_mapped
                if ip_obj == t_obj:
                    return True
            except ValueError:
                continue
    return False


def get_client_ip(request) -> str:
    """获取客户端真实 IP（可信代理校验版）。

    仅当直连来源（request.client.host）位于 TRUSTED_PROXY_IPS 白名单内时，
    才采信 X-Real-IP / X-Forwarded-For。按文档部署时 nginx 与后端同机，
    来源恒为 127.0.0.1（默认可信）且 nginx 强制覆盖 X-Real-IP（客户端无法
    伪造）；直连 8000 端口的外部客户端伪造的 IP 头被忽略、回退 socket 地址，
    限流键与用量审计的 IP 无法被绕过。nginx 部署在另一台机器时，需将
    nginx 地址加入 TRUSTED_PROXY_IPS（逗号分隔，支持单个 IP 或 CIDR 网段，
    如 192.168.1.10 或 172.28.0.0/16）。
    """
    try:
        from config import settings
        trusted = {t.strip().lower()
                   for t in (settings.TRUSTED_PROXY_IPS or "").split(",") if t.strip()}
    except Exception:
        trusted = {"127.0.0.1", "::1"}
    peer = (request.client.host if request.client else "unknown") or "unknown"
    if _peer_in_trusted(peer.lower(), trusted):
        real = request.headers.get("X-Real-IP")
        if real:
            return real.strip()
        forwarded = request.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return peer


def utcnow() -> datetime:
    """当前 UTC 时间（naive，供 MongoDB TTL 索引字段使用）。

    时区约定：MongoDB 的 TTL（expireAfterSeconds）清理线程按 **UTC 时钟**比较
    文档时间字段。若写入本地时间（如 CST UTC+8），TTL 清理会偏差 8 小时——
    例如限流计数（expires_at=now+60s）在 CST 下要等 8 小时后才被清理，
    学生会被永久限流。因此所有 TTL 相关字段必须写 UTC 时间。
    展示类字段（created_at 等）保持服务器本地时间（业务时区 = Asia/Shanghai）。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ── 部署形态判定（worker 数）─────────────────────────────────────────────
# 终审七批（P1）：worker 数此前在三处各自实现且只读 os.environ
# （gunicorn_conf.py / cache._multi_worker_deployed / proxy_common._worker_count）。
# deploy/.env 里的 COLLAB_MODE / WEB_CONCURRENCY 只有在这些路径才进入环境变量：
# Docker（compose env_file 整体注入）、NSSM（AppEnvironmentExtra）、systemd
# （Environment=）、start.bat（自行解析 .env 后 set，子进程继承）。剩下两处缺口：
#   ① setup.sh：直接 exec gunicorn，从不导出 .env——脚本注释承诺的"deploy/.env
#      设 COLLAB_MODE=multi 后再调 WEB_CONCURRENCY"恒得 1 worker，且 .env 里调大的
#      UPSTREAM_TIMEOUT 读不到（gunicorn 仍按 330s 杀 worker，长 AI 请求被掐断）；
#   ② NSSM：文档让把 --workers 改成 6 但未要求同步设 WEB_CONCURRENCY，
#      _worker_count() 按缺省 4 均摊全局并发/QPS/TPM → 上游配额超发 50%。
# 统一到本函数：环境变量优先，回退直接解析 deploy/.env（不依赖 pydantic，
# 可被 gunicorn 配置阶段安全调用）。worker 数在进程生命周期内不变，故做进程级
# 缓存——本函数位于 cache.get / 上游限流的热路径，不能每次读盘。
_ENV_FILE_PATH = Path(__file__).resolve().parent.parent / "deploy" / ".env"
_DEPLOY_ENV_CACHE: dict[str, int] = {}


def _env_or_dotenv(name: str) -> str:
    """读取部署变量：环境变量优先，回退 deploy/.env 文件。

    行内注释按 python-dotenv 口径处理（未加引号的值中 `#` 之后视为注释），
    与 pydantic-settings 读取同一文件的结果保持一致。
    """
    import os as _os
    val = _os.environ.get(name)
    if val is not None and val.strip():
        return val.strip()
    try:
        for raw in _ENV_FILE_PATH.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() != name:
                continue
            return value.split("#", 1)[0].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def deployment_worker_count() -> int:
    """当前部署的 worker 进程数（全局并发/QPS/TPM 额度按此均摊）。

    判定与 gunicorn_conf.py 同源：COLLAB_MODE=single（默认，含空值）→ 1；
    其余 → WEB_CONCURRENCY 或 WORKERS（1..16 截断，非法/缺省回退 4）。
    结果缓存在进程内（worker 数由启动参数决定，运行期不变）；测试可调用
    reset_deployment_cache() 使其重新判定。
    """
    cached = _DEPLOY_ENV_CACHE.get("workers")
    if cached is not None:
        return cached
    mode = (_env_or_dotenv("COLLAB_MODE") or "single").lower()
    if mode == "single":
        workers = 1
    else:
        raw = _env_or_dotenv("WEB_CONCURRENCY") or _env_or_dotenv("WORKERS")
        if not raw:
            workers = 4
        else:
            try:
                workers = max(1, min(int(raw), 16))
            except ValueError:
                workers = 4
    _DEPLOY_ENV_CACHE["workers"] = workers
    return workers


def reset_deployment_cache() -> None:
    """清除部署形态缓存（仅测试/配置热更新场景使用）。"""
    _DEPLOY_ENV_CACHE.clear()


def safe_name(s: str) -> str:
    """返回安全的文件名：移除路径分隔符、当前/上级目录引用和控制字符。"""
    import re
    # 统一路径分隔符
    cleaned = str(s).replace("\\", "/")
    # 移除所有路径成分，只保留最后的文件名
    cleaned = cleaned.rsplit("/", 1)[-1]
    # 替换 Windows/Linux 非法文件名字符
    cleaned = re.sub(r'[\\/*?:"<>|]', "_", cleaned)
    # 移除控制字符
    cleaned = re.sub(r'[\x00-\x1f\x7f]', '', cleaned)
    # 去除首尾空格和点（Windows 不允许以点或空格结尾）
    cleaned = cleaned.strip(". ")
    # 如果清理后为空，使用默认名
    if not cleaned:
        cleaned = "unnamed"
    return cleaned[:50]


def safe_filename(filename: str) -> str:
    """返回不含路径成分的安全文件名；非法时抛 ValueError。"""
    raw = str(filename or "").replace("\\", "/")
    name = raw.rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."}:
        raise ValueError("文件名不能为空")
    if "\x00" in name or any(ord(c) < 32 for c in name):
        raise ValueError("文件名包含非法控制字符")
    if any(c in name for c in '/\\:*?"<>|'):
        raise ValueError("文件名包含非法字符")
    if name.endswith((".", " ")):
        raise ValueError("文件名不能以点或空格结尾")
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    }
    # 终审十七批（P3）：以「第一个点之前的主名段」判保留名——原用 Path.stem
    # 只去掉最后一个扩展名，"con.tar.gz"/"aux.any.thing" 漏检放行，
    # Windows 上写盘必然 PermissionError/OSError → 500。
    if name.split(".", 1)[0].upper() in reserved:
        raise ValueError("文件名为系统保留名称")
    # V5.0（P2-7）：限制总长——文件名 255 + 长路径前缀（网盘
    # data/workspaces/<24位hex>/下载/… 可达 60+ 字符）会触发 Windows
    # MAX_PATH（260，未启用 LongPathsEnabled 时）OSError → 500；
    # 截断保留扩展名（超长扩展名截 8 字符兜底）
    if len(name) > 200:
        ext = name.rsplit(".", 1)[-1] if "." in name else ""
        if len(ext) > 8:
            ext = ext[:8]
        stem = name[: -(len(ext) + 1)] if ext else name
        name = stem[:190] + (f".{ext}" if ext else "")
    return name


def _signed_payload_bytes(scope: str, payload: dict) -> bytes:
    body = {k: v for k, v in payload.items() if k != "h"}
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"{scope}|{canonical}".encode("utf-8")


def make_signed_token(scope: str, payload: dict) -> str:
    """生成带服务端密钥的短期访问 token。"""
    from config import settings
    body = dict(payload)
    sig = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        _signed_payload_bytes(scope, body),
        hashlib.sha256,
    ).hexdigest()[:32]
    body["h"] = sig
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_signed_token(scope: str, token: str) -> dict:
    """解析并验证 HMAC token，失败时抛 ValueError。"""
    from config import settings
    try:
        padded = token + "=" * (4 - len(token) % 4) if len(token) % 4 else token
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception as exc:
        raise ValueError("token 无效") from exc
    if not isinstance(payload, dict):
        raise ValueError("token 无效")
    sig = str(payload.get("h", ""))
    if not sig:
        raise ValueError("token 不完整")
    expected = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        _signed_payload_bytes(scope, payload),
        hashlib.sha256,
    ).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected):
        raise ValueError("签名无效")
    return payload


MIME_MAP = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif", ".svg": "image/svg+xml",
    ".ofd": "application/ofd", ".mkv": "video/x-matroska", ".flv": "video/x-flv",
    ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".zip": "application/zip", ".rar": "application/x-rar-compressed",
    ".txt": "text/plain", ".md": "text/markdown",
    ".py": "text/x-python", ".js": "text/javascript", ".html": "text/html",
    ".css": "text/css", ".json": "application/json", ".xml": "application/xml",
    ".csv": "text/csv",
}

# 浏览器可直接执行的主动内容。学生文件与教师后台同源，若按原始 MIME
# 内联返回 HTML/SVG，恶意文件可读取 localStorage 中的登录令牌。
_ACTIVE_CONTENT_EXTENSIONS = {
    ".html", ".htm", ".xhtml", ".svg", ".xml", ".js", ".mjs",
}


def mime_type(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return MIME_MAP.get(f".{ext}", "application/octet-stream")


def safe_preview_media_type(filename: str) -> str:
    """返回适合不可信文件预览的 MIME，主动内容一律按纯文本提供。"""
    if Path(filename).suffix.lower() in _ACTIVE_CONTENT_EXTENSIONS:
        return "text/plain"
    return mime_type(filename)


def preview_security_headers(filename: str) -> dict[str, str]:
    """不可信文件响应的安全头，阻止 MIME 嗅探和主动内容执行。"""
    headers = {"X-Content-Type-Options": "nosniff"}
    if Path(filename).suffix.lower() in _ACTIVE_CONTENT_EXTENSIONS:
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'"
        )
    return headers


# V5.3：端点后缀 → 协议标识 单一数据源（长后缀在前，按序匹配）。
# proxy_common / model_sync / proxy_chat / proxy_passthrough 共用，
# 避免多份列表漂移（此前 /responses 未收录，完整端点 URL 被二次拼接出错误路径）。
ENDPOINT_PROTOCOL_MAP: tuple[tuple[str, str], ...] = (
    ("/chat/completions", "openai"),
    ("/completions", "openai"),
    ("/messages", "anthropic"),
    ("/responses", "openai_responses"),
    ("/images/generations", "images_generations"),
    ("/images/edits", "images_edits"),
    ("/audio/speech", "audio_speech"),
    ("/audio/transcriptions", "audio_transcriptions"),
    ("/music_generation", "minimax_music"),
    ("/music_cover_preprocess", "minimax_music"),
    ("/music_cover", "minimax_music"),
    ("/videos", "videos"),
    ("/embeddings", "embeddings"),
)
KNOWN_ENDPOINT_SUFFIXES = tuple(s for s, _ in ENDPOINT_PROTOCOL_MAP)


def detect_endpoint_protocol(url: str) -> str | None:
    """按 URL 路径后缀识别端点协议；未知返回 None。

    V5.3：统一改用 urlparse().path 判定——此前的 str.endswith 会被查询串
    破坏（Azure 风格 ?api-version=... 的完整端点 URL 漏判后二次拼接）。
    """
    path = (urlparse(url or "").path or "").rstrip("/")
    for suffix, proto in ENDPOINT_PROTOCOL_MAP:
        if path.endswith(suffix):
            return proto
    return None


def strip_known_endpoint(url: str) -> str:
    """剥掉已知端点后缀返回 base（带查询串/锚点时原样返回，避免误伤）。"""
    u = (url or "").rstrip("/")
    parsed = urlparse(u)
    if parsed.query or parsed.fragment:
        return u
    for suffix, _ in ENDPOINT_PROTOCOL_MAP:
        if (parsed.path or "").endswith(suffix):
            return u[: -len(suffix)].rstrip("/")
    return u


def effective_chat_protocol(url: str, api_format: str = "openai") -> str:
    """对话场景的有效协议：URL 后缀（openai/anthropic/openai_responses）优先于
    声明的 api_format；后缀非对话类（图片/音频/视频等）或未知时回退声明值。"""
    proto = detect_endpoint_protocol(url)
    if proto in ("openai", "anthropic", "openai_responses"):
        return proto
    return api_format

# 终审二十一批：上游 HTTP 请求统一 User-Agent——部分模型中转站（如 Cloudflare
# 托管的网关）按 UA 黑名单拦截库默认标识（python-httpx/x.x → 403 error code 1010，
# 实测 TaBiAI 站点），桌面客户端可通而服务端被拦。所有上游客户端（共享池与
# 模型同步）统一携带主流浏览器 UA；如需自定义为站点可识别的 UA，改此处即可。
UPSTREAM_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/126.0.0.0 Safari/537.36")


VERSION_PREFIXES = ("/v1", "/v2", "/v3", "/v4", "/api/paas/v4", "/api/v3",
                    "/compatible-mode/v1", "/anthropic", "/v1beta/openai")
# 兼容旧名（V5.3 起公开导出为 VERSION_PREFIXES；proxy_common 已改为直接导入）
_VERSION_PREFIXES = VERSION_PREFIXES


# V5.1：上游「客户端标识」预设。部分第三方中转站只放行特定客户端（Claude Code /
# Codex 专用渠道），按 User-Agent 与专有标识头校验，普通请求返回 401/403 或
# "当前渠道仅限 Claude Code 使用"。模型级 client_profile 选择预设，
# 全局默认见 settings.UPSTREAM_CLIENT_PROFILE。
CLIENT_PROFILES: dict[str, dict[str, str]] = {
    "": {},
    "browser": {"User-Agent": UPSTREAM_USER_AGENT},
    "claude_code": {
        "User-Agent": "claude-cli/2.0.14 (external, cli)",
        "x-app": "cli",
        "anthropic-beta": "claude-code-20250219,interleaved-thinking-2025-05-14,"
                          "fine-grained-tool-streaming-2025-05-14",
        "anthropic-dangerous-direct-browser-access": "true",
        "x-stainless-lang": "js",
        "x-stainless-package-version": "0.60.0",
        "x-stainless-os": "Windows",
        "x-stainless-arch": "x64",
        "x-stainless-runtime": "node",
        "x-stainless-runtime-version": "v22.17.0",
        "x-stainless-retry-count": "0",
        "x-stainless-timeout": "600",
    },
    "codex": {
        "User-Agent": "codex_cli_rs/0.46.0 (Windows 10.0.19045; x86_64) WindowsTerminal",
        "originator": "codex_cli_rs",
        "version": "0.46.0",
    },
}
CLAUDE_CODE_SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."

# 自定义附加头禁止覆盖的字段（由代理自身控制）
_FORBIDDEN_EXTRA_HEADERS = {"host", "content-length", "transfer-encoding", "connection",
                            "content-type", "accept-encoding"}


def parse_extra_headers(raw) -> dict[str, str]:
    """解析模型级自定义附加头（dict 或 JSON 字符串），非法时抛 ValueError。"""
    if raw in (None, "", {}):
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"附加请求头不是合法 JSON：{e.msg}") from e
    if not isinstance(raw, dict):
        raise ValueError("附加请求头必须是 JSON 对象，如 {\"User-Agent\": \"xxx\"}")
    if len(raw) > 20:
        raise ValueError("附加请求头最多 20 个")
    out: dict[str, str] = {}
    for k, v in raw.items():
        k = str(k).strip()
        if not re.fullmatch(r"[A-Za-z0-9\-_]{1,64}", k):
            raise ValueError(f"非法请求头名：{k}")
        if k.lower() in _FORBIDDEN_EXTRA_HEADERS:
            raise ValueError(f"请求头 {k} 由代理自动设置，不允许自定义")
        v = str(v)
        if len(v) > 1024 or any(c in v for c in "\r\n\x00"):
            raise ValueError(f"请求头 {k} 的值非法（含换行或超过 1024 字符）")
        out[k] = v
    return out


def normalize_client_profile(profile: str | None) -> str:
    """客户端标识规范化：去空白、小写、连字符视同下划线（claude-code → claude_code）。

    V5.1.1：部署文档曾写作 claude-code，原实现只认 claude_code，按文档填写的
    全局 UPSTREAM_CLIENT_PROFILE 会静默失效（不报错、不附加任何标识头）。
    """
    return (profile or "").strip().lower().replace("-", "_")


def client_profile_headers(profile: str | None) -> dict[str, str]:
    """返回客户端标识预设头（未知预设按空处理）。"""
    return dict(CLIENT_PROFILES.get(normalize_client_profile(profile), {}))


def merge_anthropic_beta(current: str, additions) -> str:
    """合并 anthropic-beta 头值：逗号 split → strip → 按序去重 → join。

    V5.3：claude_code 预设、自定义附加请求头与「1M 上下文」开关三处都可能
    提供该头；原 dict.update 整体覆盖会丢值（预设 beta 被手填项顶掉），
    统一改为合并。
    """
    out: list[str] = []
    for part in str(current or "").split(","):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    for part in additions or ():
        p = str(part).strip()
        if p and p not in out:
            out.append(p)
    return ",".join(out)


def resolve_chat_url(raw_url: str, api_format: str = "openai") -> str:
    """根据 Base URL 和 API 格式智能拼接请求端点。

    支持的平台 URL 格式：
    - OpenAI:        https://api.openai.com/v1           → /v1/chat/completions
    - 阿里云通义:     https://dashscope.aliyuncs.com/compatible-mode/v1 → /compatible-mode/v1/chat/completions
    - 智谱AI:        https://open.bigmodel.cn/api/paas/v4 → /api/paas/v4/chat/completions
    - 月之暗面Kimi:   https://api.moonshot.cn/v1          → /v1/chat/completions
    - DeepSeek:      https://api.deepseek.com/v1          → /v1/chat/completions（另有 /anthropic）
    - 百度文心:       https://qianfan.baidubce.com/v2     → /v2/chat/completions
    - 腾讯混元:       https://api.hunyuan.cloud.tencent.com/v1 → /v1/chat/completions
    - 火山引擎豆包:   https://ark.cn-beijing.volces.com/api/v3 → /api/v3/chat/completions
    - MiniMax(OpenAI): https://api.minimax.cn/v1        → /v1/chat/completions
    - MiniMax(Anthropic): https://api.minimax.cn/anthropic → /anthropic/v1/messages
    - Agnes(国内站):   https://api.agnes-ai.cn/v1        → /v1/chat/completions（/v1/messages 同源）
    - Agnes(国际站):   https://apihub.agnes-ai.com/v1    → /v1/chat/completions
    - Responses API:  https://token.sensenova.cn/v1       → /v1/responses（api_format=openai_responses）
    - Gemini(OpenAI): https://generativelanguage.googleapis.com/v1beta/openai
                                                          → /v1beta/openai/chat/completions
      （只填 https://generativelanguage.googleapis.com 或 .../v1beta 时自动补全
       /v1beta/openai/chat/completions，避免出现 /v1beta/openai/v1/... 错误路径）

    规则：
    - 如果 raw_url 已包含已知端点后缀（含 /responses），直接返回（V5.3：统一
      经 detect_endpoint_protocol 判定，查询串不再破坏识别）
    - 如果 api_format == "openai_responses"，拼接 /responses
    - 如果 api_format == "anthropic"，拼接 /v1/messages
    - 否则拼接 /chat/completions（保留 URL 中已有的版本前缀）
    """
    raw_url = raw_url.rstrip("/")
    if detect_endpoint_protocol(raw_url) is not None:
        return raw_url

    # V6.3.1 Gemini 校对：官方仅提供 OpenAI 兼容入口 /v1beta/openai，
    # 管理员常只填根地址或 /v1beta；自动补全为 /v1beta/openai/chat/completions。
    _parsed = urlparse(raw_url)
    _g_host = (_parsed.hostname or "").lower()
    _g_path = (_parsed.path or "").rstrip("/")
    if (_g_host == "generativelanguage.googleapis.com" and not _parsed.query
            and api_format not in ("anthropic", "openai_responses")):
        if _g_path == "":
            return f"{raw_url}/v1beta/openai/chat/completions"
        if _g_path == "/v1beta":
            return f"{raw_url}/openai/chat/completions"

    if api_format == "openai_responses":
        if raw_url.endswith("/anthropic"):
            return f"{raw_url}/v1/responses"
        if raw_url.endswith(VERSION_PREFIXES):
            return f"{raw_url}/responses"
        return f"{raw_url}/v1/responses"

    if api_format == "anthropic":
        if raw_url.endswith("/anthropic"):
            return f"{raw_url}/v1/messages"
        if raw_url.endswith(VERSION_PREFIXES):
            return f"{raw_url}/messages"
        return f"{raw_url}/v1/messages"

    if raw_url.endswith(VERSION_PREFIXES):
        return f"{raw_url}/chat/completions"

    return f"{raw_url}/v1/chat/completions"
