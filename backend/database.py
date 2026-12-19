"""MongoDB 数据库连接与初始化。"""
import logging
import threading
from datetime import datetime
from pymongo import MongoClient, ASCENDING, DESCENDING
from config import settings

_client = None
_db = None
# 终审修复：单例初始化加锁——启动期多线程（lifespan 初始化 + 首个请求）
# 并发首次调用 get_client/get_db 可能各建一个 MongoClient（连接池翻倍、
# 多余握手、minPoolSize 双份预热）。double-checked locking 保证全进程
# 只建一个。
# V4.4.8 终审修复：必须用 RLock（可重入）——get_db 在持锁状态下调用
# get_client，get_client 内部再次获取同一把锁；threading.Lock 非重入，
# 首次启动（_client 与 _db 均为 None）必然自我死锁，服务卡死在
# "Waiting for application startup."。RLock 允许同一线程嵌套获取。
_init_lock = threading.RLock()


def get_client() -> MongoClient:
    """获取 MongoDB 客户端单例。"""
    global _client
    if _client is None:
        with _init_lock:
            if _client is None:
                _client = MongoClient(
                    settings.DATABASE_URL,
                    serverSelectionTimeoutMS=5000,
                    socketTimeoutMS=20000,
                    connectTimeoutMS=20000,
                    maxPoolSize=100,
                    minPoolSize=10,
                    maxIdleTimeMS=60000,
                )
    return _client


def get_db():
    """获取数据库对象。"""
    global _db
    if _db is None:
        with _init_lock:
            if _db is None:
                _db = get_client()[settings.DATABASE_NAME]
    return _db


def init_db() -> None:
    """首次启动：创建索引 + 初始化管理员。"""
    from auth import hash_password
    
    database = get_db()
    
    admins = database["admins"]
    classes = database["classes"]
    students = database["students"]
    virtual_keys = database["virtual_keys"]
    usage_logs = database["usage_logs"]
    model_configs = database["model_configs"]
    conversation_logs = database["conversation_logs"]
    
    admins.create_index("username", unique=True)
    classes.create_index("class_name", unique=True)
    classes.create_index([("is_active", ASCENDING)])
    students.create_index([("class_id", ASCENDING)])
    # 复合索引：班级+学生ID
    students.create_index([("class_id", ASCENDING), ("student_id", ASCENDING)])
    # 复合索引：班级+激活状态（admin_students 列表常用过滤）
    students.create_index([("class_id", ASCENDING), ("is_active", ASCENDING)])
    # 关键字搜索（按 student_id 升序做前缀索引）
    students.create_index([("student_id", ASCENDING)])
    students.create_index("invite_code", unique=True)
    students.create_index([("is_active", ASCENDING)])
    # V5.2：同机账号检查索引；退出/重置会移除session字段，过期会话按last_seen筛选。
    students.create_index([("session.device_id", ASCENDING)], sparse=True)
    virtual_keys.create_index("api_key", unique=True)
    virtual_keys.create_index("student_id")
    # 复合索引：班级+学生（按班级查密钥时高效）
    virtual_keys.create_index([("class_id", ASCENDING), ("student_id", ASCENDING)])
    virtual_keys.create_index([("is_active", ASCENDING)])
    # 学生默认密钥唯一约束（修复：并发 GET 懒创建默认 key 可能插入多把）
    virtual_keys.create_index(
        [("student_id", ASCENDING), ("kind", ASCENDING)],
        unique=True,
        partialFilterExpression={"kind": {"$exists": True}},
    )
    usage_logs.create_index("student_id")
    usage_logs.create_index("model_name")
    # 终审十七批（P3）：按班级筛选索引——管理端按班级的用量统计（count+find+
    # aggregate 三连查）、/export、DELETE /logs 此前全部全表扫描（conversation_logs
    # 有 class_id 索引而 usage_logs 漏配），90 天日志积累数十万条后显著变慢
    usage_logs.create_index([("class_id", ASCENDING), ("created_at", DESCENDING)])
    usage_logs.create_index([("created_at", ASCENDING)])
    # 复合索引：按学生+时间倒序（用量历史页）
    usage_logs.create_index([("student_id", ASCENDING), ("created_at", DESCENDING)])
    model_configs.create_index("model_id")
    model_configs.create_index([("model_type", ASCENDING)])
    model_configs.create_index([("api_format", ASCENDING)])
    model_configs.create_index([("is_active", ASCENDING)])
    # 复合索引：按类型+激活状态（list_models 过滤）
    model_configs.create_index([("model_type", ASCENDING), ("is_active", ASCENDING)])
    conversation_logs.create_index("student_id")
    conversation_logs.create_index("client_ip")
    conversation_logs.create_index([("created_at", ASCENDING)])
    conversation_logs.create_index([("class_id", ASCENDING)])
    # 复合索引：按学生+时间（学生侧对话历史）
    conversation_logs.create_index([("student_id", ASCENDING), ("created_at", DESCENDING)])

    # ── 修复：用量/对话日志保留策略（90 天 TTL）──
    # 日志集合无限增长会拖慢查询、膨胀磁盘与备份。TTL 字段用 expires_at（UTC，
    # Mongo TTL 监控器按 UTC 比较；created_at 按展示约定为服务器本地时间，
    # 直接建 TTL 会偏差 8 小时）。写入侧（proxy_common._log_usage_and_conversation）
    # 已为每条新日志写 expires_at = utcnow() + 90 天；此处为历史文档补齐并建索引。
    for _log_col in (usage_logs, conversation_logs):
        try:
            from utils import utcnow as _utcnow
            from datetime import timedelta as _td
            # 修复（P2）：回填限定近期数据——无 expires_at 的过滤条件无法命中
            # 任何索引，万级历史日志下每次启动都全表扫描（TTL 索引在回填之后
            # 才建立，见下）。限定 created_at ≥ now-3 天（命中已建的 created_at
            # 索引）后，扫描量收缩到近期写入；极旧且缺 expires_at 的历史文档
            # 属 TTL 机制引入前遗留，保留原清理策略（管理端/日志轮转按需清理），
            # 但不再拖累每次启动的全表扫描。TTL 索引创建顺序保持不变。
            _log_col.update_many(
                {"expires_at": {"$exists": False},
                 "created_at": {"$gte": _utcnow() - _td(days=3)}},
                {"$set": {"expires_at": _utcnow() + _td(days=90)}},
            )
        except Exception:
            pass
        _log_col.create_index([("expires_at", ASCENDING)], expireAfterSeconds=90 * 24 * 3600)

    # === 缺失的关键索引（生产环境必须） ===
    submissions = database["submissions"]
    submissions.create_index([("assignment_id", ASCENDING)])
    submissions.create_index([("student_id", ASCENDING)])
    submissions.create_index([("class_id", ASCENDING)])
    # 复合索引：按作业查某个学生的提交（高频查询）
    submissions.create_index([("assignment_id", ASCENDING), ("student_id", ASCENDING)], unique=True)
    # 按班级+作业筛选
    submissions.create_index([("assignment_id", ASCENDING), ("class_id", ASCENDING)])
    # 按状态过滤（已批改/未批改统计）
    submissions.create_index([("assignment_id", ASCENDING), ("status", ASCENDING)])

    gradings = database["gradings"]
    gradings.create_index("submission_id", unique=True)
    gradings.create_index([("assignment_id", ASCENDING)])
    gradings.create_index([("student_id", ASCENDING)])

    assignments = database["assignments"]
    assignments.create_index([("created_at", DESCENDING)])
    assignments.create_index([("status", ASCENDING)])
    assignments.create_index([("target_class_ids", ASCENDING)])

    workspace_student_settings = database["workspace_student_settings"]
    workspace_student_settings.create_index("student_id", unique=True)

    rate_limits = database["rate_limits"]
    rate_limits.create_index([("student_id", ASCENDING)])
    # ── 修复：限流计数的唯一索引（防高并发 upsert 插入多个同键文档绕过 RPM/小时上限）──
    # 同一学生的"小时计数文档"不携带 minute_key、反之亦然，因此必须用
    # partialFilterExpression 只对携带该键的文档建唯一约束，否则与历史数据冲突。
    # 建索引前先清理历史重复文档（保留最新一条）。
    # V4.4.6：分组键加入 kind——代理/沙箱/轮询按 (sid, key, kind) 各自唯一，
    # 不同 kind 的同分钟文档是合法并存，不能误删。
    # 终审修复：去重聚合改为"目标唯一索引已存在则跳过"——create_index 幂等，
    # 索引在时同键重复文档已被唯一约束拦截、不可能再产生新重复，全量聚合
    # 属纯浪费（数据量大时耗时且锁开销）。多 worker 并发启动时仅"第一个
    # 建索引的 worker"跑一次去重，其余 worker 看到索引已存在直接跳过；
    # 并发去重本身安全（delete_many 按 _id 幂等）。
    try:
        _rate_idx = {i["name"]: i for i in rate_limits.list_indexes()}
    except Exception:
        _rate_idx = {}
    for _field in ("minute_key", "hour_key"):
        _target_name = f"student_id_1_{_field}_1_kind_1"
        _existing_idx = _rate_idx.get(_target_name)
        if _existing_idx is not None and _existing_idx.get("unique") is True:
            continue  # 唯一索引已存在 → 无需去重
        try:
            dupes = rate_limits.aggregate([
                {"$match": {"student_id": {"$ne": None}, _field: {"$ne": None}}},
                {"$group": {
                    "_id": {"student_id": "$student_id", "k": f"${_field}", "kind": "$kind"},
                    "count": {"$sum": 1},
                    "ids": {"$push": "$_id"},
                }},
                {"$match": {"count": {"$gt": 1}}},
            ])
            for _d in dupes:
                _ids = sorted(_d["ids"])  # ObjectId 单调递增，末位为最近插入
                rate_limits.delete_many({"_id": {"$in": _ids[:-1]}})
        except Exception:
            pass
    # 修复：旧部署遗留的同名非唯一索引与唯一索引同名冲突（IndexKeySpecsConflict）。
    # 仅当现有索引**不是**唯一索引时才删除重建；已存在唯一索引时直接跳过，
    # 避免每次启动 drop+重建 造成索引窗口，create_index 对同规格索引幂等。
    # V4.4.6 修复（S2）：旧唯一索引不含 kind 字段——(student_id, minute_key)
    # 唯一约束下同一分钟只能存在一个计数文档，代理请求/沙箱执行/视频轮询
    # 三个 kind 体系的 upsert 互相触发 DuplicateKeyError 串桶、回滚失效
    # （V4.4.3 的 kind 分离设计被索引架空）。旧索引必须先 drop，再以
    # (student_id, key, kind) 重建；旧数据同 (sid, key) 至多一个文档，
    # 重建不会冲突。
    for _idx_name in ("student_id_1_minute_key_1", "student_id_1_hour_key_1"):
        try:
            _existing = next((i for i in rate_limits.list_indexes() if i["name"] == _idx_name), None)
            if _existing is not None:
                rate_limits.drop_index(_idx_name)
        except Exception:
            pass
    try:
        rate_limits.create_index(
            [("student_id", ASCENDING), ("minute_key", ASCENDING), ("kind", ASCENDING)],
            unique=True,
            partialFilterExpression={"minute_key": {"$exists": True}},
            name="student_id_1_minute_key_1_kind_1",
        )
        rate_limits.create_index(
            [("student_id", ASCENDING), ("hour_key", ASCENDING), ("kind", ASCENDING)],
            unique=True,
            partialFilterExpression={"hour_key": {"$exists": True}},
            name="student_id_1_hour_key_1_kind_1",
        )
    except Exception as e:
        logging.getLogger(__name__).warning(
            "rate_limits 唯一索引创建失败（限流防并发绕过不生效）: %s", e
        )
    try:
        for idx in rate_limits.list_indexes():
            key_items = list(idx.get("key", {}).items())
            if key_items == [("created_at", 1)] and idx.get("expireAfterSeconds") == 120:
                rate_limits.drop_index(idx["name"])
    except Exception:
        pass
    rate_limits.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)

    # ── 协作功能集合与索引 ──
    collab_sessions = database["collab_sessions"]
    collab_sessions.create_index("room_id", unique=True)
    collab_sessions.create_index("initiator_id")
    collab_sessions.create_index("status")
    collab_sessions.create_index([("created_at", DESCENDING)])
    # 已结束的会话 30 天后自动清理
    collab_sessions.create_index([("ended_at", ASCENDING)], expireAfterSeconds=30*24*3600, partialFilterExpression={"status": "ended"})

    collab_invitations = database["collab_invitations"]
    collab_invitations.create_index([("room_id", ASCENDING), ("to_id", ASCENDING)])
    collab_invitations.create_index("status")
    collab_invitations.create_index([("created_at", DESCENDING)])
    # 修复：原 responded_at 部分 TTL 索引只覆盖 accepted/rejected 且要求
    # responded_at 存在——pending 邀请不写 responded_at，永不过期形成僵尸数据。
    # 改为无条件 TTL（expires_at，UTC）：所有邀请（含 pending）创建 30 分钟后
    # 自动清理；已响应邀请同样被清理（会话内邀请 30 分钟足够长，且邀请过期
    # 不影响已建立的房间——房间生命周期由 collab_sessions 单独管理）。
    # 时区约定：TTL 字段必须为 UTC（见 utils.utcnow），故用 expires_at 而非
    # created_at（created_at 按展示约定为服务器本地时间，直接建 TTL 会偏差 8 小时）。
    # 先删除旧的部分 TTL 索引（避免两套 TTL 并存语义混乱）
    try:
        collab_invitations.drop_index("responded_at_1")
    except Exception:
        pass
    # 历史遗留文档补齐 expires_at（缺失该字段的文档 TTL 永不触发，补为当前
    # 时间使它们在升级后的 30 分钟内被清理）
    try:
        from utils import utcnow as _utcnow
        collab_invitations.update_many(
            {"expires_at": {"$exists": False}},
            {"$set": {"expires_at": _utcnow()}},
        )
    except Exception:
        pass
    collab_invitations.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)

    # ── 后台任务状态（跨 worker 共享，多 worker 部署必须） ──
    task_store = database["task_store"]
    # 清理 V4.0.3 升级前可能遗留的冲突索引（旧简单索引与新的 partial TTL 同名）
    try:
        task_store.drop_index("created_at_1")
    except Exception:
        pass
    # 已完成/出错/已取消任务 2 小时后自动清理（显式命名避免与其它 created_at_1 冲突）
    # 修复：cancelled 状态纳入 TTL（任务取消端点新增后，取消的任务不应永久残留）
    try:
        _ttl_idx = next((i for i in task_store.list_indexes() if i.get("name") == "task_store_ttl"), None)
        if _ttl_idx is not None:
            _pf = (_ttl_idx.get("partialFilterExpression") or {}).get("status") or {}
            if _pf.get("$in") != ["done", "error", "cancelled"]:
                task_store.drop_index("task_store_ttl")
    except Exception:
        pass
    task_store.create_index(
        [("created_at", ASCENDING)], name="task_store_ttl",
        expireAfterSeconds=2*3600,
        partialFilterExpression={"status": {"$in": ["done", "error", "cancelled"]}},
    )

    # ── 视频任务结算状态（次数结算语义：AI 完成才结算） ──
    # 视频生成为异步任务：创建任务时预占 RPM/hourly 计数，但"1 次使用"在任务
    # completed 时结算（幂等，unique 索引防重复结算）；任务 failed/error 时按
    # 记录的原窗口键回滚创建时的预占计数（失败不算使用）。学生从不轮询时记录
    # 24h 后 TTL 过期清理（计数保留——上游已实际执行生成，视为使用）。
    video_tasks = database["video_tasks"]
    try:
        video_tasks.create_index(
            [("student_id", ASCENDING), ("task_key", ASCENDING)], unique=True)
    except Exception:
        pass
    video_tasks.create_index(
        [("created_at", ASCENDING)], name="video_tasks_ttl", expireAfterSeconds=24 * 3600)

    # ── 管理员登录锁定（跨 worker 共享） ──
    login_lockouts = database["login_lockouts"]
    login_lockouts.create_index("username", unique=True)
    # 锁定记录 1 小时后自动清理（显式命名避免冲突）
    login_lockouts.create_index(
        [("created_at", ASCENDING)], name="login_lockouts_ttl",
        expireAfterSeconds=3600,
    )

    # ── V5.1：学生登录记录（考勤，常态保存，不设 TTL，管理端按需清除）──
    login_records = database["login_records"]
    login_records.create_index([("date", ASCENDING), ("class_id", ASCENDING)])
    login_records.create_index([("student_oid", ASCENDING), ("login_at", DESCENDING)])
    login_records.create_index([("login_at", DESCENDING)])

    # 跨 worker 的短时互斥锁；过期仅清理锁文档，不删除考勤数据。
    database["operation_locks"].create_index("expires_at", expireAfterSeconds=0)

    # ── V5.2：考勤轮次（一天可多轮，常态保存，不设 TTL，管理端按需清除）──
    att_sessions = database["attendance_sessions"]
    # 挂载点（登录/心跳）靠这条索引点查"该班最近一轮"，是热路径
    att_sessions.create_index([("class_id", ASCENDING), ("started_at", DESCENDING)])
    att_sessions.create_index([("date", ASCENDING), ("class_id", ASCENDING)])
    att_sessions.create_index([("started_at", DESCENDING)])

    att_records = database["attendance_records"]
    # 唯一索引保证同一轮次同一学生只有一条记录：并发登录/心跳 upsert 幂等
    att_records.create_index(
        [("session_id", ASCENDING), ("student_oid", ASCENDING)], unique=True)
    att_records.create_index([("class_id", ASCENDING), ("date", ASCENDING)])
    att_records.create_index([("student_oid", ASCENDING)])

    # ── 缓存跨 worker 失效版本号 ──
    cache_versions = database["cache_versions"]
    cache_versions.create_index("cache_name", unique=True)

    admins.update_one(
        {"username": settings.ADMIN_USERNAME},
        {"$setOnInsert": {
            "username": settings.ADMIN_USERNAME,
            "password_hash": hash_password(settings.ADMIN_PASSWORD),
            "created_at": datetime.now(),
        }},
        upsert=True,
    )

    # V6.4：题库练习留痕集合索引（幂等；失败不影响启动，业务路径也会惰性重试）
    try:
        from services.python_practice import ensure_indexes as _ensure_practice_indexes
        _ensure_practice_indexes(database)
    except Exception:
        pass
