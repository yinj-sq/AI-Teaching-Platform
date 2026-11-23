"""JWT 与密码哈希；管理员/学生鉴权依赖。"""
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from jwt import InvalidTokenError
from passlib.context import CryptContext
from config import settings
from database import get_db
from models import to_dict

ALGORITHM = "HS256"
EXPIRE_HOURS = 8  # 学生令牌：8 小时（覆盖白天教学时长；从 1 天缩短，降低令牌泄露风险）
ADMIN_EXPIRE_HOURS = 8  # 管理员令牌：8 小时（与学生一致；token_version 吊销机制兜底）

import hashlib

def _derive_key(secret: str, purpose: bytes) -> str:
    """从主密钥派生领域专用密钥（HKDF 简化实现）。"""
    return hashlib.sha256(secret.encode('utf-8') + purpose).hexdigest()

# 修复（P3）：bcrypt 迭代轮数显式化（passlib 默认即 12，此处锁定语义，
# 防 passlib/库升级后默认值漂移）——rounds=12 为 OWASP 推荐最低档，
# 在线爆破单哈希约需数分钟，对登录限频（10 次/分钟/IP）已足够安全。
pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=12)
bearer = HTTPBearer(auto_error=False)


def _truncate(p: str) -> str:
    # bcrypt 限制 72 字节，按 UTF-8 字符边界截断避免破坏多字节字符
    b = p.encode("utf-8")
    if len(b) <= 72:
        return p
    # 检查第 72 字节处是否落在多字节字符中间
    # 从 72 字节位置向前扫描，找到包含字节 71 的字符的起始位置
    char_start = 72
    while char_start > 0 and (b[char_start - 1] & 0xC0) == 0x80:
        char_start -= 1
    # char_start 现在指向该字符的起始字节（char_start-1 是起始字节索引）
    start_idx = char_start - 1
    if start_idx >= 0:
        first = b[start_idx]
        if (first & 0xE0) == 0xC0:
            char_len = 2
        elif (first & 0xF0) == 0xE0:
            char_len = 3
        elif (first & 0xF8) == 0xF0:
            char_len = 4
        else:
            char_len = 1
        # 如果该字符完整包含在 72 字节内，保留全部 72 字节
        if start_idx + char_len <= 72:
            end = 72
        else:
            end = start_idx  # 排除跨越边界的字符
    else:
        end = 72
    return b[:end].decode("utf-8")


def hash_password(p: str) -> str:
    """密码哈希。V4.4.6 修复（P1）：bcrypt 仅取前 72 字节——超长密码直接拒绝，
    避免"前 72 字节相同的两个密码可互相登录"（截断攻击面）。调用方应将
    ValueError 转为 400 返回用户。verify_password 保留截断逻辑以兼容历史哈希。"""
    if len(p.encode("utf-8")) > 72:
        raise ValueError("密码过长（超过 72 字节），请缩短后重试")
    return pwd_ctx.hash(p)


def verify_password(p: str, hashed: str) -> bool:
    try:
        return pwd_ctx.verify(_truncate(p), hashed)
    except (ValueError, TypeError):
        # 仅吞掉 bcrypt 无法解析的 hash 格式（如 None/空串/损坏的 hash），
        # 其它异常（如内存不足）应向上传播，不静默返回 False。
        return False


def create_token(sub: str, role: str, version: int = 0, sid: str | None = None) -> str:
    """签发 JWT。

    version（token_version）：账号级令牌版本号，用于主动吊销。
    签发时记录当前版本；校验时与数据库中的最新版本比对，
    不一致即拒绝——管理员吊销后该账号所有旧令牌立即失效（不再依赖过期时间）。
    管理员与学生令牌均为 8h（V4.3 起学生令牌由 24h 缩短为 8h，降低泄露风险）。
    """
    expire_hours = ADMIN_EXPIRE_HOURS if role == "admin" else EXPIRE_HOURS
    # 终审修复（P2-04）：固定 aud/iss 防跨应用 JWT 重用——同一 SECRET_KEY 派生
    # 密钥签发的 token 若被其他服务（或历史版本）复用，audience 校验可拦截
    payload = {
        "sub": sub,
        "role": role,
        "ver": int(version or 0),
        "aud": "aitp",
        "iss": "aitp",
        # 修复：必须用 UTC 时间——PyJWT encode 时以 utctimetuple() 转时间戳，
        # 传入本地时间（如 UTC+8）会把时区偏移叠加到有效期上（8h 设计值实际 16h）
        "exp": datetime.now(timezone.utc) + timedelta(hours=expire_hours),
    }
    if sid:
        payload["sid"] = sid  # V5.1：学生登录会话 ID（单机登录校验）
    jwt_key = _derive_key(settings.SECRET_KEY, b"jwt")
    return jwt.encode(payload, jwt_key, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    try:
        jwt_key = _derive_key(settings.SECRET_KEY, b"jwt")
        return jwt.decode(token, jwt_key, algorithms=[ALGORITHM],
                          audience="aitp", issuer="aitp")
    except InvalidTokenError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token 无效或已过期")


def _check_token_version(payload: dict, current_version) -> None:
    """校验令牌版本号：令牌携带的版本必须等于账号当前版本，否则视为已吊销。"""
    if int(payload.get("ver", 0) or 0) != int(current_version or 0):
        raise HTTPException(401, "登录状态已失效，请重新登录")


def get_current_admin(
    cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    database=Depends(get_db),
) -> dict:
    actual_token = cred.credentials if cred else None
    if not actual_token:
        raise HTTPException(401, "未提供认证信息")
    payload = decode_token(actual_token)
    if payload.get("role") != "admin":
        raise HTTPException(403, "需要管理员权限")
    admin = database["admins"].find_one({"username": payload.get("sub")})
    if not admin:
        raise HTTPException(401, "管理员不存在")
    # 令牌吊销校验（版本号比对，复用已有的 DB 查询，零额外开销）
    _check_token_version(payload, admin.get("token_version", 0))
    return to_dict(admin)


def get_current_student(
    cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer),
    database=Depends(get_db),
) -> dict:
    actual_token = cred.credentials if cred else None
    if not actual_token:
        raise HTTPException(401, "未提供认证信息")
    payload = decode_token(actual_token)
    if payload.get("role") != "student":
        raise HTTPException(403, "需要学生权限")
    from bson import ObjectId
    from bson.errors import InvalidId
    student_id = payload.get("sub", "")
    if not student_id:
        raise HTTPException(401, "Token 无效：缺少用户标识")
    try:
        student_oid = ObjectId(student_id)
    except (InvalidId, TypeError):
        raise HTTPException(401, "Token 无效：用户标识非法")
    student = database["students"].find_one({"_id": student_oid})
    if not student or not student.get("is_active"):
        raise HTTPException(401, "学生账号无效或已停用")
    class_obj = database["classes"].find_one({"_id": student.get("class_id")})
    if not class_obj or not class_obj.get("is_active"):
        raise HTTPException(403, "所在班级已停用")
    # 令牌吊销校验（版本号比对，复用已有的 DB 查询，零额外开销）
    _check_token_version(payload, student.get("token_version", 0))
    # V5.1：单机登录——令牌所属会话已被新登录替换（原会话心跳超时后他机登录）
    # 或被老师重置时，旧令牌立即失效
    _tok_sid = payload.get("sid")
    if _tok_sid:
        from services.login_session import single_device_enabled
        _cur_sid = (student.get("session") or {}).get("session_id")
        if single_device_enabled() and _cur_sid != _tok_sid:
            raise HTTPException(401, "该账号已在其他机器登录或登录状态已被重置，请重新登录")
    student["class_name"] = class_obj.get("class_name", "")
    student["grade"] = class_obj.get("grade", "")
    return to_dict(student)
