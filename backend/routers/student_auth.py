"""学生认证、个人信息、可用模型、代码运行。"""
import asyncio
import json
import re
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from fastapi import APIRouter, Depends, HTTPException, Request
from datetime import datetime, timezone
from database import get_db
from auth import create_token, get_current_student
from preset_models import CHINESE_PROVIDERS
from utils import utcnow, get_client_ip
from utils_sandbox import run_code_isolated
from services.python_flowchart import build_flowchart
from services.login_session import (
    open_session, session_active, same_machine, sanitize_device_id,
    single_device_enabled, conflict_message, idle_seconds,
)
from auth import bearer, decode_token

router = APIRouter(prefix="/student", tags=["student"])

# ── 学生登录账号级失败锁定（跨 worker 共享，与 admin 登录共用 login_lockouts 集合）──
# 原实现仅有 per-IP 限流，分布式代理池轮换 IP 即可对单一学号+邀请码组合爆破；
# 学号通常为顺序编号，邀请码熵有限，账号维度锁定是必要防线。
_STUDENT_LOCKOUT_THRESHOLD = 5   # 连续失败 5 次锁定
_STUDENT_LOCKOUT_SECONDS = 900   # 锁定 15 分钟
_STUDENT_LOCKOUT_WINDOW = 900    # 计数窗口

# P1 终审修复：账号维度全局失败计数与退避——双键锁定（账号+IP）防"远程锁死"，
# 但分布式代理池轮换 IP 时每个 IP 仅贡献少量失败、无任何全局减速，可对已知
# 学号（顺序编号）全速爆破 6 位邀请码。新增无 IP 维度的全局失败计数：达到
# 阈值后该账号的所有登录请求（任意来源）统一退避 sleep——攻击者被迫放慢，
# 正常用户仅登录稍慢（上限 8 秒），不会被锁死。
_STUDENT_GLOBAL_BACKOFF_STEP = 5   # 每累计 5 次失败升一档退避
_STUDENT_GLOBAL_BACKOFF_MAX = 8    # 退避上限秒（2^档 增长）
_STUDENT_GLOBAL_WINDOW = 900       # 全局计数窗口（与双键一致）


def _lockout_username(student_id: str, ip: str = "") -> str:
    # 终审修复（P2）：锁定键加入来源 IP——原仅按账号计数，攻击者对已知学号
    # （多为顺序编号）刷 5 次错误即可远程锁定受害者 15 分钟（课堂场景直接
    # 中断教学）；双键后按 IP 维度隔离，正常用户不受他人扫描影响
    return f"student:{student_id}:{ip or 'unknown'}"  # 前缀区分 admin 账号（username 无前缀）


def _lockout_global_key(student_id: str) -> str:
    """账号维度全局失败计数键（无 IP 维度；student_global 前缀与双键区分）。"""
    return f"student_global:{student_id}"


def _check_student_locked(database, student_id: str, ip: str = "") -> None:
    """登录前检查账号是否被锁定。"""
    import time as _t
    try:
        doc = database["login_lockouts"].find_one({"username": _lockout_username(student_id, ip)})
    except Exception:
        return
    if not doc:
        return
    until = doc.get("locked_until", 0)
    if isinstance(until, datetime):
        until = until.timestamp()
    if until and _t.time() < until:
        remain = int(until - _t.time())
        raise HTTPException(429, f"账号因登录失败次数过多被锁定，请 {remain} 秒后再试")


def _record_student_login_failure(database, student_id: str, ip: str = "") -> None:
    """登录失败 → 累计计数，达到阈值时锁定账号（按账号+IP 双键，防远程锁死）。"""
    import time as _t
    username = _lockout_username(student_id, ip)
    now = _t.time()
    try:
        database["login_lockouts"].update_one(
            {"username": username},
            {"$inc": {"failures": 1}, "$setOnInsert": {"created_at": utcnow()}},
            upsert=True,
        )
        doc = database["login_lockouts"].find_one({"username": username})
        failures = doc.get("failures", 0) if doc else 0
        first = doc.get("created_at", 0) if doc else 0
        if isinstance(first, datetime):
            # created_at 为 UTC naive（TTL 索引要求），timestamp() 需按 UTC 解释
            first = first.replace(tzinfo=timezone.utc).timestamp()
        # 计数窗口过期 → 重置
        if not isinstance(first, (int, float)) or now - first > _STUDENT_LOCKOUT_WINDOW:
            database["login_lockouts"].delete_many({"username": username})
            database["login_lockouts"].update_one(
                {"username": username},
                {"$set": {"failures": 1, "created_at": utcnow()}},
                upsert=True,
            )
            return
        if failures >= _STUDENT_LOCKOUT_THRESHOLD:
            database["login_lockouts"].update_one(
                {"username": username},
                {"$set": {"locked_until": now + _STUDENT_LOCKOUT_SECONDS}},
            )
    except Exception:
        pass  # MongoDB 故障时降级为仅 IP 限流（不阻断正常登录）

    # P1 终审修复：账号级全局失败计数（无 IP 维度）——攻击者轮换 IP 时每个
    # IP 仅贡献少量失败，双键锁定形同虚设；全局计数供登录退避（_backoff_
    # student_login）减速爆破。窗口过期重置，与双键口径一致。
    try:
        gkey = _lockout_global_key(student_id)
        database["login_lockouts"].update_one(
            {"username": gkey},
            {"$inc": {"failures": 1}, "$setOnInsert": {"created_at": utcnow()}},
            upsert=True,
        )
        gdoc = database["login_lockouts"].find_one({"username": gkey})
        gfirst = gdoc.get("created_at", 0) if gdoc else 0
        if isinstance(gfirst, datetime):
            gfirst = gfirst.replace(tzinfo=timezone.utc).timestamp()
        if not isinstance(gfirst, (int, float)) or now - gfirst > _STUDENT_GLOBAL_WINDOW:
            database["login_lockouts"].delete_many({"username": gkey})
            database["login_lockouts"].update_one(
                {"username": gkey},
                {"$set": {"failures": 1, "created_at": utcnow()}},
                upsert=True,
            )
    except Exception:
        pass


async def _backoff_student_login(database, student_id: str) -> None:
    """账号级全局退避（async 协程）：按全局失败次数对登录请求 sleep 2^档 秒（上限 8 秒）。

    与锁定不同：锁定按账号+IP 双键（防远程锁死）；退避按账号全局（防 IP 轮换
    爆破）。正常用户登录几乎不失败，退避接近 0；被爆破的账号只是登录稍慢，
    不会被锁死。

    终审十二批（性能）：原实现是同步函数、在同步 def 端点（FastAPI 的 anyio
    线程池，默认 40 线程）内 time.sleep 最长 8 秒——攻击者对同一学号并发爆破
    时，每个登录请求都占住一个线程数秒，可占满线程池并挤占 /admin/*、
    /student/* 等其他同步端点的线程。现改为 async 协程 + asyncio.sleep：由
    async dependency（_student_login_backoff）在事件循环上等待——await 挂起
    协程不占线程池；DB 探测经 asyncio.to_thread 执行，不阻塞事件循环。
    登录端点本身保持同步 def：其 8~10 处 pymongo 调用因此仍在线程池执行，
    不阻塞事件循环（若把整个端点改 async 反而会让这些调用阻塞事件循环）。
    """
    try:
        doc = await asyncio.to_thread(
            database["login_lockouts"].find_one,
            {"username": _lockout_global_key(student_id)},
        )
        failures = doc.get("failures", 0) if doc else 0
        if failures >= _STUDENT_GLOBAL_BACKOFF_STEP:
            backoff = min(2 ** (failures // _STUDENT_GLOBAL_BACKOFF_STEP), _STUDENT_GLOBAL_BACKOFF_MAX)
            if backoff >= 1:
                await asyncio.sleep(backoff)
    except Exception:
        pass


async def _student_login_backoff(request: Request, database=Depends(get_db)) -> None:
    """学生登录退避 dependency（终审十二批）：事件循环上执行退避等待。

    挂到 /student/login 端点之前（async dependency 先于端点线程池运行）：
    按请求体中的学号检查账号级全局失败计数，需要退避时 await asyncio.sleep
    ——不占用 anyio 线程池。读取 body 复用 Starlette 的请求体缓存，端点参数
    解析仍能拿到同一 body（非 JSON/空 body 直接返回，不拦截）。仅对"正在被
    爆破的账号"的登录请求有额外开销（一次 find_one + 可能 sleep），正常登录
    直接返回。
    """
    try:
        raw = await request.body()
        if not raw:
            return
        body = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:
        return
    sid = body.get("student_id")
    if isinstance(sid, str) and sid.strip():
        await _backoff_student_login(database, sid.strip())


def _clear_student_lockout(database, student_id: str, ip: str = "") -> None:
    """登录成功时清除锁定记录（含账号级全局计数）。"""
    try:
        database["login_lockouts"].delete_many({"username": _lockout_username(student_id, ip)})
        database["login_lockouts"].delete_many({"username": _lockout_global_key(student_id)})
    except Exception:
        pass


@router.post("/login")
def login(body: dict, request: Request, database=Depends(get_db),
          _backoff=Depends(_student_login_backoff)):
    # 终审十二批：账号级全局退避由 async dependency（_student_login_backoff）
    # 在端点之前于事件循环上执行——同步端点保持在线程池跑 pymongo，退避的
    # sleep 不再占 anyio 线程池（详见 _backoff_student_login 注释）。
    # 速率限制：每 IP 每分钟最多 20 次登录尝试，防暴力破解
    # 修复：改用可信代理校验的客户端 IP——nginx 反代下 request.client.host 恒为
    # nginx 内网地址，原实现全校学生共用一个限流桶，40 人同时登录即全体 429；
    # 且直连时伪造 X-Real-IP 可绕过（utils.get_client_ip 仅采信可信来源）。
    import time as _time
    client_ip = get_client_ip(request)
    now = _time.time()
    rate_key = f"student_login_{client_ip}"
    # 原子化 push + trim：避免并发下 TOCTOU 绕过
    # 设置 expires_at 确保 TTL 索引（expireAfterSeconds=0）能自动清理过期文档
    from datetime import timedelta as _td
    database["rate_limits"].update_one(
        {"_id": rate_key},
        {"$push": {"attempts": {"$each": [now], "$slice": -30}},
         "$set": {"expires_at": utcnow() + _td(minutes=5)}},
        upsert=True,
    )
    doc = database["rate_limits"].find_one({"_id": rate_key})
    attempts = [t for t in (doc.get("attempts", []) if doc else []) if now - t < 60]
    if len(attempts) > 20:
        raise HTTPException(429, "登录尝试过于频繁，请60秒后再试")

    # 终审十三批（P3）：字段类型防护——登录是免鉴权入口（攻击面最大），
    # 非字符串（脚本直调传 int/list）时原 .strip() 抛 AttributeError → 500，
    # 显式 400。退避 dependency 对非字符串 student_id 已自动跳过（见
    # _student_login_backoff 的 isinstance 判定）。
    _sid_raw = body.get("student_id", "")
    _inv_raw = body.get("invite_code", "")
    if not isinstance(_sid_raw, str) or not isinstance(_inv_raw, str):
        raise HTTPException(400, "学号和邀请码必须为字符串")
    student_id = _sid_raw.strip()
    invite_code = _inv_raw.strip()
    if not student_id or not invite_code:
        raise HTTPException(400, "请提供学号和邀请码")
    # 修复（P3）：登录字段长度上限——超长输入无业务意义（学号/邀请码均为
    # 短固定格式），避免脏数据与日志/限流键膨胀；超限 400（与 admin 登录口径一致）
    if len(student_id) > 64 or len(invite_code) > 30:
        raise HTTPException(400, "学号或邀请码长度超出限制")
    # 账号级锁定检查（跨 worker 共享，按账号+IP 双键）
    _check_student_locked(database, student_id, client_ip)
    # 账号级全局退避已上移至 _student_login_backoff dependency（async，事件
    # 循环上执行，不占线程池）——防分布式 IP 池对已知学号全速爆破邀请码
    s = database["students"].find_one({"student_id": student_id, "invite_code": invite_code})
    if not s:
        _record_student_login_failure(database, student_id, client_ip)
        raise HTTPException(401, "学号或邀请码错误")
    if not s.get("is_active", True):
        raise HTTPException(403, "账号已停用")
    class_obj = database["classes"].find_one({"_id": s.get("class_id")})
    if not class_obj or not class_obj.get("is_active", True):
        raise HTTPException(403, "所在班级已停用")
    device_id = sanitize_device_id(body.get("device_id"))
    from contextlib import ExitStack
    from services.mongo_guard import mongo_guard
    from services.login_session import one_student_per_device_enabled, find_other_account_on_device
    from services.attendance import touch_attendance, SOURCE_LOGIN
    # 先锁学生再锁设备，避免两个worker都通过“查无其他账号”后同时登录。
    with ExitStack() as locks:
        locks.enter_context(mongo_guard(database, "login-student:" + str(s["_id"])))
        if device_id:
            locks.enter_context(mongo_guard(database, "login-device:" + device_id))
        s = database["students"].find_one({"_id": s["_id"]})
        if not s or s.get("invite_code") != invite_code or not s.get("is_active", True):
            raise HTTPException(401, "账号或凭据已变更，请重新登录")
        _sess = s.get("session") or {}
        if (single_device_enabled() and session_active(_sess)
                and not same_machine(_sess, device_id, client_ip)):
            raise HTTPException(409, conflict_message(_sess))
        if device_id and one_student_per_device_enabled(database):
            other = find_other_account_on_device(database, device_id, s["_id"])
            if other:
                who = other.get("name") or other.get("student_id") or "其他学生"
                raise HTTPException(409, f"该设备已登录学生「{who}」，请先退出原账号或请老师重置登录；"
                                         "教师可在系统配置中关闭同机多账号限制。")
        _clear_student_lockout(database, student_id, client_ip)
        if s.get("is_placeholder"):
            database["students"].update_one({"_id": s["_id"]}, {"$unset": {"is_placeholder": ""}})
        session_id = open_session(database, s, class_obj, client_ip, device_id,
                                  request.headers.get("user-agent", ""))
    fresh = database["students"].find_one({"_id": s["_id"]}) or s
    touch_attendance(database, fresh, s.get("class_id"), client_ip, device_id, SOURCE_LOGIN,
                     (fresh.get("session") or {}).get("hostname", ""))

    return {
        "token": create_token(str(s["_id"]), "student", version=s.get("token_version", 0),
                              sid=session_id),
        "heartbeat_seconds": max(30, min(120, idle_seconds() // 4)),
        "profile": {
            "id": str(s.get("_id", "")),
            "name": s.get("name", ""),
            "student_id": s.get("student_id", ""),
            "class_name": class_obj.get("class_name", "") if class_obj else "",
            "grade": class_obj.get("grade", "") if class_obj else "",
        },
    }


@router.post("/reset-code")
def reset_code(body: dict, database=Depends(get_db), s: dict = Depends(get_current_student)):
    """学生自助设置邀请码（类似重置密码）。"""
    custom_code = (body.get("new_code") or "").strip()
    if not custom_code:
        raise HTTPException(400, "请输入新邀请码")
    # 修复：原允许 4 位字母数字（约 1470 万组合）作为登录唯一秘密，熵偏低；
    # 提高到 6 位（与服务端 gen_invite_code 的随机段一致）
    if len(custom_code) < 6:
        raise HTTPException(400, "邀请码至少需要6个字符")
    if len(custom_code) > 30:
        raise HTTPException(400, "邀请码不能超过30个字符")
    # 终审四批（P3）：isalnum() 对全角/中文等 Unicode 字符也返回 True（如
    # "邀请码①"），与生成端/登录端 ASCII 校验口径不一致；改用显式 ASCII 正则。
    if not re.fullmatch(r"[A-Za-z0-9]+", custom_code):
        raise HTTPException(400, "邀请码只能包含字母和数字")
    existing = database["students"].find_one({"invite_code": custom_code})
    if existing and str(existing["_id"]) != s["id"]:
        raise HTTPException(400, "该邀请码已被使用，请换一个")
    try:
        # 终审修复（P2）：重置邀请码（学生唯一登录凭据）同步递增 token_version——
        # 原仅 $set 邀请码，旧会话在 8 小时内继续有效；凭据泄露后受害者重置
        # 邀请码，攻击者此前登录的会话仍可冒用其身份。与管理员改密吊销语义对齐。
        # V5.1.1：同步清除登录会话——token_version+1 已吊销全部令牌，会话无人
        # 可续期，不清除则换机登录要等空闲超时（与老师"重置登录"同口径）
        database["students"].update_one(
            {"_id": ObjectId(s["id"])},
            {"$set": {"invite_code": custom_code}, "$inc": {"token_version": 1},
             "$unset": {"session": ""}},
        )
    except DuplicateKeyError:
        # 修复：检查-更新非原子，并发下唯一索引拦截 → 返回友好错误而非 500
        raise HTTPException(400, "该邀请码已被使用，请换一个")
    # 终审修复（P2-03）：重置登录凭据后失效认证缓存——被重置者旧 key 的
    # 5 秒缓存结果内残留旧学生文档（含旧 invite_code/token_version）
    from routers.proxy_common import _auth_cache
    _auth_cache.invalidate_prefix("auth:")
    return {"invite_code": custom_code}


@router.post("/heartbeat")
def heartbeat(database=Depends(get_db), s: dict = Depends(get_current_student)):
    """会话心跳（前端定时调用）：刷新 last_seen，保持单机登录占用。"""
    import time as _t
    sess = s.get("session") or {}
    if sess.get("session_id"):
        updated = database["students"].update_one(
            {"_id": ObjectId(s["id"]), "session.session_id": sess["session_id"]},
            {"$set": {"session.last_seen_ts": _t.time()}})
        if updated.matched_count:
            from services.attendance import touch_attendance
            touch_attendance(database, s, s.get("class_id"), sess.get("ip", ""),
                             sess.get("device_id", ""), hostname=sess.get("hostname", ""))
    return {"ok": True}


@router.post("/logout")
def student_logout(database=Depends(get_db), cred=Depends(bearer)):
    """主动退出：释放登录会话，允许立即在其他机器登录（幂等，令牌无效也返回成功）。"""
    try:
        payload = decode_token(cred.credentials) if cred else {}
    except HTTPException:
        return {"ok": True}
    sid = payload.get("sid")
    if payload.get("role") == "student" and sid:
        try:
            # 仅清除令牌自身对应的会话（session_id 精确匹配）——他机登录后会话已
            # 被替换，旧令牌匹配不到任何会话，不存在"登出他人"的可能；
            # 注（V5.1.1 审查）：不校验 token_version——凭据重置吊销旧令牌后，前端
            # 正是用这张旧令牌调用本接口释放占用，校验版本会让会话继续占用直到空闲
            # 超时（期间换机登录被 409 拒绝）。凭据重置路径现已同步清除会话。
            database["students"].update_one(
                {"_id": ObjectId(payload.get("sub", "")), "session.session_id": sid},
                {"$unset": {"session": ""}})
        except Exception:
            pass
    return {"ok": True}


@router.get("/profile")
def profile(database=Depends(get_db), s: dict = Depends(get_current_student)):
    from config import settings
    now = datetime.now()
    month_start = datetime(now.year, now.month, 1)
    
    used_agg = database["usage_logs"].aggregate([
        {"$match": {
            "student_id": s.get("id"),
            "created_at": {"$gte": month_start}
        }},
        {"$group": {"_id": None, "total": {"$sum": "$total_tokens"}}}
    ])
    used_result = next(used_agg, None)
    used = used_result["total"] if used_result else 0

    rate_doc = database["system_config"].find_one({"_id": "rate_limits"})
    rate_vals = rate_doc.get("values", {}) if rate_doc else {}
    max_hourly = rate_vals.get("max_student_hourly", getattr(settings, "MAX_STUDENT_HOURLY", 60))
    hourly_remaining = -1
    if max_hourly > 0:
        hour_key = now.strftime("%Y%m%d%H")
        # 终审修复：补 kind 过滤——写入侧仅 kind="proxy" 写 hour_key，查询不带
        # kind 时若未来新增其他 kind 复用 hour_key（或存在历史脏数据）会跨域串扰
        doc = database["rate_limits"].find_one({"student_id": s.get("id"), "hour_key": hour_key, "kind": "proxy"})
        used_hourly = doc.get("hourly_count", 0) if doc else 0
        hourly_remaining = max(0, max_hourly - used_hourly)
    
    # 修复：get_current_student 返回的是 to_dict() 结果（_id 已改名为 id），
    # 原写法取 s["_id"] 恒为空字符串，导致前端用 profile.id 判断 is_initiator 时失效
    return {
        "id": str(s.get("id", "")),
        "name": s.get("name", ""),
        "student_id": s.get("student_id", ""),
        "class_name": s.get("class_name", ""),
        "grade": s.get("grade", ""),
        "month_tokens": int(used),
        "hourly_remaining": hourly_remaining,
        "hourly_limit": max_hourly,
    }


@router.get("/models")
def models(database=Depends(get_db), s: dict = Depends(get_current_student)):
    cursor = database["model_configs"].find({"is_active": True}).sort("display_order", 1)
    result = {"chat": [], "code": [], "image": [], "video": [], "audio": []}
    for m in cursor:
        mt = m.get("model_type", "chat")
        item = {
            "id": str(m.get("_id", "")),
            "model_id": m.get("model_id", ""),
            "upstream_model_id": m.get("upstream_model_id") or "",
            "model_name": m.get("model_name", ""),
            "provider": m.get("provider", ""),
            "model_type": mt,
            # 终审十七批（P3）：补 api_format——前端图像页按 model.api_format
            # 判断 Agnes 专用参数，原字段缺失时该判断恒 false，仅剩 model_id
            # 含 "agnes" 的启发式兜底，配置了 api_format=agnes_image 但 ID 不含
            # 关键字的模型会丢失专用尺寸与 URL/Base64 选项。
            "api_format": m.get("api_format", ""),
            "is_chinese": m.get("provider", "") in CHINESE_PROVIDERS,
        }
        if mt in result:
            result[mt].append(item)
        else:
            result["chat"].append(item)
    return result


@router.post("/run-code")
async def run_code(body: dict, s: dict = Depends(get_current_student), database=Depends(get_db)):
    """在隔离沙箱中运行 Python 代码并返回输出（CRIT-1 修复后）。

    V6.4：可选 practice_qid——来自 Python 题库的运行会顺带记录一次练习留痕
    （不改变代码隔离、限流和返回结构；记录失败不影响运行结果）。
    """
    from config import settings
    code = body.get("code", "")
    stdin_text = body.get("stdin", "")
    # 终审十一批（P3）：类型防护——非字符串（脚本直调传 list/int）时
    # code.strip() 抛 AttributeError → 500，改为显式 400
    if not isinstance(code, str) or not isinstance(stdin_text, str):
        raise HTTPException(400, "code 与 stdin 必须为字符串")
    code = code.strip()
    if not code:
        raise HTTPException(400, "代码不能为空")
    if len(code) > 50_000:
        raise HTTPException(400, "代码过长（最大 50000 字符）")
    # 修复（终审）：stdin 限长（64KB）——原无上限可拖垮后端内存
    if len(stdin_text) > 64 * 1024:
        raise HTTPException(400, "标准输入过长（最大 65536 字符）")

    # 修复：沙箱执行限流（无限制时学生可并发刷沙箱进程消耗服务器资源）
    # 终审修复（P2）：check_sandbox_rate 含 MongoDB 原子计数往返
    # （find_one_and_update），同步调用会阻塞事件循环——移出到线程池
    try:
        from utils_sandbox import check_sandbox_rate
        await asyncio.to_thread(check_sandbox_rate, s["id"])
    except PermissionError as _pe:
        raise HTTPException(429, str(_pe))

    timeout = getattr(settings, "CODE_RUN_TIMEOUT", 10) or 10
    # 可选：流程图演示（V6.3）。只有显式请求 flowchart=true 才采集轨迹，
    # 普通运行路径与返回结构保持不变。
    want_flow = body.get("flowchart") is True

    # 终审修复（P1-9）：沙箱执行放入独立线程池（与 notebook_run 对齐）——
    # run_code_isolated 阻塞等待子进程，占用默认执行器会与 DB 往返共享线程，
    # 沙箱并发一高即拖垮全应用。_SANDBOX_EXECUTOR 在 utils_sandbox.py 模块级
    # 定义（默认 32 线程独立池，见 SANDBOX_MAX_WORKERS），此处局部导入避免与测试的 fake 模块冲突。
    from utils_sandbox import _SANDBOX_EXECUTOR, try_enter_sandbox, leave_sandbox
    loop = asyncio.get_running_loop()
    _sid_key = str(s.get("id") or s.get("_id") or "")
    if not try_enter_sandbox(_sid_key):
        raise HTTPException(429, "已有代码正在运行，请等待完成后重试")

    def _run():
        # V4.4.6：统一入口——配置 SANDBOX_URL 时由独立沙箱容器执行（OS 级隔离）
        res = run_code_isolated(
            code, stdin_text=stdin_text, timeout=timeout, prefix="student_run_", trace=want_flow
        )
        flow = build_flowchart(code) if want_flow else None
        return res, flow

    try:
        result, flow = await loop.run_in_executor(_SANDBOX_EXECUTOR, _run)
    finally:
        leave_sandbox(_sid_key)
    out = {
        "stdout": result["stdout"],
        "stderr": result["stderr"] if not result["timed_out"] else f"执行超时（{timeout} 秒），程序可能包含无限循环或耗时过长",
        "returncode": result["returncode"],
    }
    if result["timed_out"]:
        out["returncode"] = -1
    if want_flow:
        out["flowchart"] = flow
        tr = result.get("trace")
        out["trace"] = tr if isinstance(tr, list) else []
        out["trace_truncated"] = bool(result.get("trace_truncated", False))
    practice_qid = body.get("practice_qid")
    if isinstance(practice_qid, str) and re.fullmatch(r"q\d{1,3}", practice_qid) and database is not None:
        try:
            from services import python_practice
            _prog = await asyncio.to_thread(
                python_practice.record_run_event, database, s, practice_qid, code, result)
            if _prog:
                out["practice_recorded"] = True
        except Exception:
            pass
    return out
