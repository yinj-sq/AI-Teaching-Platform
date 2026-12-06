"""管理员认证与系统配置。"""
import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from collections import defaultdict, deque
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import Response
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from config import settings, update_env, _is_template_placeholder
from database import get_db
from auth import verify_password, hash_password, create_token, get_current_admin
from utils import mask_key, utcnow, get_client_ip
from schemas import AdminLogin, AdminConfig, AdminConfigOut

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin-auth"])


# 登录失败限流（IP 维度 + 账号维度）+ 账号锁定
# - IP 限流：进程内存（轻量，即使多 worker 绕开也不影响安全性，因为锁定在 MongoDB 共享）
# - 锁定额：MongoDB login_lockouts 集合（跨 worker 共享，多 worker 部署下不会绕开锁定）
_LOGIN_WINDOW = 60        # 限流时间窗（秒）
_LOGIN_MAX_PER_IP = 10    # 单 IP 每分钟最多 10 次
_LOGIN_MAX_PER_USER = 5   # 单账号每分钟最多 5 次
_LOCKOUT_THRESHOLD = 5    # 失败 5 次触发账号锁定
_LOCKOUT_SECONDS = 900    # 锁定 15 分钟
_LOCKOUT_WINDOW = 900     # 锁定计数窗口（与锁定时间一致）

# 键值结构：{"times": deque[float], "last": float}——last 记录最后一次命中时间，
# 键在窗口过期（last < now - 窗口）后整体删除（见 _purge_expired_rate_keys）
_ip_hits: dict[str, dict] = defaultdict(dict)
_user_hits: dict[str, dict] = defaultdict(dict)
# 锁定数据改为 MongoDB 存储（跨 worker 共享，多 worker 不绕开）
_login_lock = threading.Lock()
_LOCKOUT_COLL = "login_lockouts"

# 终审十七批（P3）：登录时序防护用的固定哑哈希——用户名不存在时对其执行
# 一次同代价 bcrypt 校验，消除"用户不存在 → 短路跳过哈希"的响应耗时差异
# （公网可达的登录接口上可被用于枚举有效管理员用户名）。模块加载时生成一次。
_DUMMY_PASSWORD_HASH = hash_password("timing-equalization-dummy-password")


def _lockout_key(username: str, ip: str = "") -> str:
    """锁定键 = 账号 + 来源 IP（终审修复 P2：原仅按账号计数，攻击者刷 5 次
    错误即可远程锁定受害者 15 分钟；双键后同一来源 IP 的失败才累计，且
    锁定按 IP 维度隔离，正常用户不受他人扫描影响）。"""
    return f"{username}:{ip or 'unknown'}"


def _get_lockout_doc(database, username: str, ip: str) -> dict | None:
    """读取 MongoDB 中的锁定记录。"""
    return database[_LOCKOUT_COLL].find_one({"username": _lockout_key(username, ip)})


def _upsert_lockout_failure(database, username: str, ip: str) -> int:
    """记录一次失败并返回当前失败次数 + 是否触发了锁定。"""
    import time as _t
    _key = _lockout_key(username, ip)
    now = _t.time()
    try:
        # 增量记录：$inc failures 计数 + 设 created_at（不存在则 insert）
        database[_LOCKOUT_COLL].update_one(
            {"username": _key},
            {"$inc": {"failures": 1},
             "$setOnInsert": {"created_at": utcnow()}},
            upsert=True,
        )
        doc = database[_LOCKOUT_COLL].find_one({"username": _key})
        failures = (doc.get("failures", 0) if doc else 0)
        # 窗口过期 → 重置（MongoDB TTL 会清理旧文档，这里再防一次）
        first = doc.get("created_at", 0) if doc else 0
        if isinstance(first, datetime):
            # created_at 为 UTC naive（TTL 索引要求），timestamp() 需按 UTC 解释
            first = first.replace(tzinfo=timezone.utc).timestamp()
        if not isinstance(first, (int, float)) or now - first > _LOCKOUT_WINDOW:
            database[_LOCKOUT_COLL].delete_many({"username": _key})
            database[_LOCKOUT_COLL].update_one(
                {"username": _key},
                {"$set": {"failures": 1, "created_at": utcnow()}},
                upsert=True,
            )
            return 1
        if failures >= _LOCKOUT_THRESHOLD:
            database[_LOCKOUT_COLL].update_one(
                {"username": _key},
                {"$set": {"locked_until": now + _LOCKOUT_SECONDS}},
            )
        return failures
    except Exception:
        return 999  # MongoDB 异常时极端保守：拒绝登录


def _clear_lockout(database, username: str, ip: str):
    """登录成功时清除锁定记录。"""
    try:
        database[_LOCKOUT_COLL].delete_many({"username": _lockout_key(username, ip)})
    except Exception:
        pass


def _hit(records: dict, key: str, now: float) -> int:
    """记录一次命中（内存中，用于 IP/用户限频），返回窗口内的命中次数。

    终审十一批（P1）：必须返回计数并由调用方据此判定——键值在"键回收"改造
    中从 deque 变成 {"times": deque, "last": ts} 后，调用方仍写
    `len(_ip_hits[ip]) > 上限`，而 len(dict) 恒为 2（两个字段），使单 IP
    10 次/分钟与单账号 5 次/分钟两道内存限流恒不触发（爆破只剩 MongoDB
    账号锁定兜底，且每次失败都会付出一次 bcrypt rounds=12 的 CPU 开销，
    构成登录接口的 CPU DoS 面）。改为返回 len(rec["times"])。
    """
    rec = records.get(key)
    if rec is None:
        # 首次命中：初始化条目并记录 last 时间戳（键回收依据，见 _purge_expired_rate_keys）
        records[key] = {"times": deque([now]), "last": now}
        return 1
    dq = rec["times"]
    while dq and now - dq[0] > _LOGIN_WINDOW:
        dq.popleft()
    dq.append(now)
    rec["last"] = now
    return len(dq)


_purge_last_ts = 0.0  # 上一次全量键回收时间（限制回收频率，避免每请求 O(n) 扫描）


def _purge_expired_rate_keys(now: float) -> None:
    """删除窗口已过期的限流键（修复 P2：键回收）。

    此前键值仅为 deque，键只有在"字典超阈值"时才清理空 deque 的键——攻击者
    旋转 IP/用户名时键可无限增长（每个键至少占一个 deque 对象）。现在键值带
    last 时间戳：last 距今超过一个限流窗口即整键删除。回收每窗口最多全量扫
    一次（O(键数)，仅登录路径触发，成本可忽略），键内存上界约为"一个窗口
    内的登录尝试数"。
    """
    global _purge_last_ts
    if now - _purge_last_ts < _LOGIN_WINDOW:
        return
    _purge_last_ts = now
    for _d in (_ip_hits, _user_hits):
        _expired = [k for k, r in _d.items()
                    if (now - (r.get("last") if isinstance(r, dict) else 0)) > _LOGIN_WINDOW]
        for k in _expired:
            del _d[k]


def _check_login_ratelimit(request: Request, username: str, database) -> None:
    """登录前检查：IP 限流（内存）+ 账号锁定（MongoDB 跨 worker 共享）。"""
    import time as _t
    now = _t.time()
    # 修复：nginx 反代下 request.client.host 恒为 nginx 内网地址（全校共桶）；
    # 改用可信代理校验的客户端 IP（仅采信白名单来源的 X-Real-IP）
    ip = get_client_ip(request)
    # 终审十七批（P3）：账号维度限流键改为「用户名:IP」双键——原仅按用户名
    # 全局计数（跨所有 IP 共享 5 次/分钟），与 MongoDB 锁定"账号+IP 双键防
    # 远程锁死受害者"的设计相悖：多 IP 代理池可让真实管理员持续 429 无法
    # 登录，攻击者自身成本极低。双键后单攻击源仍被限，跨源合谋由 MongoDB
    # 锁定的同款双键兜底。
    _user_key = f"{username}:{ip}"
    with _login_lock:
        # 修复（P2）：键回收——键值带 last 时间戳，窗口过期即整键删除
        # （原实现仅在字典超阈值时清理空 deque 的键，旋转 IP 时键可无限增长）
        _purge_expired_rate_keys(now)
        # 终审十一批（P1）：按 _hit 返回的窗口内命中数判定——原写
        # len(_ip_hits[ip]) 取的是键值 dict 的字段数（恒为 2），两道限流恒不触发
        if _hit(_ip_hits, ip, now) > _LOGIN_MAX_PER_IP:
            raise HTTPException(429, "登录请求过于频繁，请稍后再试")
        if _hit(_user_hits, _user_key, now) > _LOGIN_MAX_PER_USER:
            raise HTTPException(429, "该账号登录请求过于频繁，请稍后再试")
    # 跨 worker 锁定（MongoDB）
    try:
        doc = _get_lockout_doc(database, username, ip)
    except Exception:
        doc = None
    if doc:
        until = doc.get("locked_until", 0)
        if isinstance(until, datetime):
            until = until.timestamp()
        if until and _t.time() < until:
            remain = int(until - _t.time())
            raise HTTPException(429, f"账号因失败次数过多被锁定，请 {remain} 秒后再试")


def _on_login_failure_mongo(username: str, request: Request, database) -> None:
    """登录失败 → MongoDB 累计 + 必要时锁定（按账号+IP 双键，防远程锁死受害者）。"""
    _upsert_lockout_failure(database, username, get_client_ip(request))
    # V5.0（P2-3）：账号维度全局失败计数（无 IP 维度，仿学生端）——双键锁定
    # 随 IP 维度重置，代理/轮换 IP 时每次新 IP 全新预算，暴力破解仅被 bcrypt
    # 成本拖慢；该账号是平台控制面（全部学生数据/密钥/作业），补全局计数供
    # 登录退避（_admin_login_backoff）减速爆破。
    try:
        from datetime import timezone as _tz
        now = utcnow()
        gkey = _admin_global_key(username)
        database["login_lockouts"].update_one(
            {"username": gkey},
            {"$inc": {"failures": 1}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        gdoc = database["login_lockouts"].find_one({"username": gkey})
        gfirst = gdoc.get("created_at", 0) if gdoc else 0
        if isinstance(gfirst, datetime):
            gfirst = gfirst.replace(tzinfo=timezone.utc).timestamp()
        if not isinstance(gfirst, (int, float)) or now.timestamp() - gfirst > _ADMIN_GLOBAL_WINDOW:
            database["login_lockouts"].delete_many({"username": gkey})
    except Exception:
        pass  # MongoDB 故障时降级为仅双键锁定（不阻断正常登录）


def _on_login_success_mongo(username: str, request: Request, database) -> None:
    """登录成功 → 清除 MongoDB 锁定 + 内存限流记录。"""
    _clear_lockout(database, username, get_client_ip(request))
    try:
        # V5.0（P2-3）：清除账号级全局失败计数（与双键一致：成功即清零）
        database["login_lockouts"].delete_many({"username": _admin_global_key(username)})
    except Exception:
        pass
    with _login_lock:
        # 终审十七批（P3）：_user_hits 键已改为「用户名:IP」双键，清理须同键
        _user_hits.pop(f"{username}:{get_client_ip(request)}", None)
        # V4.4.6（轻微项）：按可信代理 IP 键回收（原 pop request.client.host——
        # 限流键实际用 get_client_ip 结果，nginx 反代下两者不同导致键永不回收）
        _ip_hits.pop(get_client_ip(request), None)


# ── V5.0（P2-3）：管理员登录账号级全局退避（仿学生端 _student_login_backoff）──
# 双键锁定按「用户名:IP」维度，攻击者轮换 IP 时每次新 IP 全新预算/锁定键；
# 该账号是平台控制面，补无 IP 维度的全局失败计数：达到阈值后该账号的所有
# 登录请求（任意来源）统一退避——攻击者被迫放慢，正常管理员仅登录稍慢
# （上限 8 秒），不会被锁死。
_ADMIN_GLOBAL_BACKOFF_STEP = 5   # 每累计 5 次失败升一档退避
_ADMIN_GLOBAL_BACKOFF_MAX = 8    # 退避上限秒（2^档 增长）
_ADMIN_GLOBAL_WINDOW = 900       # 全局计数窗口（与双键锁定一致）


def _admin_global_key(username: str) -> str:
    return f"admin_global:{username}"


async def _admin_login_backoff(request: Request, database=Depends(get_db)) -> None:
    """管理员登录退避 dependency：事件循环上执行退避等待（不占线程池）。

    与 _student_login_backoff 同模式：async dependency 先于端点运行，读取请求
    体中的用户名，检查账号级全局失败计数，需要退避时 await asyncio.sleep。
    仅对被爆破账号的登录请求有额外开销（一次 find_one + 可能 sleep）。
    """
    try:
        raw = await request.body()
        if not raw:
            return
        body = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:
        return
    username = body.get("username")
    if not isinstance(username, str) or not username.strip():
        return
    try:
        doc = await asyncio.to_thread(
            database["login_lockouts"].find_one,
            {"username": _admin_global_key(username.strip())},
        )
        failures = doc.get("failures", 0) if doc else 0
        if failures >= _ADMIN_GLOBAL_BACKOFF_STEP:
            backoff = min(2 ** (failures // _ADMIN_GLOBAL_BACKOFF_STEP), _ADMIN_GLOBAL_BACKOFF_MAX)
            if backoff >= 1:
                await asyncio.sleep(backoff)
    except Exception:
        pass


@router.post("/login")
def login(body: AdminLogin, request: Request, database=Depends(get_db),
          _backoff=Depends(_admin_login_backoff)):
    """管理员登录（限流 + 失败锁定，跨 worker 通过 MongoDB 共享）。

    _admin_login_backoff：账号级全局退避（上线于端点之前，见函数注释）。
    """
    # 修复（P3）：登录字段长度上限（Pydantic 校验超限返回 422，此处显式 400
    # 与项目其余校验口径一致）——超长输入无业务意义，且避免脏数据/日志膨胀
    if len(body.username) > 64 or len(body.password) > 128:
        raise HTTPException(400, "用户名或密码长度超出限制")
    _check_login_ratelimit(request, body.username, database)
    admin = database["admins"].find_one({"username": body.username})
    if not admin:
        # 终审十七批（P3）：用户名不存在时对固定哑哈希执行一次同代价校验——
        # 原 `not admin or ...` 短路跳过 bcrypt（rounds=12 约 100-300ms），
        # 响应耗时差异可被用于枚举有效管理员用户名（限流只拖慢不消除信号）。
        # 恒定时间路径后统一返回 401，不泄露用户名是否存在。
        verify_password(body.password, _DUMMY_PASSWORD_HASH)
        _on_login_failure_mongo(body.username, request, database)
        raise HTTPException(401, "用户名或密码错误")
    if not verify_password(body.password, admin["password_hash"]):
        _on_login_failure_mongo(body.username, request, database)
        raise HTTPException(401, "用户名或密码错误")
    _on_login_success_mongo(body.username, request, database)
    return {
        "token": create_token(admin["username"], "admin", version=admin.get("token_version", 0)),
        "username": admin["username"],
    }


# V4.4.6 修复（P1）：/admin/init 为死代码——database.init_db() 启动时已按 .env
# 凭据 upsert 创建管理员，本端点 find_one() 恒非空、永远返回 400，其引导机制
# （INIT_BOOTSTRAP_KEY 等）全部不可达。前端亦无初始化引导页面。已整体删除，
# 管理员初始化统一走 deploy/.env + 启动校验（见 config._enforce_security）。

@router.post("/change-credentials")
def change_credentials(body: dict, database=Depends(get_db), admin: dict = Depends(get_current_admin)):
    """修改管理员用户名与密码（登录后使用）。

    安全设计：
    - 必须验证当前密码（防止已登录会话被他人借用改凭据）
    - 新密码强度校验与启动检查一致（>= 12 字符、非常见弱口令）
    - 修改后递增 token_version：该账号所有旧 token 立即失效（含当前会话），
      前端需重新登录；修改用户名后旧 token 因 sub 不匹配同样自动失效
    - 同步更新 deploy/.env 的 ADMIN_USERNAME / ADMIN_PASSWORD，保持配置一致
      （.env 值仅用于首次初始化，且新密码已通过强度校验，不会触发启动安全检查）
    """
    from config import _INSECURE_PASSWORDS

    old_password = str(body.get("old_password") or "")
    new_username = str(body.get("new_username") or "").strip()
    new_password = str(body.get("new_password") or "")

    if not old_password:
        raise HTTPException(400, "请提供当前密码")
    if not new_username and not new_password:
        raise HTTPException(400, "请填写要修改的用户名或新密码（至少一项）")

    current = database["admins"].find_one({"username": admin["username"]})
    if not current or not verify_password(old_password, current["password_hash"]):
        raise HTTPException(403, "当前密码不正确")

    updates = {}
    if new_username:
        if new_username == current["username"]:
            raise HTTPException(400, "新用户名与当前用户名相同")
        if not (3 <= len(new_username) <= 32):
            raise HTTPException(400, "用户名长度须在 3-32 字符之间")
        if database["admins"].find_one({"username": new_username}):
            raise HTTPException(400, "该用户名已被占用")
        updates["username"] = new_username
    if new_password:
        if new_password == old_password:
            raise HTTPException(400, "新密码不能与当前密码相同")
        if len(new_password) < 12:
            raise HTTPException(400, "新密码长度不能少于 12 位")
        if new_password in _INSECURE_PASSWORDS:
            raise HTTPException(400, "新密码为常见弱口令，请更换更复杂的密码")
        try:
            # V4.4.6（P1）：bcrypt 超长密码拒绝（>72 字节），此前截断可致
            # "前 72 字节相同的两个密码互相登录"
            updates["password_hash"] = hash_password(new_password)
        except ValueError as e:
            raise HTTPException(400, str(e))

    # 吊销该账号全部旧 token（含当前请求所用 token）
    updates["token_version"] = int(current.get("token_version", 0)) + 1
    try:
        # V4.4.6（P1）：并发/重复提交改名时唯一索引抛 DuplicateKeyError，
        # 此前为 500，与 student_auth.reset-code 的处理方式对齐为友好 400
        database["admins"].update_one({"_id": current["_id"]}, {"$set": updates})
    except DuplicateKeyError:
        raise HTTPException(400, "该用户名已被占用")

    # 同步 .env（仅用于首次初始化的默认值；写回后配置与实际一致）
    env_updates = {}
    if new_username:
        env_updates["ADMIN_USERNAME"] = new_username
    if new_password:
        env_updates["ADMIN_PASSWORD"] = new_password
    if env_updates:
        try:
            update_env(env_updates)
        except Exception as e:
            # 修复（P2）：.env 写回失败时回滚 DB（尽力而为）——此前 DB 已改、
            # .env 未改，服务重启时 init_db 按 .env 的旧凭据 upsert 覆盖 DB，
            # 新凭据丢失且旧凭据也登录不上（两端不一致）。回滚用户名/密码哈希
            # 及 token_version（恢复旧令牌有效性），并返回 500 明确告知未生效。
            logger.warning("同步 .env 失败，回滚数据库改动: %s", e)
            _rollback = {}
            if new_username:
                _rollback["username"] = current["username"]
            if new_password:
                _rollback["password_hash"] = current["password_hash"]
            _rollback["token_version"] = int(current.get("token_version", 0))
            try:
                database["admins"].update_one({"_id": current["_id"]}, {"$set": _rollback})
            except Exception:
                logger.exception("回滚数据库失败：请人工核对 deploy/.env 与数据库凭据一致性")
            raise HTTPException(500, "配置写回失败，本次凭据修改已回滚，请检查 deploy/.env 文件权限后重试")

    changed = []
    if new_username:
        changed.append("用户名")
    if new_password:
        changed.append("密码")
    return {"ok": True, "message": f"已更新{'+'.join(changed)}，请使用新凭据重新登录"}


@router.post("/revoke-tokens")
def revoke_tokens(body: dict, database=Depends(get_db), _=Depends(get_current_admin)):
    """吊销指定账号的全部登录令牌（立即生效，无需等待过期）。

    实现：递增账号的 token_version，所有已签发 JWT 携带旧版本号，
    在 get_current_admin / get_current_student / WebSocket 校验时被拒绝。

    body: {"target_type": "admin" | "student", "target": "用户名 / 学号或ID"}
    """
    target_type = str(body.get("target_type", "")).strip().lower()
    target = str(body.get("target", "")).strip()
    if not target:
        raise HTTPException(400, "请提供 target（用户名 / 学号或ID）")
    if target_type == "admin":
        admin = database["admins"].find_one({"username": target})
        if not admin:
            raise HTTPException(404, "管理员不存在")
        database["admins"].update_one(
            {"username": target},
            {"$inc": {"token_version": 1}},
        )
        return {"ok": True, "message": f"已吊销管理员「{target}」的全部登录令牌"}
    if target_type == "student":
        # 修复（P2）：target 为 24 位 hex 学号时被误判为 ObjectId——原实现
        # 优先按 `_id` 查询，学号恰好 24 位 hex（如长学号）时 `_id` 查询恒空
        # → 404，按学号吊销永远失败。语义（配合前端/调用方）：target 既可为
        # 学生 `_id`（前端列表行传入 s.id，24 位 hex），也可为学号；规则：
        # 可解析为 ObjectId 时先按 `_id` 查（前端路径），查不到再回退按
        # student_id 查（覆盖 24 位 hex 学号），两者皆无才 404。
        student = None
        try:
            oid = ObjectId(target)
        except Exception:
            oid = None
        if oid is not None:
            student = database["students"].find_one({"_id": oid})
        if student is None:
            student = database["students"].find_one({"student_id": target})
        if not student:
            raise HTTPException(404, "学生不存在")
        # V5.1.1：吊销令牌即同时释放单机登录会话（与 reset-login 同口径）
        database["students"].update_one(
            {"_id": student["_id"]},
            {"$inc": {"token_version": 1}, "$unset": {"session": ""}},
        )
        return {"ok": True, "message": f"已吊销学生「{student.get('name', target)}」的全部登录令牌"}
    raise HTTPException(400, "target_type 必须为 admin 或 student")


@router.get("/config", response_model=AdminConfigOut)
def get_config(database=Depends(get_db), _=Depends(get_current_admin)):
    doc = database["system_config"].find_one({"_id": "rate_limits"})
    rate_vals = doc.get("values", {}) if doc else {}
    from services.login_session import one_student_per_device_enabled
    from config import upstream_api_key
    return AdminConfigOut(
        upstream_configured=bool(upstream_api_key()),
        one_student_per_device=int(one_student_per_device_enabled(database)),
        master_api_key_masked=mask_key(settings.MASTER_API_KEY),
        aggregator_base_url=settings.AGGREGATOR_BASE_URL,
        chat_base_url=settings.CHAT_BASE_URL or "",
        code_base_url=settings.CODE_BASE_URL or "",
        image_base_url=settings.IMAGE_BASE_URL or "",
        video_base_url=settings.VIDEO_BASE_URL or "",
        audio_base_url=settings.AUDIO_BASE_URL or "",
        public_base_url=settings.PUBLIC_BASE_URL or "",
        kkfileview_base_url=settings.KKFILEVIEW_BASE_URL or "",
        max_rpm=rate_vals.get("max_rpm", getattr(settings, "MAX_RPM", 6)),
        max_student_concurrent=rate_vals.get("max_student_concurrent", getattr(settings, "MAX_STUDENT_CONCURRENT", 3)),
        max_student_hourly=rate_vals.get("max_student_hourly", getattr(settings, "MAX_STUDENT_HOURLY", 60)),
        upstream_timeout=rate_vals.get("upstream_timeout", getattr(settings, "UPSTREAM_TIMEOUT", 300)),
        max_upstream_concurrent=rate_vals.get("max_upstream_concurrent", getattr(settings, "MAX_UPSTREAM_CONCURRENT", 20)),
        upstream_qps=rate_vals.get("upstream_qps", getattr(settings, "UPSTREAM_QPS", 10)),
        code_run_timeout=rate_vals.get("code_run_timeout", getattr(settings, "CODE_RUN_TIMEOUT", 10)),
    )


@router.put("/config")
def put_config(body: AdminConfig, database=Depends(get_db), _=Depends(get_current_admin)):
    # 修复（P2）：写上游 Base URL 前复用 _validate_upstream_url（与模型
    # api_url 及请求端同口径，见 proxy_common / admin_models._validate_model_body）
    # ——此前配置界面可写入 127.0.0.1:27017 等本机/链路本地/云元数据地址，
    # 代理请求会被引向本机未授权服务（SSRF）。PUBLIC_BASE_URL 是对外暴露
    # 地址（非上游），不在校验范围；留空表示清除配置，也放行。
    def _validated_url(value, label):
        value = (value or "").strip()
        if not value:
            return value
        from .proxy_common import _validate_upstream_url
        try:
            _validate_upstream_url(value)
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("%s 校验失败: %s", label, e)
            raise HTTPException(400, f"{label} 地址不合法")
        return value

    updates = {}
    if body.master_api_key:
        # 终审九批（P3）：主 API Key 补强度校验——原实现仅非空即写入，弱 key
        # （单字符等）可被保存导致上游调用失败且难以排查（登录凭据侧有强度校验，
        # 此处对齐）
        if len(body.master_api_key) < 16 or any(c.isspace() for c in body.master_api_key):
            raise HTTPException(400, "MASTER_API_KEY 长度不能小于 16 且不能包含空白字符")
        # 保存上游配置时仍拒绝模板占位符；上游待配状态可启动，不代表占位符可用于调用。
        if _is_template_placeholder(body.master_api_key):
            raise HTTPException(400, "MASTER_API_KEY 不能是模板占位符，请填写真实密钥")
        updates["MASTER_API_KEY"] = body.master_api_key
    if body.aggregator_base_url is not None:
        updates["AGGREGATOR_BASE_URL"] = _validated_url(body.aggregator_base_url, "聚合器 Base URL")
    if body.chat_base_url is not None:
        updates["CHAT_BASE_URL"] = _validated_url(body.chat_base_url, "对话模型 Base URL")
    if body.code_base_url is not None:
        updates["CODE_BASE_URL"] = _validated_url(body.code_base_url, "编程模型 Base URL")
    if body.image_base_url is not None:
        updates["IMAGE_BASE_URL"] = _validated_url(body.image_base_url, "图像模型 Base URL")
    if body.video_base_url is not None:
        updates["VIDEO_BASE_URL"] = _validated_url(body.video_base_url, "视频模型 Base URL")
    if body.audio_base_url is not None:
        updates["AUDIO_BASE_URL"] = _validated_url(body.audio_base_url, "音频模型 Base URL")
    if body.public_base_url is not None:
        updates["PUBLIC_BASE_URL"] = body.public_base_url
    # kkFileView 已弃用，忽略 kkfileview_base_url 字段
    if body.max_rpm is not None:
        updates["MAX_RPM"] = str(body.max_rpm)
    if body.max_student_concurrent is not None:
        updates["MAX_STUDENT_CONCURRENT"] = str(body.max_student_concurrent)
    if body.max_student_hourly is not None:
        updates["MAX_STUDENT_HOURLY"] = str(body.max_student_hourly)
    if body.upstream_timeout is not None:
        updates["UPSTREAM_TIMEOUT"] = str(body.upstream_timeout)
    if body.max_upstream_concurrent is not None:
        updates["MAX_UPSTREAM_CONCURRENT"] = str(body.max_upstream_concurrent)
    if body.upstream_qps is not None:
        updates["UPSTREAM_QPS"] = str(body.upstream_qps)
    if body.code_run_timeout is not None:
        updates["CODE_RUN_TIMEOUT"] = str(body.code_run_timeout)
    if updates:
        # 终审修复：写回 .env 失败（如 Windows 服务以 LocalSystem 运行而安装包
        # 未授予 SYSTEM 写权限，或挂载卷只读）时返回可读错误而非裸 500——
        # 管理员可据此排查权限问题，其余配置项不受影响
        try:
            update_env(updates)
        except OSError as _e:
            raise HTTPException(500, f"配置写入失败：{_e}（请检查 deploy/.env 文件权限后重试）")
    if body.one_student_per_device is not None:
        database["system_config"].update_one(
            {"_id": "login_policy"},
            {"$set": {"one_student_per_device": body.one_student_per_device}}, upsert=True)
    rate_values = {}
    if body.max_rpm is not None:
        rate_values["max_rpm"] = body.max_rpm
    if body.max_student_concurrent is not None:
        rate_values["max_student_concurrent"] = body.max_student_concurrent
    if body.max_student_hourly is not None:
        rate_values["max_student_hourly"] = body.max_student_hourly
    if body.upstream_timeout is not None:
        rate_values["upstream_timeout"] = body.upstream_timeout
    if body.max_upstream_concurrent is not None:
        rate_values["max_upstream_concurrent"] = body.max_upstream_concurrent
    if body.upstream_qps is not None:
        rate_values["upstream_qps"] = body.upstream_qps
    if body.code_run_timeout is not None:
        rate_values["code_run_timeout"] = body.code_run_timeout
    if rate_values:
        database["system_config"].update_one(
            {"_id": "rate_limits"},
            {"$set": {f"values.{k}": v for k, v in rate_values.items()}},
            upsert=True,
        )
    # 终审五批（P2）：upstream_timeout 已热生效（httpx 运行时读 DB），但
    # gunicorn worker 超时是启动期固定值（UPSTREAM_TIMEOUT+30 封顶 900）——
    # 不重启则长请求仍被旧超时先杀，三端 900/930s 对齐不生效。返回提示让
    # 前端告知管理员需重启后端。
    if body.upstream_timeout is not None:
        return {
            "ok": True,
            "restart_required": True,
            "message": "配置已保存：上游超时已热生效；gunicorn worker 超时跟随 "
                       "UPSTREAM_TIMEOUT 需重启后端后完全生效（重启前超长请求仍按旧值处理）。",
        }
    return {"ok": True}


@router.post("/reload-content-filter")
def reload_content_filter(_=Depends(get_current_admin)):
    """热更新屏蔽词字典（修改默认字典或自定义字典文件后调用此接口）。"""
    from services.content_filter import reload_dict, bump_dict_version, dict_status
    reload_dict()
    bump_dict_version()  # 通知其它 worker（多 worker 部署 60 秒内跟进）
    st = dict_status()
    return {"ok": True, "message": "屏蔽词字典已重新加载", "status": st}


@router.get("/content-filter")
def content_filter_status(_=Depends(get_current_admin)):
    """V5.1：屏蔽词字典状态（当前来源/词数/正则数/是否已安装自定义字典）。"""
    from services.content_filter import dict_status
    return dict_status()


@router.post("/content-filter/upload")
async def content_filter_upload(file: UploadFile = File(...), _=Depends(get_current_admin)):
    """V5.1：上传自定义屏蔽词字典并立即生效。

    支持两种格式：
    - .json：完整字典结构（chat/media → categories[{id,label,severity,terms,regex,
      wrongText}] + bypass_detection_regex），与默认字典文件同构；
      只提供 chat 或 media 之一时另一场景复制同款规则。
    - .txt：纯词表，每行一个词（# 开头为注释），chat/media 同规则。
    上传后保存在 data/content_filter/custom_dict.json（优先于默认字典），
    「恢复默认字典」可随时回退。正则含嵌套量词（ReDoS 风险）会被拒绝。
    """
    from services.content_filter import install_custom_dict, bump_dict_version
    from utils import read_upload_limited
    try:
        content = await read_upload_limited(file, 5 * 1024 * 1024)
    except HTTPException:
        raise
    name = (file.filename or "").lower()
    try:
        if name.endswith(".txt") or (not name.endswith(".json") and not content.lstrip()[:1] == b"{"):
            # 纯词表（.txt 或非 JSON 文本）：每行一个词，# 注释
            terms = []
            for line in content.decode("utf-8-sig", "replace").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and len(line) <= 200:
                    terms.append(line)
            if not terms:
                raise HTTPException(400, "词表为空（每行一个屏蔽词，# 开头为注释）")
            status = install_custom_dict(terms)
        else:
            try:
                data = json.loads(content.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise HTTPException(400, f"JSON 解析失败：{e}")
            status = install_custom_dict(data)
    except ValueError as e:
        raise HTTPException(400, f"字典格式不合法：{e}")
    bump_dict_version()
    chat = status.get("scenes", {}).get("chat", {})
    return {
        "ok": True,
        "message": (f"自定义字典已生效：chat {chat.get('terms', 0)} 词 + {chat.get('regex', 0)} 正则，"
                    f"media {status.get('scenes', {}).get('media', {}).get('terms', 0)} 词"),
        "status": status,
    }


@router.post("/content-filter/reset")
def content_filter_reset(_=Depends(get_current_admin)):
    """V5.1：删除自定义字典，恢复默认字典（docs/屏蔽词字典(无过滤规则).txt）。"""
    from services.content_filter import remove_custom_dict, bump_dict_version
    status = remove_custom_dict()
    bump_dict_version()
    return {"ok": True, "message": "已恢复默认字典", "status": status}


@router.get("/content-filter/template")
def content_filter_template(fmt: str = "txt", _=Depends(get_current_admin)):
    """V6.0：下载屏蔽词字典模板（txt 纯词表 / json 完整结构）。

    平台默认使用「无过滤规则」字典；需要启用过滤的管理员可先下载模板，
    按模板填写后在「系统配置 → 屏蔽词字典」上传，上传即生效。
    """
    _fmt = (fmt or "txt").lower()
    if _fmt not in ("txt", "json"):
        raise HTTPException(400, "模板格式仅支持 txt 或 json")
    docs_dir = Path(__file__).resolve().parent.parent.parent / "docs"
    path = docs_dir / f"屏蔽词字典模板.{_fmt}"
    if not path.exists():
        raise HTTPException(404, "模板文件不存在，请检查安装目录 docs/ 是否完整")
    media = "text/plain; charset=utf-8" if _fmt == "txt" else "application/json; charset=utf-8"
    filename = f"屏蔽词字典模板.{_fmt}"
    from urllib.parse import quote as _quote
    return Response(
        content=path.read_text(encoding="utf-8"),
        media_type=media,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(filename)}"},
    )
