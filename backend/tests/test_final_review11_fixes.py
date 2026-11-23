"""终审十一批（最后一次全面审查）修复项回归测试。

覆盖（对应审查发现，均已在真实环境实测复现后修复）：
  P0  /admin/usage/conversations/export 双重故障 → 端点必然 500、临时 xlsx 残留磁盘：
      ① BackgroundTasks(func, arg) 构造抛 TypeError（应为 starlette BackgroundTask）
      ② MongoDB 无 $isString 操作符 → 聚合被服务端拒绝（code 168）
  P1  管理员登录 IP/账号内存限流恒不触发——_hit 键值改 dict 后调用方仍按
      len(dict)（恒为 2）与上限比较，两道限流全失效（爆破仅剩 DB 锁定兜底，
      且每次失败都付一次 bcrypt rounds=12 的 CPU 开销）
  P1  AI 批改上游 429/503 退避崩溃——`with Semaphore() as s` 得到 True（bool），
      s.release() 抛 AttributeError 被外层吞成"AI 评估异常"，重试机制整体失效
  P1  关闭协作功能时在线学生不被通知/断开——_ws_map 值是连接集合，
      原实现当单个 WebSocket 用，send_text/close 必抛 AttributeError 被吞
  P3  管理端学生网盘详情页文件全选框改独立 id + 限定容器查找（防御性收敛：
      该页当前是整页替换 #admin-content，与「全选学生」不同时在 DOM，
      原同名写法当时无故障；改名消除字面量重名，避免将来改成弹窗时踩坑）
  P2  REDIS_ENABLED=1 时业务缓存从不走 Redis + reload_caches() 对已导入引用无效
  P2  lifespan 关闭段 set_default_executor(None) 在 Python 3.9+ 抛 TypeError，
      每次停机/重启都 "Application shutdown failed. Exiting."
  P3  沙箱入口类型防护（code/stdin 非字符串→400 而非 500）、教师试运行改用
      _SANDBOX_EXECUTOR、TPD 固定 _id 并发 upsert 撞键兜底、下发目录名类型防护、
      _t 变量名与 time 模块冲突、冗余 f-string、#code-input 死代码、未使用 import

执行：cd backend && pytest tests/test_final_review11_fixes.py -q
"""
import asyncio
import inspect
import os
import pathlib
import re
import sys
import threading

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("ENV", "development")

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _src(rel):
    return (PROJECT / rel).read_text(encoding="utf-8")


def _code(rel):
    """源码去注释视图：仅保留可执行代码，避免断言"旧写法已消失"时误命中
    修复说明注释（注释里通常会引用被修掉的旧写法）。

    行内 `#` 之后的内容按注释剥离；对 JS 用 `//`。字符串内含 # 的行极少，
    且本文件只用它做"旧写法是否残留"的否定断言，误剥离只会更严格。
    """
    return _strip_comments(_src(rel), "//" if rel.endswith(".js") else "#")


def _strip_comments(text, marker="#"):
    """剥离整行与行尾注释（供文件级与函数体级否定断言复用）。"""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith(marker):
            continue
        idx = line.find(marker)
        out.append(line if idx < 0 else line[:idx])
    return "\n".join(out)


# ── P0：对话记录导出双重故障 ─────────────────────────────────────────────

def test_conversations_export_uses_single_background_task():
    """P0-①：必须用 starlette.background.BackgroundTask（单任务）。

    FastAPI 的 BackgroundTasks 是容器类，签名 (tasks: Sequence[BackgroundTask]|None)，
    传 (func, arg) 抛 TypeError → 端点 500 且临时 xlsx 不被清理。
    """
    from starlette.background import BackgroundTask
    from fastapi.background import BackgroundTasks

    # 契约固化：容器类不接受 (func, arg)，单任务类接受
    raised = False
    try:
        BackgroundTasks(lambda p: None, "/tmp/x")
    except TypeError:
        raised = True
    _check("BackgroundTasks(func, arg) 抛 TypeError（故不可用于 FileResponse.background）", raised)
    _check("BackgroundTask(func, arg) 可构造", BackgroundTask(lambda p: None, "/tmp/x") is not None)

    src = _src("backend/routers/admin_usage.py")
    _check("admin_usage 导入 starlette BackgroundTask",
           "from starlette.background import BackgroundTask" in src)
    _check("admin_usage 不再导入 fastapi BackgroundTasks",
           "from fastapi.background import BackgroundTasks" not in _code("backend/routers/admin_usage.py"))
    _check("导出端点使用 BackgroundTask(_cleanup_conv_tmp, tmp_path)",
           "background=BackgroundTask(_cleanup_conv_tmp, tmp_path)" in src
           and "BackgroundTasks(_cleanup_conv_tmp" not in _code("backend/routers/admin_usage.py"))


def test_conversations_export_no_isString_operator():
    """P0-②：MongoDB 不存在 $isString——聚合会被服务端整条拒绝（code 168）。

    正确写法是 {"$eq": [{"$type": <expr>}, "string"]}。
    """
    src = _src("backend/routers/admin_usage.py")
    _check("导出聚合不再使用 $isString", "$isString" not in _code("backend/routers/admin_usage.py"))
    _check("改用 $type + $eq 判定字符串",
           '{"$eq": [{"$type": s}, "string"]}' in src or '"$type"' in src)
    _check("messages 用 $ifNull 兜底缺字段文档", '"$ifNull": ["$messages", []]' in src)


def test_conversations_export_pipeline_runs_on_mongo():
    """P0：聚合管道对真实 MongoDB 可执行（含超长字符串 / 多模态数组 / 缺字段三类文档）。

    MongoDB 不可用时跳过（与其余需要 DB 的用例一致）。
    """
    try:
        from database import get_db
        db = get_db()
        db.command("ping")
    except Exception as e:  # pragma: no cover - 环境相关
        print(f"  [SKIP] MongoDB 不可用，跳过聚合可执行性验证：{type(e).__name__}")
        return

    from datetime import datetime, timedelta
    from utils import utcnow
    coll = db["conversation_logs"]
    probe = [
        {"student_id": "__rv11__", "student_name": "探针长文本", "class_name": "T",
         "messages": [{"role": "user", "content": "中" * 30000}],
         "response_content": "回" * 30000,
         "created_at": datetime.now(), "expires_at": utcnow() + timedelta(hours=1)},
        {"student_id": "__rv11__", "student_name": "探针多模态", "class_name": "T",
         "messages": [{"role": "user", "content": [{"type": "text", "text": "x"}]}],
         "response_content": {"obj": 1},
         "created_at": datetime.now(), "expires_at": utcnow() + timedelta(hours=1)},
        {"student_id": "__rv11__", "student_name": "探针缺字段", "class_name": "T",
         "created_at": datetime.now(), "expires_at": utcnow() + timedelta(hours=1)},
    ]
    ids = [coll.insert_one(d).inserted_id for d in probe]
    try:
        _MAX = 20000
        _trunc = lambda s: {"$concat": [{"$substrCP": [s, 0, _MAX]}, "…（内容过长已截断）"]}
        _is_str = lambda s: {"$eq": [{"$type": s}, "string"]}
        rows = list(coll.aggregate([
            {"$match": {"student_id": "__rv11__"}},
            {"$project": {
                "student_name": 1,
                "messages": {"$map": {"input": {"$ifNull": ["$messages", []]}, "as": "m", "in": {
                    "role": "$$m.role",
                    "content": {"$cond": [
                        _is_str("$$m.content"),
                        {"$cond": [{"$gt": [{"$strLenBytes": "$$m.content"}, _MAX]},
                                   _trunc("$$m.content"), "$$m.content"]},
                        ""]}}}},
                "response_content": {"$cond": [
                    _is_str("$response_content"),
                    {"$cond": [{"$gt": [{"$strLenBytes": "$response_content"}, _MAX]},
                               _trunc("$response_content"), "$response_content"]},
                    ""]},
            }},
        ]))
        by_name = {r.get("student_name"): r for r in rows}
        _check("聚合对三类文档均可执行（不抛 OperationFailure）", len(rows) == 3, f"实际 {len(rows)} 行")
        _long = by_name.get("探针长文本", {})
        _long_content = (_long.get("messages") or [{}])[0].get("content", "")
        _check("超长字符串按码点截断并附提示",
               "内容过长已截断" in _long_content and len(_long_content) <= _MAX + 20,
               f"长度 {len(_long_content)}")
        _multi = by_name.get("探针多模态", {})
        _check("多模态数组 content 走空串分支（不触发 $strLenBytes 类型错误）",
               (_multi.get("messages") or [{}])[0].get("content", None) == ""
               and _multi.get("response_content") == "")
        _check("缺 messages 字段文档不报错且投影为空列表",
               by_name.get("探针缺字段", {}).get("messages") == [])
    finally:
        coll.delete_many({"_id": {"$in": ids}})


# ── P1：管理员登录限流 ──────────────────────────────────────────────────

def test_admin_login_ratelimit_counts_window_hits():
    """P1：_hit 返回窗口内命中数，调用方据此判定（原按 len(dict) 恒为 2）。"""
    from routers import admin_auth as aa
    import time as _t

    sig = inspect.signature(aa._hit)
    _check("_hit 返回类型标注为 int", sig.return_annotation is int, str(sig.return_annotation))

    aa._ip_hits.clear()
    aa._user_hits.clear()
    now = _t.time()
    counts = [aa._hit(aa._ip_hits, "9.9.9.9", now) for _ in range(15)]
    _check("_hit 计数随命中递增", counts[:3] == [1, 2, 3] and counts[-1] == 15, str(counts[-1]))
    rec = aa._ip_hits["9.9.9.9"]
    _check("键值仍为 {times, last} 结构（键回收依赖 last）",
           set(rec.keys()) == {"times", "last"})
    _check("修复前的错误判据 len(rec) 恒为 2（证明原逻辑失效）", len(rec) == 2)
    _check("修复后可越过单 IP 上限（10 次/分钟）",
           aa._hit(aa._ip_hits, "9.9.9.9", now) > aa._LOGIN_MAX_PER_IP)

    # 窗口滑出后计数回落
    later = now + aa._LOGIN_WINDOW + 1
    _check("窗口滑出后计数重新从 1 计", aa._hit(aa._ip_hits, "9.9.9.9", later) == 1)

    # 精确到函数体（文件级否定断言会误命中 _hit 的 docstring 里对旧写法的引用）
    # 终审十七批更新：_user_hits 键改为「用户名:IP」双键（防多 IP 合谋远程锁死
    # 真实管理员），断言同步改为 _user_key 判定
    _rl_body = _strip_comments(inspect.getsource(aa._check_login_ratelimit))
    _check("_check_login_ratelimit 按 _hit 返回值判定，不再用 len(_ip_hits[ip])",
           "if _hit(_ip_hits, ip, now) > _LOGIN_MAX_PER_IP" in _rl_body
           and "if _hit(_user_hits, _user_key, now) > _LOGIN_MAX_PER_USER" in _rl_body
           and 'f"{username}:{ip}"' in _rl_body
           and "len(_ip_hits[" not in _rl_body and "len(_user_hits[" not in _rl_body)
    aa._ip_hits.clear()
    aa._user_hits.clear()


# ── P1：AI 批改退避不再崩溃 ─────────────────────────────────────────────

def test_semaphore_context_manager_returns_bool():
    """P1：固化 threading.Semaphore 上下文管理器语义——__enter__ 返回 True。"""
    sem = threading.Semaphore(2)
    with sem as as_var:
        _check("`with Semaphore() as x` 中 x 是 bool（不是信号量）", as_var is True, repr(as_var))
        _check("bool 无 release 方法（原写法必崩）", not hasattr(as_var, "release"))
    src = _src("backend/routers/admin_assignments_grading.py")
    _check("批改改为持有信号量对象本身（_ai_sem）",
           "_ai_sem = _get_ai_grade_sem()" in src and "with _ai_sem:" in src)
    _check("退避分支用 _ai_sem.release()/acquire()",
           "_ai_sem.release()" in src and "_ai_sem.acquire()" in src)
    _code_g = _code("backend/routers/admin_assignments_grading.py")
    _check("不再出现 `with _get_ai_grade_sem() as _sem`",
           "as _sem:" not in _code_g and " _sem.release()" not in _code_g)


def test_ai_grade_retries_on_upstream_429():
    """P1：上游连续 429 时走完 3 次尝试（退避释放/重获信号量不抛异常）。

    以桩替换 _post_ai_limited 与 time.sleep，仅验证重试次数与不崩溃。
    """
    from routers import admin_assignments_grading as g

    class _Resp:
        status_code = 429
        headers = {}
        def json(self): return {"error": {"message": "rate limited"}}
        @property
        def text(self): return "rate limited"

    calls = {"n": 0, "slept": []}

    def _fake_post(url, *, json_body, headers, timeout, max_bytes=4 * 1024 * 1024):
        calls["n"] += 1
        return _Resp(), b'{"error":{"message":"rate limited"}}'

    class _FakeTime:
        @staticmethod
        def sleep(s): calls["slept"].append(s)

    class _FakeColl:
        def find_one(self, *a, **k): return {"model_id": "m", "is_active": True,
                                            "api_format": "openai", "model_type": "chat"}
        def update_one(self, *a, **k): return None
    class _FakeDB:
        def __getitem__(self, name): return _FakeColl()

    _orig_post, _orig_unchanged = g._post_ai_limited, g._submission_unchanged
    _orig_time = sys.modules["routers.admin_assignments_grading"].__dict__.get("_t")
    try:
        g._post_ai_limited = _fake_post
        g._submission_unchanged = lambda *a, **k: True
        # _ai_do_grade 内部 `import time as _t`，用 sys.modules 注入桩不可行，
        # 故直接允许真实 sleep 但把退避基数验证交给 calls["n"]（1.5s+3s，可接受）
        sub = {"_id": "0" * 24, "student_id": "s1",
               "files": [{"name": "a.py", "content": "print(1)\n"}], "submit_count": 1}
        assignment = {"_id": "1" * 24, "assignment_type": "programming",
                      "description": "题目", "max_score": 100}
        r = g._ai_do_grade(sub, assignment, _FakeDB(), None, "m", expected_submit_count=1)
        _check("连续 429 走完 3 次尝试（退避未崩溃）", calls["n"] == 3, f"实际 {calls['n']} 次")
        _check("最终按上游错误返回而非'AI 评估异常'（证明未落入 except Exception）",
               r.get("ok") is False and "AI 服务错误" in str(r.get("error", "")),
               str(r.get("error"))[:80])
    finally:
        g._post_ai_limited = _orig_post
        g._submission_unchanged = _orig_unchanged


# ── P1：关闭协作时通知并断开全部本地连接 ────────────────────────────────

def test_close_local_ws_iterates_connection_sets():
    """P1：_ws_map 值是连接集合（每学生最多 3 条），必须逐条 send/close。"""
    from collab_hub import hub

    class _FakeWS:
        def __init__(self): self.sent = []; self.closed = None
        async def send_text(self, d): self.sent.append(d)
        async def close(self, code=1000, reason=""): self.closed = (code, reason)

    a, b, c = _FakeWS(), _FakeWS(), _FakeWS()
    _saved_map = dict(hub._ws_map)
    _saved_meta = dict(hub._ws_meta)
    try:
        hub._ws_map.clear()
        hub._ws_map["s1"] = {a, b}   # 多标签页
        hub._ws_map["s2"] = {c}
        asyncio.run(hub._close_local_ws(
            {"type": "collab-disabled", "message": "教师已关闭协作功能"}, {"s2"}))
        _check("多连接学生的每条连接都收到消息", bool(a.sent) and bool(b.sent))
        _check("多连接学生的每条连接都被关闭（4003）",
               a.closed == (4003, "协作功能已关闭") and b.closed == (4003, "协作功能已关闭"))
        _check("skip_ids 中的学生不受影响", c.sent == [] and c.closed is None)
    finally:
        hub._ws_map.clear(); hub._ws_map.update(_saved_map)
        hub._ws_meta.clear(); hub._ws_meta.update(_saved_meta)

    src = _code("backend/collab_hub.py")
    _check("_close_local_ws 遍历连接集合（不再把 set 当单个 ws）",
           "for sid, conns in items:" in src and "for ws in conns:" in src)


# ── P3：网盘文件全选框 id 唯一（防御性收敛）──────────────────────────────

def test_frontend_workspace_file_checkbox_id_unique():
    """P3：学生网盘详情页的文件全选框用独立 id，且限定在 #ws-file-list 内查找。

    说明（审查纠正）：该页是整页替换 #admin-content（带「← 返回」按钮），
    与 tabWorkspace 的「全选学生」不会同时在 DOM 中——原同名写法当时并无
    实际故障。本项是消除字面量重名的防御性收敛：若将来改为叠加在
    #modal-root 的弹窗，全局 querySelector 会命中背景表格那一个。
    """
    app = _src("frontend/app.js")
    _check("文件列表表头使用 ws-file-check-all", 'id="ws-file-check-all"' in app)
    _check("绑定处在 #ws-file-list 容器内查找全选框（不再全局查找）",
           "$('#ws-file-check-all', $('#ws-file-list'))" in app)
    _check("ws-check-all 只在一处被声明为元素 id（tabWorkspace 学生表格）",
           len(re.findall(r'id="ws-check-all"', app)) == 1,
           str(len(re.findall(r'id="ws-check-all"', app))))
    # 静态 id 字面量整体无 ws- 前缀重名
    import collections
    ids = re.findall(r'\bid="([A-Za-z][A-Za-z0-9_\-]*)"', app)
    dup_ws = {k for k, v in collections.Counter(ids).items() if v > 1 and k.startswith("ws")}
    _check("app.js 中 ws- 前缀 id 无重复", not dup_ws, str(dup_ws))


# ── P2：缓存后端可热切换且对已导入引用生效 ──────────────────────────────

def test_cache_proxy_backend_switchable():
    """P2：全局缓存是代理（引用稳定），reload_caches 只换内部后端。"""
    import cache
    from cache import class_cache, llm_cache

    _check("全局缓存为 CacheProxy", type(class_cache).__name__ == "CacheProxy")
    _check("默认（REDIS_ENABLED=0）内部后端为 TTLCache",
           type(class_cache.backend).__name__ == "TTLCache")
    _check("llm_cache 仍保留 maxsize 上限（H4 修复不被撤销）",
           getattr(llm_cache.backend, "_maxsize", 0) == 2000)

    # 委托接口完整
    for m in ("get", "set", "get_or_set", "invalidate", "invalidate_prefix", "stats"):
        _check(f"代理暴露 {m}()", callable(getattr(class_cache, m, None)))

    class_cache.set("rv11", {"v": 1})
    _check("读写正常（返回浅拷贝）", class_cache.get("rv11") == {"v": 1})
    class_cache.invalidate("rv11")
    _check("失效正常", class_cache.get("rv11") is None)

    before = id(class_cache.backend)
    cache.reload_caches()
    _check("reload 后模块级引用与已导入引用仍是同一对象",
           class_cache is cache.class_cache)
    _check("reload 后内部后端实例被替换（对已导入模块同样生效）",
           id(class_cache.backend) != before)

    src = _src("backend/cache.py")
    _check("全局缓存不再硬编码 TTLCache 构造",
           "class_cache = CacheProxy(" in src
           and "class_cache = TTLCache(" not in _code("backend/cache.py"))


# ── P2：优雅停机不再抛 TypeError ─────────────────────────────────────────

def test_lifespan_shutdown_does_not_reset_default_executor():
    """P2：Python 3.9+ 的 set_default_executor(None) 抛 TypeError。"""
    loop = asyncio.new_event_loop()
    try:
        raised = False
        try:
            loop.set_default_executor(None)
        except TypeError:
            raised = True
        _check("set_default_executor(None) 抛 TypeError（原写法必然失败）", raised)
    finally:
        loop.close()

    src = _src("backend/main.py")
    _check("lifespan 不再调用 set_default_executor(None)",
           "set_default_executor(None)" not in _code("backend/main.py"))
    _check("改为持有并关停自建线程池",
           "_db_executor = ThreadPoolExecutor(" in src and "_db_executor.shutdown(wait=False)" in src)


# ── P3：沙箱入口类型防护与执行器一致性 ──────────────────────────────────

def test_sandbox_entrypoints_type_guard_and_executor():
    """P3：三个沙箱入口对 code/stdin 做类型防护；教师试运行用独立线程池。"""
    for rel, label in (
        ("backend/routers/student_notebook.py", "notebook /run"),
        ("backend/routers/student_auth.py", "student /run-code"),
        ("backend/routers/admin_assignments_crud.py", "admin /run-code"),
    ):
        src = _src(rel)
        _check(f"{label} 对 code/stdin 做 isinstance 校验",
               "isinstance(code, str)" in src and "isinstance(stdin_text, str)" in src)
        _check(f"{label} 不再对可能非字符串的值直接 .strip()",
               'body.get("code", "").strip()' not in _code(rel))

    crud = _src("backend/routers/admin_assignments_crud.py")
    _check("教师试运行改用 _SANDBOX_EXECUTOR（与学生端一致）",
           "from utils_sandbox import _SANDBOX_EXECUTOR" in crud
           and "run_in_executor(\n        _SANDBOX_EXECUTOR," in crud)


def test_distribute_dest_dir_type_guard():
    """P3：下发目录名非字符串时不再 500。"""
    src = _src("backend/routers/admin_workspace.py")
    _check("dest_dir 经 isinstance 判定后取值",
           src.count('_raw_dest.strip() if isinstance(_raw_dest, str)') == 2)
    _check("不再直接对 body.get(\"dest_dir\", ...) 调 .strip()",
           'body.get("dest_dir", "下发资料").strip()' not in _code("backend/routers/admin_workspace.py"))


def test_tpd_counter_handles_duplicate_key():
    """P3：TPD 固定 _id 的并发 upsert 撞唯一键有兜底（原未捕获 → 500）。"""
    src = _src("backend/routers/proxy_common.py")
    _check("_check_daily_token_limit 捕获 DuplicateKeyError",
           "except _pymongo_errors.DuplicateKeyError:" in src
           and src.index("def _check_daily_token_limit") < src.index(
               "TPD 计数器读写失败"))
    _check("兜底路径 result 为 None 时安全返回", "return None" in src)


def test_no_shadowed_time_module_and_redundant_fstrings():
    """P3：局部名不再遮蔽 time 模块；冗余 f-string 清除。"""
    g = _src("backend/routers/admin_assignments_grading.py")
    _check("评分维度总分改用 _dim_total（不再遮蔽 `import time as _t`）",
           "_dim_total = sum(" in g and "\n            _t = sum(" not in g)
    _check("批改进度提示不再用无占位符 f-string",
           'results.append(f"⏭' not in g)
    m = _code("backend/routers/proxy_media.py")
    _check("下载响应头不再用无占位符 f-string",
           """f'attachment; filename="download"'""" not in m)


def test_frontend_dead_code_removed():
    """P3：前端移除对已下线 #code-input 的回退分支。"""
    app = _code("frontend/app.js")
    _check("不再引用 #code-input", "'#code-input'" not in app)
    _check("设置邀请码弹窗的 #new-code-input 不受影响", "new-code-input" in app)


def test_no_undefined_names_in_proxy_modules():
    """P3：proxy_chat / proxy_media 的 dict[str, Any] 注解补齐 typing 导入。"""
    for rel in ("backend/routers/proxy_chat.py", "backend/routers/proxy_media.py"):
        src = _src(rel)
        if "dict[str, Any]" in src:
            _check(f"{pathlib.Path(rel).name} 导入 Any", "from typing import Any" in src)


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"终审十一批修复回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        try:
            fn()
        except AssertionError as e:
            print(f"  [FAIL] {e}")
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())