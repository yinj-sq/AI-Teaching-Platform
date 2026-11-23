"""多级缓存：本地内存 TTL + Redis 共享缓存。

特性：
- 本地 TTLCache：单 worker 场景，线程安全，零依赖
- Redis Cache：多 worker 场景，跨进程共享，适合协作模式
- 统一接口：get / set / get_or_set / invalidate / invalidate_prefix / stats
- 通过 REDIS_ENABLED 环境变量切换（0=本地，1=Redis）
"""
import json
import logging
import re
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# 占位对象，标记 key 正在被计算（防击穿）
_SENTINEL = object()


def _multi_worker_deployed() -> bool:
    """当前部署是否为多 worker（决定是否走 MongoDB 跨 worker 失效广播）。

    修复（终审）：单 worker 部署（COLLAB_MODE=single 默认，或显式 1 worker）
    无其他进程需要感知失效——此前每次 get 命中都要每 3 秒查一次 Mongo 判定
    跨 worker 失效，单 worker 下纯属浪费往返。
    终审七批（P1）：判定改为委托 utils.deployment_worker_count()——原实现只读
    os.environ，setup.sh 直接 exec gunicorn（从不导出 .env）等路径下
    COLLAB_MODE=multi 会被误判为单 worker，跨 worker 缓存失效广播被整体跳过，
    管理员改模型/班级配置后其他 worker 最长陈旧一个 TTL（300s）。统一函数带
    .env 文件兜底与进程级缓存（热路径不读盘）。
    """
    try:
        from utils import deployment_worker_count
        return deployment_worker_count() > 1
    except Exception:
        return True  # 判定失败（异常环境）保守视为多 worker，行为与修复前一致


class TTLCache:
    """线程安全的本地 TTL 缓存。支持可选 MongoDB 跨 worker 失效广播。"""

    def __init__(self, ttl: float = 60, name: str = "cache", cross_worker: bool = False,
                 maxsize: int = 0):
        self._ttl = ttl
        self._name = name
        self._data: dict = {}
        self._expires: dict = {}
        self._lock = threading.RLock()
        # 修复 H4：容量上限（0=不限）。LLM 缓存 key 为 md5(prompt)，几乎不会被
        # 二次命中，过期条目只能在再次访问时惰性清理——无上限时内存随唯一
        # prompt 数线性增长永不回收。超限时淘汰最早过期的条目。
        self._maxsize = int(maxsize or 0)
        self._hits = 0
        self._misses = 0
        self._cross_worker = cross_worker
        # 版本号缓存：避免每次 get 都查 MongoDB；最长 3 秒拉一次最新版本
        self._cw_versions: dict = {}   # wildcard_pattern -> {"ver": int, "ts": float}
        self._cw_ver_ttl = 3.0

    @staticmethod
    def _copy_out(val):
        """返回值拷贝：仅对 dict/list 做浅拷贝。

        修复（终审）：原实现返回缓存内共享对象——调用方原地修改（如 dict
        加字段、list 排序）会污染后续命中，只读契约靠约定、一处违约即全盘
        失真。拷贝成本对缓存对象（班级列表/模型配置等小对象）可忽略。
        """
        if isinstance(val, (dict, list)):
            return val.copy()
        return val

    def get(self, key: str):
        """读取缓存值。dict/list 类值返回浅拷贝——调用方按需修改不会污染
        缓存内共享对象（原实现返回共享引用，只读契约靠约定）。"""
        with self._lock:
            exp = self._expires.get(key)
            if exp is not None and time.time() < exp:
                # 本地 TTL 未过期 → 检查跨 worker 失效信号
                if self._cross_worker and self._cw_is_stale(key):
                    self._data.pop(key, None)
                    self._expires.pop(key, None)
                    self._misses += 1
                    return None
                val = self._data.get(key)
                if val is _SENTINEL:
                    self._misses += 1
                    return None
                self._hits += 1
                return self._copy_out(val)
            if key in self._data:
                self._data.pop(key, None)
                self._expires.pop(key, None)
            self._misses += 1
            return None

    def set(self, key: str, value) -> None:
        with self._lock:
            self._data[key] = value
            self._expires[key] = time.time() + self._ttl
            if self._maxsize and len(self._data) > self._maxsize:
                # 超限淘汰：移除最早过期的条目（最可能已失效）
                try:
                    oldest = min(self._expires.items(), key=lambda kv: kv[1])[0]
                except ValueError:
                    oldest = None
                if oldest is not None:
                    self._data.pop(oldest, None)
                    self._expires.pop(oldest, None)

    def get_or_set(self, key: str, factory: Callable, ttl: Optional[float] = None):
        val = self.get(key)
        if val is not None:
            return val
        # 修复（P2）：SENTINEL 占位期并发返回 None——其他线程正在执行 factory
        # （最长 5 秒），本线程若直接 return None，调用方（如 admin_models.
        # list_models 直接 return 缓存结果）会把 null 以 200 返回给客户端。
        # 改为轮询等待占位结果（参考同文件 RedisCache.get_or_set 的锁等待
        # 实现）：占位期内每 0.05 秒重读一次；占位超时（factory 执行超过
        # 5 秒）则回落到下方"自身执行"路径，此时 SENTINEL 已被 get() 弹出，
        # 不会与占位线程重复设置，仅可能双方各算一次（原实现同样存在）。
        with self._lock:
            exp = self._expires.get(key)
            if exp is not None and time.time() < exp:
                val = self._data.get(key)
                if val is not _SENTINEL:
                    self._hits += 1
                    return self._copy_out(val)
                poll_until = min(exp, time.time() + 5)
                sentinel_seen = True
            else:
                sentinel_seen = False
        if sentinel_seen:
            while time.time() < poll_until:
                time.sleep(0.05)
                val = self.get(key)
                if val is not None:
                    return val
            self._misses += 1
        with self._lock:
            exp = self._expires.get(key)
            if exp is not None and time.time() < exp:
                val = self._data.get(key)
                if val is not _SENTINEL:
                    self._hits += 1
                    return self._copy_out(val)
            self._data[key] = _SENTINEL
            # 修复：sentinel 未写 _expires 时，并发线程的 get() 会把 sentinel
            # 直接 pop 掉并各自重复执行 factory（防击穿失效）。补写短 TTL 使
            # sentinel 在窗口期内保持"计算中"语义。
            self._expires[key] = time.time() + 5
        try:
            val = factory()
        except Exception:
            with self._lock:
                self._data.pop(key, None)
                self._expires.pop(key, None)
            raise
        effective_ttl = ttl if ttl is not None else self._ttl
        with self._lock:
            self._data[key] = val
            self._expires[key] = time.time() + effective_ttl
        return val

    def _cw_bump(self, key: str):
        """向 MongoDB 写入失效版本号（跨 worker 广播）。

        修复（终审）：单 worker 部署直接返回——无其他 worker 需要感知，
        不发起 Mongo 写入。判定见 _multi_worker_deployed。
        """
        if not _multi_worker_deployed():
            return
        try:
            from database import get_db
            db = get_db()
            db["cache_versions"].update_one(
                {"cache_name": f"{self._name}:{key}"},
                {"$inc": {"version": 1}, "$setOnInsert": {"created_at": time.time()}},
                upsert=True,
            )
        except Exception:
            pass

    def _cw_is_stale(self, key: str) -> bool:
        """检查缓存 key 是否因跨 worker 失效而过期。每 3 秒最多查一次 MongoDB。

        修复（终审）：单 worker 部署直接返回 False——无跨进程失效信号，
        不发起任何 Mongo 查询（此前每次 get 命中都查库判定，纯浪费往返）。

        通过查询 cache_versions 集合中匹配 wildcard 的所有失效记录，
        取最大版本号与本地版本比对——任意更高版本意味着此 key 已被其他 worker 失效。
        """
        if not _multi_worker_deployed():
            return False
        try:
            now = time.time()
            # 找到最佳匹配: key → wildcard pattern → version
            wildcard = key
            wc_pat = key
            for pat in list(self._cw_versions.keys()):
                try:
                    if re.match(re.escape(pat).replace(r"\*", ".*"), key):
                        wildcard = pat
                        wc_pat = pat
                        break
                except Exception:
                    pass
            cached = self._cw_versions.get(wildcard)
            if cached and now - cached.get("ts", 0) < self._cw_ver_ttl:
                return False  # 最近查过，跳过

            from database import get_db
            db = get_db()
            # 查询所有匹配当前 cache 前缀的失效记录，取最大版本号
            docs = list(db["cache_versions"].find(
                {"cache_name": {"$regex": f"^{re.escape(self._name)}:.*"}},
                {"cache_name": 1, "version": 1},
            ))
            if not docs:
                return False
            # 取全局最大版本作为哨兵
            max_ver = max(d.get("version", 0) for d in docs)
            old_rec = self._cw_versions.get(wildcard)
            # 更新本地版本缓存
            self._cw_versions[wc_pat] = {"ver": max_ver, "ts": now}
            # 终审十八批（P1）：首次观察（wildcard 无本地基线）只建立基线、
            # 不判定失效——原实现对任何未观察过的 key 都按 old=0 比较，
            # 只要 cache_versions 存在本缓存的历史失效记录，set 后的首次
            # get 即被判 stale 弹出（多 worker 部署下写入即蒸发、缓存永远
            # 无法命中）。基线之后的更高版本才是"其他 worker 改过"。
            if old_rec is None:
                return False
            return max_ver > old_rec.get("ver", 0)
        except Exception:
            return False  # MongoDB 不可用时保守使用本地缓存

    def invalidate(self, key: str = None) -> None:
        with self._lock:
            if key is None:
                self._data.clear()
                self._expires.clear()
                if self._cross_worker:
                    self._cw_versions.clear()
                # 修复：全量失效也发跨 worker 广播（同 invalidate_prefix 原理）
                self._cw_bump("__all__")
                return
            # 修复（P2）：先精确匹配——key 含 * 且恰好是某个字面 key（如模型
            # ID 本身含 *）时按字面失效，避免被当作通配符连带失效其他 key。
            # 仅当不存在字面 key 时才走通配符路径（通配符调用方的 key 形如
            # "model:list:*"，几乎不会是某个实际缓存 key 的字面值）。
            if key in self._data:
                self._data.pop(key, None)
                self._expires.pop(key, None)
            elif "*" in key:
                pattern = re.escape(key).replace(r"\*", ".*")
                rgx = re.compile(f"^{pattern}$")
                for k in list(self._data.keys()):
                    if rgx.match(k):
                        self._data.pop(k, None)
                        self._expires.pop(k, None)
                if self._cross_worker:
                    self._cw_bump(key)
                    # 清除 _cw_versions 中所有匹配此 wildcard 的条目，
                    # 使下一次 _cw_is_stale 必须重新查询 MongoDB
                    for pat in list(self._cw_versions.keys()):
                        try:
                            if re.match(re.escape(pat).replace(r"\*", ".*"), key) or re.match(pattern, pat):
                                self._cw_versions.pop(pat, None)
                        except Exception:
                            pass
                return
            else:
                self._data.pop(key, None)
                self._expires.pop(key, None)
        if self._cross_worker:
            self._cw_bump(key)
            self._cw_versions.pop(key, None)

    def invalidate_prefix(self, prefix: str) -> int:
        with self._lock:
            n = 0
            for k in list(self._data.keys()):
                if k.startswith(prefix):
                    self._data.pop(k, None)
                    self._expires.pop(k, None)
                    n += 1
        # 修复：跨 worker 广播失效信号。
        # 原实现只清本地缓存；_cw_is_stale 按"全局最大版本"比对，因此这里 bump 任意
        # 一条版本记录即可让其他 worker 的整类缓存（如 model:list:*）在 ≈3 秒内失效，
        # 避免多 worker 下列表缓存陈旧整个 TTL（120s+）。
        if self._cross_worker:
            self._cw_bump(prefix.rstrip("*") + "*")
            for pat in list(self._cw_versions.keys()):
                try:
                    if pat.startswith(prefix):
                        self._cw_versions.pop(pat, None)
                except Exception:
                    pass
        return n

    def stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            return {
                "name": self._name,
                "size": len(self._data),
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(self._hits / total, 3) if total else 0.0,
            }


class RedisCache:
    """Redis 缓存后端（多 worker 共享）。"""

    def __init__(self, ttl: float = 60, name: str = "cache"):
        self._ttl = ttl
        self._name = name
        self._hits = 0
        self._misses = 0
        self._client = None
        self._lock = threading.Lock()
        # 终审十七批（P1）：运行期故障熔断截止时间——连接失败后 30 秒内
        # 不再尝试建连（否则每个请求都付一次 3s socket_connect_timeout）
        self._down_until = 0.0

    def _mark_down(self):
        self._down_until = time.time() + 30

    @property
    def client(self):
        """延迟连接 Redis（避免导入时阻塞）"""
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is not None:
                return self._client
            # 终审十七批（P1）：熔断期内直接快速失败，由调用方走本地降级路径
            if time.time() < self._down_until:
                raise RuntimeError("Redis 缓存熔断中（近期连接失败），30 秒后自动恢复")
            import redis as _redis
            from config import settings
            _conn_kwargs = dict(
                host=settings.REDIS_HOST or "127.0.0.1",
                port=settings.REDIS_PORT or 6379,
                db=settings.REDIS_DB or 0,
                socket_connect_timeout=3,
                # 终审十八批（P2）：补读超时——未设 socket_timeout 时 redis-py
                # 读操作无限期阻塞，Redis 进程假死（RDB fork 停顿/网络半开）时
                # llm_cache.get/set 会把事件循环挂死（熔断只对"连接失败"生效，
                # 连上但卡住不触发）。2s 超时后走既有异常降级路径回退本地缓存。
                socket_timeout=2,
                socket_keepalive=True,
                health_check_interval=30,
                decode_responses=True,
            )
            if settings.REDIS_PASSWORD:
                _conn_kwargs["password"] = settings.REDIS_PASSWORD
            try:
                self._client = _redis.Redis(**_conn_kwargs)
                self._client.ping()
                logger.info("Redis 缓存已连接: %s:%d db=%d name=%s",
                            settings.REDIS_HOST, settings.REDIS_PORT,
                            settings.REDIS_DB, self._name)
            except Exception as e:
                raise RuntimeError(f"Redis 连接失败 ({settings.REDIS_HOST}:{settings.REDIS_PORT}): {e}")
            return self._client

    def _key(self, key: str) -> str:
        return f"cache:{self._name}:{key}"

    def get(self, key: str):
        try:
            raw = self.client.get(self._key(key))
        except Exception:
            self._mark_down()
            self._misses += 1
            return None
        if raw is None:
            self._misses += 1
            return None
        if raw == "__SENTINEL__":
            self._misses += 1
            return None
        try:
            val = json.loads(raw)
            self._hits += 1
            return val
        except (json.JSONDecodeError, TypeError):
            self._hits += 1
            return raw

    def set(self, key: str, value) -> None:
        try:
            # 修复：统一 JSON 编码（default=str 兼容 datetime 等不可序列化值）——
            # 原实现对 str 原样存储：字符串 "123" 存入后 get 时 json.loads 得 int 123，
            # 类型扭曲；datetime 等值 json.dumps 抛异常被吞（缓存静默不生效）。
            # JSON 往返对 str/int/float/bool 均无损（json.dumps("123") → '"123"'，
            # get 时 json.loads 还原为字符串）。
            val = json.dumps(value, ensure_ascii=False, default=str)
            self.client.setex(self._key(key), int(self._ttl), val)
        except Exception as e:
            logger.debug("Redis set 失败: %s", e)

    def get_or_set(self, key: str, factory: Callable, ttl: Optional[float] = None):
        val = self.get(key)
        if val is not None:
            return val
        # 防击穿：用 SETNX 设置占位锁
        rk = self._key(key)
        lock_key = f"{rk}:lock"
        effective_ttl = int(ttl if ttl is not None else self._ttl)
        try:
            acquired = self.client.set(lock_key, "1", nx=True, ex=5)  # 5 秒锁
        except Exception as e:
            # 终审十七批（P1）：Redis 运行期不可用时的降级——原实现 acquired=False
            # 落入下方"锁已被占用"的 5 秒等待，等待结束后 return self.get(key)
            # （仍为 None），factory 从不执行：REDIS_ENABLED=1 部署中 Redis 宕机
            # 或运行期改配置失败时，所有 get_or_set 端点每请求阻塞 ≥5s 并把
            # null 以 200/500 返回（实测模拟 elapsed=5.03s、result=None、
            # factory 未被调用）。改为立即回落本地执行 factory（语义对齐
            # TTLCache.get_or_set 的"占位超时回落自身执行"路径）：仅损失缓存，
            # 业务不中断。
            logger.warning("Redis 不可用，get_or_set 回落本地执行 factory（key=%s）：%s", key, e)
            self._mark_down()
            return factory()
        if not acquired:
            # 锁已被占用 → 等待并重试（最多等 5 秒），避免直接返回 None
            for _ in range(50):  # 50 × 0.1s = 5s
                time.sleep(0.1)
                val = self.get(key)
                if val is not None:
                    return val
                if time.time() < self._down_until:
                    # 终审十七批（P1）：等待期间 Redis 判定不可用——不再空等
                    # 剩余窗口（每轮 get 已快速失败），立即本地执行 factory
                    logger.warning("Redis 等锁期间判定不可用，get_or_set 回落本地执行 factory（key=%s）", key)
                    return factory()
            # 超时未取到值，最后尝试直接读取（可能锁持有者已写入但还没释放锁）
            return self.get(key)
        try:
            val = factory()
            try:
                # 终审修复（P2-10）：与 set() 统一 JSON 编码（含 default=str）——
                # 原实现对 str/int/float 原样存储：字符串 "123" 存入后 get 时
                # json.loads 得 int 123（类型扭曲），与 set() 行为分叉
                val_str = json.dumps(val, ensure_ascii=False, default=str)
                self.client.setex(rk, effective_ttl, val_str)
            except Exception as e:
                # 终审修复（P2-10）：序列化失败（不可 JSON 化的对象 / __str__
                # 抛错 / 循环引用）不再静默吞掉——原逻辑缓存静默不生效且无任何
                # 记录。警告并返回 None，由调用方走降级路径（回源 DB / 重新计算）。
                logger.warning("Redis get_or_set 序列化失败（key=%s）：%s", key, e)
                return None
            return val
        finally:
            try:
                self.client.delete(lock_key)
            except Exception:
                pass

    def invalidate(self, key: str = None) -> None:
        try:
            if key is None:
                for k in self.client.scan_iter(f"cache:{self._name}:*"):
                    self.client.delete(k)
                return
            if "*" in key:
                pattern = f"cache:{self._name}:{key}"
                for k in self.client.scan_iter(pattern):
                    self.client.delete(k)
                return
            self.client.delete(self._key(key))
        except Exception as e:
            logger.debug("Redis invalidate 失败: %s", e)

    def invalidate_prefix(self, prefix: str) -> int:
        try:
            pattern = f"cache:{self._name}:{prefix}*"
            n = 0
            for k in self.client.scan_iter(pattern):
                self.client.delete(k)
                n += 1
            return n
        except Exception:
            return 0

    def stats(self) -> dict:
        try:
            size = len(list(self.client.scan_iter(f"cache:{self._name}:*")))
        except Exception:
            size = 0
        total = self._hits + self._misses
        return {
            "name": self._name,
            "backend": "redis",
            "size": size,
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": round(self._hits / total, 3) if total else 0.0,
        }


def _redis_enabled() -> bool:
    """检查 Redis 是否启用（延迟导入 config 避免循环依赖）。"""
    try:
        from config import settings
        return bool(settings.REDIS_ENABLED)
    except Exception:
        return False


def create_cache(ttl: float, name: str, cross_worker: bool = False, maxsize: int = 0):
    """根据配置创建缓存实例（本地或 Redis）。

    maxsize 仅本地 TTLCache 有意义（条目上限，防唯一 key 无限堆积）；
    Redis 后端由服务端 maxmemory + allkeys-lru 约束（见 docker-compose.yml）。
    """
    if _redis_enabled():
        return RedisCache(ttl=ttl, name=name)
    return TTLCache(ttl=ttl, name=name, cross_worker=cross_worker, maxsize=maxsize)


class CacheProxy:
    """缓存句柄代理：对外引用稳定，内部后端可热切换。

    终审十一批（P2）：修复两处相互掩盖的缺陷——
    ① 全局缓存实例原先硬编码 `TTLCache(...)` 而非 `create_cache(...)`，
       `REDIS_ENABLED=1` 的部署里业务缓存（班级/模型/作业/LLM）从来不走 Redis，
       与 .env 注释"1=Redis 缓存（多 worker 共享）"的承诺不符；
    ② `reload_caches()` 只是重新绑定 cache 模块的全局名，而各 router 早已
       `from cache import class_cache` 把旧对象绑到自己的命名空间——重建对
       它们完全无效（管理端保存 Redis 配置后日志打印"全局缓存已重建"，实际
       一个调用点都没换后端），属误导性死代码。
    现在全局名是本代理（引用稳定，import 后不会失效），reload_caches() 只替换
    代理内部的 _impl，所有已导入的调用点立即切到新后端。
    功能不受影响的说明：本地 TTLCache 带 cross_worker 广播（MongoDB 版本号），
    此前多 worker 的一致性本就成立，本修复解决的是"配置与实现不符 + 无效代码"。
    """

    __slots__ = ("_impl", "_ttl", "_name", "_cross_worker", "_maxsize")

    def __init__(self, ttl: float, name: str, cross_worker: bool = False, maxsize: int = 0):
        self._ttl = ttl
        self._name = name
        self._cross_worker = cross_worker
        self._maxsize = maxsize
        self._impl = create_cache(ttl, name, cross_worker=cross_worker, maxsize=maxsize)

    # ── 后端管理 ──
    def rebuild(self) -> None:
        """按当前 REDIS_ENABLED 重建内部后端（引用不变）。"""
        self._impl = create_cache(self._ttl, self._name,
                                  cross_worker=self._cross_worker, maxsize=self._maxsize)

    @property
    def backend(self):
        """当前内部后端实例（调试/测试用）。"""
        return self._impl

    # ── 委托接口（与 TTLCache / RedisCache 一致）──
    def get(self, key: str):
        return self._impl.get(key)

    def set(self, key: str, value) -> None:
        self._impl.set(key, value)

    def get_or_set(self, key: str, factory: Callable, ttl: Optional[float] = None):
        return self._impl.get_or_set(key, factory, ttl)

    def invalidate(self, key: str = None) -> None:
        self._impl.invalidate(key)

    def invalidate_prefix(self, prefix: str) -> int:
        return self._impl.invalidate_prefix(prefix)

    def stats(self) -> dict:
        return self._impl.stats()


# ── 全局缓存 ──
# cross_worker=True: 多 worker 下通过 MongoDB 广播失效信号，使 any worker 的修改在 ≈3 秒内被其他 worker 感知
# （单 worker 部署自动跳过 Mongo 往返，见 _multi_worker_deployed）
class_cache = CacheProxy(ttl=300, name="class", cross_worker=True)
model_cache = CacheProxy(ttl=120, name="model", cross_worker=True)
assignment_cache = CacheProxy(ttl=60, name="assignment", cross_worker=True)
# LLM 响应缓存，按 hash 命中的只读缓存，无需跨 worker
# 修复 H4：maxsize=2000 限制内存上限（唯一 prompt 的条目过期后不再无限堆积）
# 注：maxsize 仅本地后端有意义（Redis 由 maxmemory + allkeys-lru 约束，见 docker-compose）
llm_cache = CacheProxy(ttl=600, name="llm", maxsize=2000)


def reload_caches():
    """按当前 REDIS_ENABLED 设置重建全部全局缓存的内部后端。
    管理员修改 Redis 配置后调用，使变更即时生效——代理引用不变，
    所有已 `from cache import xxx_cache` 的模块自动切换到新后端。
    """
    for _proxy in (class_cache, model_cache, assignment_cache, llm_cache):
        _proxy.rebuild()
    logger.info("全局缓存后端已重建: backend=%s",
                "redis" if _redis_enabled() else "local")
