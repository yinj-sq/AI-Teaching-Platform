"""后台任务队列，用于异步批处理。

任务状态存储在 MongoDB（跨 worker 共享），解决多 worker 部署下
任务提交到一个 worker 但查询路由到另一个 worker 时返回"任务不存在"的问题。
"""
import atexit
import logging
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from utils import utcnow

logger = logging.getLogger(__name__)

# 修复：原实现每个任务新建一个 daemon 线程（无上限），批量 AI 评分几百份提交时
# 线程数会暴涨。改为有界线程池（任务串行 + 少量并行，避免打爆 CPU/数据库连接）。
_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bg-task")
# 修复（终审）：进程退出时显式关闭线程池（wait=False，不等待在途任务）——
# 否则解释器退出时需 join 全部非 daemon 线程，gunicorn worker 优雅退出被阻塞。
# wait=False 立即放行退出，在途任务随进程销毁（任务状态经 MongoDB 心跳标记，
# 由僵尸清扫兜底，见 cleanup_stale_running）。
atexit.register(_EXECUTOR.shutdown, wait=False)

_TASK_COLLECTION = "task_store"  # MongoDB 集合名（延迟获取 db，避免导入时循环依赖）

# 修复（P2）：MongoDB 不可用时的纯内存任务存储——原注释声称"降级为纯内存
# 模式"但实现没有内存存储：submit_task 插入失败后任务照跑，get_task_status
# 却永远查不到（前端轮询挂起）。现插入失败时把任务文档写入本字典，
# _update/_mark_done/get_task_status/is_cancelled/cancel_task 均先查 Mongo、
# 查不到回退内存，任务状态仍可跟踪。注意：内存态仅本 worker 进程可见，
# 多 worker 下提交与查询落在不同 worker 时仍不可见（MongoDB 恢复后自动
# 回到共享路径，内存条目由 cleanup_old_tasks 按保留期清理）。
_MEMORY_TASKS: dict[str, dict] = {}

# ── 僵尸任务清扫（worker 崩溃遗留的 running 任务）──
_STALE_RUNNING_HOURS = 2          # running 超过 2 小时视为僵尸任务
_STALE_SWEEP_INITIAL_DELAY = 60   # 启动后 60 秒首扫
_STALE_SWEEP_INTERVAL = 1800      # 之后每 30 分钟清扫一次


def _db():
    """延迟获取数据库，避免导入时循环依赖或 MongoDB 未初始化。"""
    from database import get_db
    return get_db()


def submit_task(fn, *args, **kwargs) -> str:
    """提交后台任务，返回 task_id。"""
    tid = uuid.uuid4().hex[:12]
    doc = {
        "_id": tid,
        "status": "running",
        "progress": 0,
        "total": 0,
        "message": "排队中…",
        "result": None,
        "created_at": utcnow(),
        "last_active": utcnow(),  # 终审修复：心跳字段（僵尸任务判定基准）
    }
    try:
        _db()[_TASK_COLLECTION].insert_one(doc)
    except Exception:
        # 修复（P2）：MongoDB 不可用时不再假装"降级为纯内存"——原实现插入
        # 失败后任务照跑，但 get_task_status 查不到任何状态。现在把任务文档
        # 写入进程内存字典，状态写入/查询先 Mongo 后内存（见 _update /
        # get_task_status），任务可跟踪；多 worker 下仅本 worker 可见，
        # MongoDB 恢复后自动回到共享路径
        _MEMORY_TASKS[tid] = dict(doc)
        logger.warning("任务 %s 状态写入 MongoDB 失败，降级为内存跟踪", tid)

    def _runner():
        try:
            result = fn(tid, *args, **kwargs)
            # 修复：任务已被取消（cancel_task 置 cancelled）时不得覆盖回 done——
            # 否则前端轮询永远看不到"已取消"，取消与完成无法区分。
            # 完成态写入走 _mark_done 的"快速路径检查 + 带过滤原子更新"：
            # 即使 is_cancelled 检查与写入之间 cancel_task 抢先成功，
            # 过滤条件（status != cancelled）也会让写入不匹配，任务保持 cancelled
            _mark_done(tid, result)
            try:
                from metrics import inc as _metrics_inc
                _metrics_inc("tasks_done_total")
            except Exception:
                pass
        except Exception as e:
            # 修复（P2）：str(e) 可能含服务器路径等内部信息（如
            # [WinError 2] C:\...），且该 message 会经任务状态接口回显给
            # 前端——message 收敛为异常类型名，细节仅记日志
            logger.warning("后台任务 %s 执行失败: %s", tid, e)
            _update(tid, {"status": "error", "message": f"任务执行失败（{type(e).__name__}）"})
        finally:
            cleanup_old_tasks()

    # 修复：_runner 为无参闭包（通过闭包捕获 tid），submit 不能传参——
    # 传入 tid 会抛 TypeError: _runner() takes 0 positional arguments，
    # 线程池内部异常导致任务状态永远停在"排队中"、任务函数从不执行。
    _EXECUTOR.submit(_runner)
    try:
        from metrics import inc as _metrics_inc
        _metrics_inc("tasks_submitted_total")
    except Exception:
        pass
    return tid


def _update(tid: str, fields: dict):
    """更新 MongoDB 中的任务字段（Mongo 不可用时同步更新内存降级条目）。"""
    try:
        # 终审修复（P2）：所有状态更新同时刷新 last_active 心跳——僵尸判定
        # 改按心跳超时而非绝对 2h，长任务（大批量批改）不再被周期清扫误杀
        _db()[_TASK_COLLECTION].update_one({"_id": tid}, {"$set": {**fields, "last_active": utcnow()}})
    except Exception:
        pass
    # 修复（P2）：内存降级任务的状态同步（内存条目存在时始终更新，写入
    # Mongo 失败也无妨——get_task_status 先查 Mongo 后查内存）
    if tid in _MEMORY_TASKS:
        _MEMORY_TASKS[tid].update({**fields, "last_active": utcnow()})


def _mark_done(tid: str, result):
    """将任务标记为完成（取消保护的原子写入）。

    修复：原实现先 is_cancelled（读）再 _update（写），两步之间 cancel_task
    （过滤 status != "done"）可成功置 cancelled、随后被 done 覆盖——取消语义
    失效。现改为带过滤的原子更新：更新条件要求 status 未被取消，cancel_task
    抢先成功时更新不匹配（modified_count=0），任务保持 cancelled。
    前置 is_cancelled 检查仅作快速路径（避免大部分已完成任务的无效写入），
    真正保证并发正确性的是更新过滤条件本身。
    """
    # 快速路径：已被取消则跳过（避免无效写入）
    if is_cancelled(tid):
        return
    try:
        _db()[_TASK_COLLECTION].update_one(
            {"_id": tid, "status": {"$ne": "cancelled"}},
            {"$set": {"status": "done", "result": result}},
        )
    except Exception:
        pass
    # 修复（P2）：内存降级任务的完成态写入（Mongo 路径未命中时内存条目照常更新）
    if tid in _MEMORY_TASKS and _MEMORY_TASKS[tid].get("status") != "cancelled":
        _MEMORY_TASKS[tid].update({"status": "done", "result": result})


def update_progress(tid: str, progress: int, total: int, message: str = ""):
    """更新任务进度。"""
    upd = {"progress": progress, "total": total}
    if message:
        upd["message"] = message
    _update(tid, upd)


def get_task_status(tid: str) -> dict | None:
    """查询任务状态（任意 worker 均可查询，依赖 MongoDB 共享）。"""
    try:
        doc = _db()[_TASK_COLLECTION].find_one({"_id": tid})
        if doc:
            return {
                "status": doc.get("status"),
                "progress": doc.get("progress", 0),
                "total": doc.get("total", 0),
                "message": doc.get("message", ""),
                "result": doc.get("result"),
                "created_at": doc.get("created_at"),
            }
    except Exception:
        pass
    # 修复（P2）：MongoDB 查不到时回退内存降级条目（见 _MEMORY_TASKS 说明）
    mem = _MEMORY_TASKS.get(tid)
    if mem:
        return {
            "status": mem.get("status"),
            "progress": mem.get("progress", 0),
            "total": mem.get("total", 0),
            "message": mem.get("message", ""),
            "result": mem.get("result"),
            "created_at": mem.get("created_at"),
        }
    return None


def cancel_task(tid: str) -> bool:
    """请求取消后台任务（设置 cancelled 状态，由任务循环每份检查后自行停止）。"""
    try:
        r = _db()[_TASK_COLLECTION].update_one(
            {"_id": tid, "status": {"$ne": "done"}},
            {"$set": {"status": "cancelled", "message": "任务已取消"}},
        )
        if r.modified_count > 0:
            try:
                from metrics import inc as _metrics_inc
                _metrics_inc("tasks_cancelled_total")
            except Exception:
                pass
            return True
    except Exception:
        pass
    # 修复（P2）：内存降级任务的取消（Mongo 无此任务或不可用时走内存条目）
    mem = _MEMORY_TASKS.get(tid)
    if mem and mem.get("status") != "done":
        mem.update({"status": "cancelled", "message": "任务已取消"})
        try:
            from metrics import inc as _metrics_inc
            _metrics_inc("tasks_cancelled_total")
        except Exception:
            pass
        return True
    return False


def is_cancelled(tid: str) -> bool:
    """任务是否已被取消（批量任务循环每份前检查）。"""
    try:
        doc = _db()[_TASK_COLLECTION].find_one({"_id": tid}, {"status": 1})
        if doc is not None:
            return doc.get("status") == "cancelled"
    except Exception:
        pass
    # 修复（P2）：内存降级任务同样参与取消检查
    mem = _MEMORY_TASKS.get(tid)
    return bool(mem) and mem.get("status") == "cancelled"


def cleanup_old_tasks(max_age_seconds: int = 3600):
    """清理超过指定时间的已完成任务。"""
    try:
        cutoff = datetime.now(timezone.utc).timestamp() - max_age_seconds
        _db()[_TASK_COLLECTION].delete_many({
            "status": {"$in": ["done", "error"]},
            "created_at": {"$lt": datetime.fromtimestamp(cutoff, tz=timezone.utc).replace(tzinfo=None)},
        })
    except Exception:
        pass
    # 修复（P2）：内存降级条目同样按保留期清理（防止 MongoDB 不可用期间
    # 长时间运行的进程内存无限增长）。created_at 为 naive UTC（utcnow 写入），
    # 与 Mongo 路径同口径比较（naive UTC 截止时间，避免本地时区偏移误删）
    try:
        _cutoff_naive = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=max_age_seconds)
        for _k in list(_MEMORY_TASKS.keys()):
            _m = _MEMORY_TASKS[_k]
            _ct = _m.get("created_at")
            if _m.get("status") in ("done", "error") and isinstance(_ct, datetime) \
                    and _ct < _cutoff_naive:
                _MEMORY_TASKS.pop(_k, None)
    except Exception:
        pass


def cleanup_stale_running(max_age_hours: int = _STALE_RUNNING_HOURS) -> int:
    """清理僵尸任务：最近心跳（last_active）超过 max_age_hours 仍为 running 的任务标记为 error。

    修复：cleanup_old_tasks 只在 _runner 的 finally 触发——worker 崩溃（进程被杀、
    OOM、部署更新）时任务永远停在 running，前端轮询永久挂起。此处将超时僵尸任务
    标记为 error（前端按 error 收敛轮询并展示失败原因），返回标记数量。
    终审修复（P2）：判定基准从 created_at 改为 last_active 心跳——批量批改等
    合法长任务（几百份提交，>2h 属常态）在持续更新进度时不会被误杀；
    无心跳字段的历史数据回退 created_at 判定。时间均为 naive UTC（utcnow 写入）。
    """
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        cutoff_naive = cutoff.replace(tzinfo=None)
        r = _db()[_TASK_COLLECTION].update_many(
            {
                "status": "running",
                "$or": [
                    {"last_active": {"$lt": cutoff_naive}},
                    # 兼容旧数据：无心跳字段时回退 created_at
                    {"last_active": {"$exists": False}, "created_at": {"$lt": cutoff_naive}},
                ],
            },
            {"$set": {"status": "error", "message": "任务执行超时（worker 可能已重启）"}},
        )
        return r.modified_count
    except Exception:
        return 0


def _jitter(value: float) -> float:
    """周期抖动 ±20%：多 worker 同刻扫库/扫盘会互相放大 DB/磁盘尖峰，
    各 worker 独立随机偏移后错峰执行（每次循环重新采样，避免固定相位）。"""
    return value * (1 + (random.random() - 0.5) * 0.4)


def _start_stale_sweep():
    """模块导入后延迟启动周期清扫线程（daemon，不阻塞导入）。

    修复：僵尸任务清理的启动调用点——main.py 等其他入口不易改动（避免侵入式
    修改），故在 tasks 模块导入时启动一次线程：启动 60 秒后首扫、之后每 30
    分钟一次，把超过 2 小时的 running 任务标记为 error。daemon 线程不阻塞
    导入、不阻止进程退出，MongoDB 不可用时清扫静默跳过。
    修复（终审）：首扫与周期均加 ±20% 随机抖动，多 worker 不同刻扫库。
    """

    def _sweep_loop():
        time.sleep(_jitter(_STALE_SWEEP_INITIAL_DELAY))
        while True:
            n = cleanup_stale_running()
            if n:
                logger.info("僵尸任务清扫：标记 %d 个超时任务为 error", n)
            time.sleep(_jitter(_STALE_SWEEP_INTERVAL))

    t = threading.Thread(target=_sweep_loop, name="task-stale-sweep", daemon=True)
    t.start()


# ── AI 生成媒体文件周期清扫（终审修复 P1-1：2h 自动清理不依赖新文件保存触发）──
# 此前 _prune_generated_dir 仅在新文件保存时惰性触发——学生生成后不再生成时，
# 过期文件无限期留在网盘，"2 小时后自动清除"名不副实。现增加周期清扫线程：
# 每 30 分钟遍历全部学生网盘的 generated_images/、generated_audio/，按
# 2h TTL（及每类 5 个上限）清理，与保存时剪枝共用同一函数。
_MEDIA_SWEEP_INITIAL_DELAY = 90   # 启动 90 秒后首扫
_MEDIA_SWEEP_INTERVAL = 30 * 60   # 之后每 30 分钟一次


def cleanup_expired_generated_media() -> int:
    """清理全部学生网盘中的过期生成媒体（返回删除的文件数）。

    只清理 generated_images/ 与 generated_audio/ 本层文件（非递归，与
    _prune_generated_dir 同判定：按 mtime 超 2h 或超每类 5 个上限）。
    学生已迁移到其他目录的文件不在扫描范围，不会被误删。
    """
    try:
        from routers.proxy_common import _prune_generated_dir, _WORKSPACE_BASE, MAX_GENERATED_FILES_PER_CATEGORY
    except Exception:
        return 0
    removed = 0
    try:
        if not _WORKSPACE_BASE.exists():
            return 0
        for student_dir in _WORKSPACE_BASE.iterdir():
            if not student_dir.is_dir():
                continue
            for subdir in MAX_GENERATED_FILES_PER_CATEGORY:
                dest = student_dir / subdir
                if not dest.is_dir():
                    continue
                removed += _prune_generated_dir(dest, subdir)
        return removed
    except Exception:
        return 0


def cleanup_expired_workspace_files() -> int:
    """按管理端配置的 auto_cleanup_days（默认 30 天）清理过期网盘文件。

    终审修复（P1-4）：原"自动清理周期"仅管理员手动触发——配置了周期却无定时
    执行，"自动清理"名不副实。现纳入周期清扫：每 6 小时执行一次。
    终审修复（P1-1）：全盘周期清理以 auto_cleanup_enabled 显式开关为前提
    （默认关闭）——此前默认开启且删除范围覆盖学生网盘全部非"作业"文件，
    30 天未触碰的学生自建项目/笔记会被静默删除。开关未开启时跳过；
    手动端点 /cleanup（含 /cleanup/preview）不受此开关限制（管理员显式行为）。
    """
    try:
        from routers.admin_workspace import _run_cleanup, _get_settings
        from database import get_db
        db = get_db()
        if not _get_settings(db).get("auto_cleanup_enabled", False):
            return 0
        r = _run_cleanup(db, dry_run=False)
        return int(r.get("files_count", 0))
    except Exception:
        return 0


def _start_media_sweep():
    """周期清扫生成媒体：daemon 线程，MongoDB/目录不可用时静默跳过。

    - 每 30 分钟：清理 generated_images/、generated_audio/ 中超过 2h 保留期
      （或超每类 5 个上限）的文件——保证"2 小时自动清理"不再依赖新文件保存触发；
    - 每 6 小时（12 个周期）：执行一次管理端配置的 30 天网盘自动清理。
    """

    def _media_loop():
        time.sleep(_jitter(_MEDIA_SWEEP_INITIAL_DELAY))
        tick = 0
        while True:
            n = cleanup_expired_generated_media()
            if n:
                logger.info("生成媒体清扫：清理 %d 个过期文件", n)
            tick += 1
            if tick % 12 == 0:
                m = cleanup_expired_workspace_files()
                if m:
                    logger.info("网盘周期清理：按配置周期清理 %d 个过期文件", m)
            time.sleep(_jitter(_MEDIA_SWEEP_INTERVAL))

    t = threading.Thread(target=_media_loop, name="media-sweep", daemon=True)
    t.start()


# ── 清扫线程幂等启动 ──
# 修复（终审）：原模块导入即无条件启动两把线程——同一进程内模块被重复导入
# 或测试多次加载时线程重复拉起。改为模块级标记 + 锁去重，线程只启动一份；
# 多 worker 下各 worker 进程各自持有一份清扫线程属正常（跨进程无法共享
# 线程），配合上面 _jitter 的周期抖动错峰，避免各 worker 同刻扫库/扫盘。
_SWEEP_THREADS_STARTED = False
_SWEEP_THREADS_LOCK = threading.Lock()


def start_sweep_threads() -> None:
    """幂等启动全部周期清扫线程（daemon，重复调用只启动一次）。"""
    global _SWEEP_THREADS_STARTED
    with _SWEEP_THREADS_LOCK:
        if _SWEEP_THREADS_STARTED:
            return
        _SWEEP_THREADS_STARTED = True
    _start_stale_sweep()
    _start_media_sweep()


start_sweep_threads()
