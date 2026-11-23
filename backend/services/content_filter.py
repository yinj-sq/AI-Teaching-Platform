"""内容安全过滤：基于屏蔽词字典对 AI 对话输入/输出进行过滤。

加载 docs/屏蔽词字典(无过滤规则).txt（JSON 格式），按场景（chat/media）匹配：
  - terms：关键词精确匹配（归一化后）
  - regex：正则表达式匹配
  - bypass_detection_regex：反绕过检测

匹配结果按 severity 分级：
  - block：直接拦截，返回 wrongText 提示
  - block_or_review：拦截并记录
  - block_or_warn：原意为警告后放行——安全优先，当前统一按拦截处理（防绕过）
"""
import hashlib
import json
import re
import logging
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("content_filter")

# 屏蔽词字典路径（V5.3：默认使用无过滤规则版；旧 docs/屏蔽词字典.txt 保留备用）
_DICT_PATH = Path(__file__).resolve().parent.parent.parent / "docs" / "屏蔽词字典(无过滤规则).txt"
# V5.1：自定义字典（管理端上传，优先于默认字典；删除后回落默认）
_CUSTOM_DICT_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "content_filter" / "custom_dict.json"

# 模块级缓存
_compiled: dict = {}   # scene -> { "terms": set, "regex": [compiled], "categories": [...] }
_loaded: bool = False
_dict_available: bool = False  # 字典是否成功加载（False = 静默关闭，所有内容放行）
_active_source: str = ""       # "default" | "custom"，加载时记录（dict_status 用）
_loaded_at: float = 0.0
# 跨 worker 热更新（V5.1）：管理端上传/重置/重载时把 system_config.content_filter.version
# +1；各 worker 在 check_text 里最多每 60 秒比对一次版本号，不一致即重载——
# 多 worker 部署下字典变更 60 秒内全量生效，无需重启。
_VERSION_CHECK_INTERVAL = 60.0
_last_version_check: float = 0.0
_loaded_version: int = 0


def _contains_cjk(s: str) -> bool:
    """文本是否含中文字符（用于正则分组预筛，见 _load_dict）。"""
    return any('一' <= ch <= '鿿' for ch in s)


# 全角→半角 + 零宽字符删除的转换表（V5.1.1 性能：原逐字符 Python 循环，
# 1MB 中文文本约 350ms；str.translate 在 C 层完成，语义完全一致——零宽字符
# 不受 lower() 影响，先删后删结果相同）
_NORMALIZE_TABLE = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
_NORMALIZE_TABLE[0x3000] = 0x20
for _zw in (0x200B, 0x200C, 0x200D, 0xFEFF):
    _NORMALIZE_TABLE[_zw] = None


def _pattern_has_cjk(pat: str) -> bool:
    """正则模式是否含中文字面量。

    含中文字面量的正则在纯 ASCII 文本上数学上不可能命中（汉字不匹配
    ASCII 字符），可安全分组跳过；JSON 中的 \\uXXXX 转义在解析后即为
    汉字字面量，字符范围类如 [\\u4e00-\\u9fa5] 的起止字符也在汉字区，
    均被本检测覆盖。含 \\w 等 Unicode 属性类但不含汉字字面量的正则
    保留在 ASCII 组（\\w 在 Python re 中可匹配汉字，分组会漏判——
    分组仅做"跳过"决策，漏判只导致该正则仍被全量检查，行为不变）。
    """
    return _contains_cjk(pat)


def _normalize(text: str) -> str:
    """文本归一化：NFC归一化、全角→半角、小写、去除零宽字符、合并连续重复字符。"""
    import unicodedata
    s = unicodedata.normalize('NFC', text)
    # 全角转半角 + 去除零宽字符（translate 表见 _NORMALIZE_TABLE）+ 小写
    s = s.translate(_NORMALIZE_TABLE).lower()
    # 合并连续重复字符（如"傻傻逼逼"→"傻逼"）
    s = re.sub(r'(.)\1+', r'\1', s)
    return s


def _active_dict_path() -> Path:
    """当前生效的字典：自定义字典存在则优先，否则用默认字典。"""
    try:
        if _CUSTOM_DICT_PATH.is_file():
            return _CUSTOM_DICT_PATH
    except OSError:
        pass
    return _DICT_PATH


def _load_dict() -> None:
    """加载并编译屏蔽词字典。"""
    global _loaded, _dict_available, _active_source, _loaded_at
    if _loaded:
        return
    dict_path = _active_dict_path()
    _active_source = "custom" if dict_path == _CUSTOM_DICT_PATH else "default"
    if not dict_path.exists():
        logger.critical("屏蔽词字典不存在，内容过滤已静默关闭: %s。请将字典文件放置到指定路径后重启服务。", dict_path)
        _loaded = True
        _dict_available = False
        return
    try:
        with open(dict_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        logger.critical("加载屏蔽词字典失败，内容过滤已静默关闭: %s", e)
        _loaded = True
        _dict_available = False
        return
    _dict_available = True
    _loaded_at = time.time()

    for scene in ("chat", "media"):
        scene_data = data.get(scene, {})
        categories = scene_data.get("categories", [])
        regex_list = []
        # 预编译每个 category 的正则（避免每次 check_text 重建）
        cat_regex: list[list] = []
        # 性能实测结论（终审）：terms 匹配保留最朴素的逐词 `in` 扫描——
        # 曾尝试两种替代方案并实测均更慢：① 合并 alternation 正则
        # （Python re 对长 alternation 无 trie 优化，逐分支回溯退化）；
        # ② 首字符前缀索引（Python 层 dict 迭代 + 集合查询开销超过
        # C 层 memchr 快速失败）。原实现 177 词 × 1.4 万字 ≈ 2ms/次、
        # 正常对话几百字 ≈ 55µs/次，已是最优；极端 2MB body 已被
        # _read_body_limited 限制，无需为不可能场景引入 pyahocorasick 依赖。
        cat_terms: list[set] = []
        terms_set = set()

        # ⚠ 安全提示（正则来源：默认字典或自定义字典文件，运维可编辑）：
        # 编辑正则时禁用嵌套量词（如 (a+)+、(a|a)*、(a*)*、(a{2,3}){2,}）——
        # Python re 无超时保护，嵌套量词在长输入上会灾难性回溯（ReDoS），
        # 可被学生构造输入触发拖垮 worker。编译失败的正则仅告警跳过，
        # 不影响其余规则。
        for cat in categories:
            cat_terms.append({_normalize(t) for t in cat.get("terms", [])})
            compiled_re = []
            for pattern in cat.get("regex", []):
                try:
                    compiled_re.append(re.compile(pattern, re.IGNORECASE))
                except re.error as e:
                    logger.warning("正则编译失败 [%s]: %s", pattern, e)
            cat_regex.append(compiled_re)
            # 同时加入全局集合
            for term in cat.get("terms", []):
                terms_set.add(_normalize(term))
            for pattern in cat.get("regex", []):
                try:
                    regex_list.append(re.compile(pattern, re.IGNORECASE))
                except re.error:
                    pass

        # 反绕过检测正则
        bypass_regex = []
        for pattern in scene_data.get("bypass_detection_regex", []):
            try:
                r = re.compile(pattern, re.IGNORECASE)
                regex_list.append(r)
                bypass_regex.append(r)
            except re.error as e:
                logger.warning("反绕过正则编译失败 [%s]: %s", pattern, e)

        # 性能优化（V4.4.3）：正则按是否含中文字面量分组。纯 ASCII 文本
        # （学生代码/英文对话，教学场景主流）跳过全部中文正则——实测
        # chat 场景 6KB 文本过滤耗时下降约 57%（32 条 → 7 条）。中文文本
        # 场景不分组，行为与旧版完全一致。
        ascii_regex = [r for r in regex_list if not _pattern_has_cjk(r.pattern)]

        _compiled[scene] = {
            "terms": terms_set,
            "regex": regex_list,
            "regex_ascii": ascii_regex,
            "categories": categories,
            "cat_terms": cat_terms,
            "cat_regex": cat_regex,
            "bypass_regex": bypass_regex,
        }

    _loaded = True
    chat_terms = len(_compiled.get("chat", {}).get("terms", set()))
    media_terms = len(_compiled.get("media", {}).get("terms", set()))
    logger.info("屏蔽词字典已加载: chat=%d词+%d正则, media=%d词+%d正则",
                chat_terms, len(_compiled.get("chat", {}).get("regex", [])),
                media_terms, len(_compiled.get("media", {}).get("regex", [])))


def reload_dict() -> None:
    """强制重新加载屏蔽词字典（热更新用）。"""
    global _loaded, _compiled, _loaded_version
    with _clean_cache_lock:
        _clean_cache.clear()
    _loaded = False
    _compiled = {}
    _load_dict()
    # 同步 DB 版本号：本进程已加载到最新，避免 _check_dict_version 重复触发
    v = _current_dict_version()
    if v >= 0:
        _loaded_version = v


def _current_dict_version() -> int:
    """读取 DB 中的字典版本号（跨 worker 热更新信号）；DB 不可达返回 -1（不触发重载）。"""
    try:
        from database import get_db
        doc = get_db()["system_config"].find_one({"_id": "content_filter"})
        return int(doc.get("version", 0)) if doc else 0
    except Exception:
        return -1


def bump_dict_version() -> int:
    """字典变更后版本号 +1（管理端上传/重置/重载时调用），并返回新版本号。"""
    try:
        from database import get_db
        from pymongo import ReturnDocument
        doc = get_db()["system_config"].find_one_and_update(
            {"_id": "content_filter"},
            {"$inc": {"version": 1}, "$set": {"updated_at": time.time()}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        return int(doc.get("version", 1))
    except Exception:
        return -1


def _check_dict_version() -> None:
    """跨 worker 字典变更检查（check_text 惰性触发，最多每 60 秒一次 DB 查询）。

    check_text 已在调用方全部移入线程池（asyncio.to_thread），此处同步
    find_one 不阻塞事件循环；DB 故障时静默跳过（沿用当前字典，安全方向）。
    """
    global _last_version_check, _loaded_version
    now = time.monotonic()
    if now - _last_version_check < _VERSION_CHECK_INTERVAL:
        return
    _last_version_check = now
    v = _current_dict_version()
    if v >= 0 and v != _loaded_version:
        _loaded_version = v
        reload_dict()


def dict_status() -> dict:
    """当前字典状态（管理端展示用；顺带做一次跨 worker 版本检查）。"""
    _check_dict_version()
    _load_dict()
    if not _dict_available:
        return {"available": False, "source": _active_source or "default",
                "custom_installed": _CUSTOM_DICT_PATH.is_file()}
    out = {"available": True, "source": _active_source,
           "custom_installed": _CUSTOM_DICT_PATH.is_file(),
           "loaded_at": _loaded_at, "scenes": {}}
    for scene in ("chat", "media"):
        d = _compiled.get(scene) or {}
        out["scenes"][scene] = {
            "terms": len(d.get("terms", set())),
            "regex": len(d.get("regex", [])),
            "categories": len(d.get("categories", [])),
        }
    return out


def _validate_dict(data) -> dict:
    """校验字典结构并规整为标准形态；非法时抛 ValueError（含具体原因）。

    标准形态：{"chat": {"categories": [...], "bypass_detection_regex": [...]},
              "media": {...}}。仅提供 chat 或 media 之一时，另一场景复制同款
    规则（媒体生成与对话同等过滤，防上传者漏配导致 media 场景裸奔）。
    """
    if not isinstance(data, dict):
        raise ValueError("字典必须是 JSON 对象")
    scenes = {}
    for scene in ("chat", "media"):
        src = data.get(scene)
        if src is None:
            continue
        if not isinstance(src, dict):
            raise ValueError(f"{scene} 必须是对象")
        cats = src.get("categories", [])
        if not isinstance(cats, list) or not cats:
            raise ValueError(f"{scene}.categories 必须是非空列表")
        norm_cats = []
        for i, cat in enumerate(cats):
            if not isinstance(cat, dict):
                raise ValueError(f"{scene}.categories[{i}] 必须是对象")
            terms = cat.get("terms", [])
            regex = cat.get("regex", [])
            if not isinstance(terms, list) or any(not isinstance(t, str) for t in terms):
                raise ValueError(f"{scene}.categories[{i}].terms 必须是字符串列表")
            if not isinstance(regex, list) or any(not isinstance(r, str) for r in regex):
                raise ValueError(f"{scene}.categories[{i}].regex 必须是字符串列表")
            if len(terms) > 5000 or len(regex) > 200:
                raise ValueError(f"{scene}.categories[{i}] 规则过多（词 ≤5000 / 正则 ≤200）")
            bad_re = next((r for r in regex if _is_dangerous_regex(r)), None)
            if bad_re:
                raise ValueError(f"正则含嵌套量词（ReDoS 风险），已被拒绝：{bad_re[:60]}")
            norm_cats.append({
                "id": str(cat.get("id") or f"cat{i}"),
                "label": str(cat.get("label") or f"分类{i}"),
                "severity": cat.get("severity") if cat.get("severity") in
                            ("block", "block_or_review", "block_or_warn", "allow") else "block",
                "terms": [t for t in terms if t.strip()],
                "regex": regex,
                "wrongText": str(cat.get("wrongText") or "该内容已被过滤"),
                "okText": str(cat.get("okText") or ""),
            })
        bypass = src.get("bypass_detection_regex", [])
        if not isinstance(bypass, list) or any(not isinstance(r, str) for r in bypass):
            raise ValueError(f"{scene}.bypass_detection_regex 必须是字符串列表")
        if len(bypass) > 100:
            raise ValueError(f"{scene}.bypass_detection_regex 过多（≤100）")
        scenes[scene] = {"categories": norm_cats, "bypass_detection_regex": bypass}
    if not scenes:
        raise ValueError("字典需包含 chat 或 media 场景之一")
    if "chat" not in scenes:
        scenes["chat"] = scenes["media"]
    if "media" not in scenes:
        scenes["media"] = scenes["chat"]
    return scenes


# 嵌套量词特征（ReDoS）：编译期静态拒绝——Python re 无超时保护，
# (a+)+ / (a|a)* / (a{2,3}){2,} 在长输入上灾难性回溯
_DANGEROUS_REGEX_PATTERNS = (
    re.compile(r"\(([^()]*[+*][^()]*)\)[+*]"),
    re.compile(r"\(([^()]*\|[^()]*)\)[+*]"),
    re.compile(r"\{[^{}]*,[^{}]*\}[^)]*\)[+*]"),
    re.compile(r"\((?:[^()]*\{[^{}]*\})+\)[+*]"),
)


def _is_dangerous_regex(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except re.error:
        return True  # 编译失败也拒绝（上传场景要求可直接生效）
    return any(p.search(pattern) for p in _DANGEROUS_REGEX_PATTERNS)


def _dict_from_terms(terms: list[str]) -> dict:
    """纯文本词表 → 标准字典结构（chat/media 同规则，severity=block）。"""
    cat = {
        "id": "custom", "label": "自定义屏蔽词", "severity": "block",
        "terms": terms, "regex": [],
        "wrongText": "该内容包含违规词汇，已被过滤。", "okText": "",
    }
    scene = {"categories": [cat], "bypass_detection_regex": []}
    return {"chat": scene, "media": dict(scene, categories=[dict(cat)])}


def install_custom_dict(data) -> dict:
    """保存自定义字典（dict 或纯词表 list[str]）并立即生效。返回统计。

    调用方负责 bump_dict_version() 通知其它 worker。
    """
    if isinstance(data, list):
        terms = [t for t in data if isinstance(t, str) and t.strip()]
        if not terms:
            raise ValueError("词表为空")
        if len(terms) > 20000:
            raise ValueError("词表最多 20000 条")
        data = _dict_from_terms(terms)
    normalized = _validate_dict(data)
    _CUSTOM_DICT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CUSTOM_DICT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_CUSTOM_DICT_PATH)
    reload_dict()
    if not _dict_available:
        # 刚写入的字典加载失败（理论不可达，_validate_dict 已拦截结构问题）
        try:
            _CUSTOM_DICT_PATH.unlink()
        except OSError:
            pass
        reload_dict()
        raise ValueError("字典保存后加载失败，已回退默认字典")
    return dict_status()


def remove_custom_dict() -> dict:
    """删除自定义字典，回落默认字典。"""
    try:
        _CUSTOM_DICT_PATH.unlink()
    except FileNotFoundError:
        pass
    reload_dict()
    return dict_status()


class FilterResult:
    """过滤结果。"""
    __slots__ = ("blocked", "category_id", "category_label", "severity",
                 "wrong_text", "ok_text", "matched_term")

    def __init__(self, blocked: bool = False, category_id: str = "",
                 category_label: str = "", severity: str = "",
                 wrong_text: str = "", ok_text: str = "",
                 matched_term: str = ""):
        self.blocked = blocked
        self.category_id = category_id
        self.category_label = category_label
        self.severity = severity
        self.wrong_text = wrong_text
        self.ok_text = ok_text
        self.matched_term = matched_term

    def to_dict(self) -> dict:
        return {
            "blocked": self.blocked,
            "category": self.category_label,
            "message": self.wrong_text,
            "matched": self.matched_term,
        }


def check_text(text: str, scene: str = "chat") -> FilterResult:
    """检查文本是否命中屏蔽词。

    Args:
        text: 待检查文本
        scene: 场景，"chat" 或 "media"

    Returns:
        FilterResult: blocked=True 表示应拦截
    """
    _check_dict_version()
    _load_dict()
    if not _dict_available:
        # V4.4.6 修复（P1）：fail-open → fail-closed——字典缺失/损坏时此前
        # 静默放行全部内容（合规拦截形同虚设），现改为硬拦截并给出明确提示，
        # 由管理员修复字典文件后重启服务。
        return FilterResult(
            blocked=True, category_id="filter_unavailable", category_label="系统",
            wrong_text="内容过滤服务异常，请联系管理员",
        )

    scene_data = _compiled.get(scene)
    if not scene_data:
        return FilterResult()

    normalized = _normalize(text)

    # 1. 关键词匹配（使用预编译的 per-category 词集，避免每次重建）
    for term in scene_data["terms"]:
        if term in normalized:
            for i, cat_terms_norm in enumerate(scene_data.get("cat_terms", [])):
                if term in cat_terms_norm:
                    cat = scene_data["categories"][i]
                    severity = cat.get("severity", "block")
                    return FilterResult(
                        blocked=severity in ("block", "block_or_review", "block_or_warn"),
                        category_id=cat.get("id", ""),
                        category_label=cat.get("label", ""),
                        severity=severity,
                        wrong_text=cat.get("wrongText", "该内容已被过滤"),
                        ok_text=cat.get("okText", ""),
                        matched_term=term,
                    )

    # 2. 正则匹配（使用预编译的 per-category 正则）
    # NOTE: 正则在原始文本上匹配（正则本身已设置 re.IGNORECASE），
    # 但同时也在归一化文本上匹配，防止全角/分解 Unicode 绕过正则
    # 分组预筛：文本不含中文字符时只检查 ASCII 组正则（含中文字面量的
    # 正则在纯 ASCII 文本上不可能命中），大幅降低学生代码/英文消息成本
    if _contains_cjk(normalized):
        regex_group = scene_data["regex"]
    else:
        regex_group = scene_data.get("regex_ascii") or scene_data["regex"]
    for pattern in regex_group:
        # 优先在归一化文本上匹配（防止 Unicode 绕过）
        m = pattern.search(normalized)
        if not m:
            # 归一化文本未命中，尝试原始文本
            m = pattern.search(text)
        if m:
            matched = m.group(0)
            for i, cat_regex_list in enumerate(scene_data.get("cat_regex", [])):
                for cat_pattern in cat_regex_list:
                    # 在归一化文本和原始文本上都尝试匹配
                    if cat_pattern.search(normalized) or cat_pattern.search(text):
                        cat = scene_data["categories"][i]
                        severity = cat.get("severity", "block")
                        return FilterResult(
                            blocked=severity in ("block", "block_or_review", "block_or_warn"),
                            category_id=cat.get("id", ""),
                            category_label=cat.get("label", ""),
                            severity=severity,
                            wrong_text=cat.get("wrongText", "该内容已被过滤"),
                            ok_text=cat.get("okText", ""),
                            matched_term=matched,
                        )
            # 正则命中但未找到 category，按 block 处理
            return FilterResult(
                blocked=True,
                category_id="regex_match",
                category_label="正则匹配",
                severity="block",
                wrong_text="该内容涉及不安全信息，已被过滤。",
                matched_term=matched,
            )

    return FilterResult()


def check_messages(messages: list, scene: str = "chat") -> Optional[FilterResult]:
    """检查聊天消息列表中的**所有**用户消息。

    安全说明：早期实现仅检查最后一条 user 消息，恶意客户端可将屏蔽内容
    放入更早的 user 轮次绕过过滤——代理会把完整 messages 原样转发给上游
    大模型，因此任何一条 user 消息中的违规内容都会被送达。此处遍历全部
    user 消息，任意一条命中即拦截。

    Args:
        messages: OpenAI 格式消息列表 [{"role": "user", "content": "..."}]
        scene: 场景

    Returns:
        命中时返回对应 FilterResult；未命中返回最后一次检查结果或 None
    """
    last_result: Optional[FilterResult] = None
    for msg in messages:
        # 终审修复（P2）：此前仅检查 user 角色——assistant/system 角色内容（可由
        # 学生构造的历史消息）会原样转发上游，绕过过滤。所有角色文本统一过检。
        if not isinstance(msg, dict):
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            # 多模态消息，提取文本部分
            content = " ".join(
                p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
            )
        last_result = check_text(str(content), scene)
        if last_result and last_result.blocked:
            return last_result
    return last_result


# ── 多段文本检查 + 已检通过缓存（V5.1.1，供 /v1/messages、/v1/responses 透传用）──
# Claude Code / Codex 每一轮都会重发完整历史（system + 全部消息 + 工具结果，常见
# 1~3MB），逐轮全量过检会让同一段历史被反复扫描（实测 1MB 中文约 1.6s CPU）。
# 已检通过的文本段按 (字典加载时刻, 场景, sha1) 记入有容量上限的先进先出缓存：字典热更新后
# _loaded_at 变化，旧条目自然失效；命中过滤的文本不入缓存（每次都重新拦截）。
_CLEAN_CACHE_MAX = 20000
_clean_cache: "dict[str, None]" = {}
_clean_cache_lock = threading.Lock()


def check_texts_cached(texts, scene: str = "chat") -> Optional[FilterResult]:
    """逐段检查文本（任一段命中即返回该结果）；通过的段写入已检缓存。

    返回 None 表示全部通过。与 check_messages 同口径：调用方应传入请求中
    所有会转发上游的文本（全部角色），而不只是最后一条用户输入。
    """
    _check_dict_version()
    _load_dict()
    if not _dict_available or scene not in _compiled:
        return FilterResult(blocked=True, category_id="filter_unavailable", category_label="系统",
                            wrong_text="内容过滤服务异常，请联系管理员")
    generation = f"{_loaded_at:.6f}|{scene}|"
    for text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        key = generation + hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()
        with _clean_cache_lock:
            if key in _clean_cache:
                continue
        result = check_text(text, scene)
        if result.blocked:
            return result
        with _clean_cache_lock:
            _clean_cache[key] = None
            if len(_clean_cache) > _CLEAN_CACHE_MAX:
                # 按插入顺序淘汰最旧的一半（dict 保序），摊还 O(1)
                for old in list(_clean_cache)[: _CLEAN_CACHE_MAX // 2]:
                    _clean_cache.pop(old, None)
    return None
