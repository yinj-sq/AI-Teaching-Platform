"""模型同步服务：从聚合器 API 自动获取支持的模型列表。"""
import json
import re
import httpx
import logging
from datetime import datetime
from urllib.parse import urlparse
from config import settings
from utils import UPSTREAM_USER_AGENT

logger = logging.getLogger("model_sync")

# 修复（P2）：/models 响应大小上限（4MB）——异常/恶意上游可返回无界响应体，
# 原 client.get 会整份读入内存，模型同步期间打挂 worker。超过即跳过该上游
MAX_MODELS_RESPONSE = 4 * 1024 * 1024


def _infer_provider(model_id: str) -> str:
    """从 model_id 推断厂商名称。"""
    mid = model_id.lower()
    # 国内厂商（按优先级排列，匹配包含关键词的模型）
    if "deepseek" in mid:
        return "DeepSeek"
    if any(kw in mid for kw in ("qwen", "tongyi", "通义")):
        return "Alibaba"
    if any(kw in mid for kw in ("glm", "chatglm", "zhipu", "智谱")):
        return "Zhipu"
    if any(kw in mid for kw in ("kimi", "moonshot", "月之暗面")):
        return "Moonshot"
    if "minimax" in mid:
        return "MiniMax"
    # MiniMax 语音模型 ID 不带厂商前缀（speech-2.8-hd / asr-1.0）
    if re.match(r"^(speech-\d|asr-\d)", mid):
        return "MiniMax"
    if any(kw in mid for kw in ("doubao", "豆包", "bytedance")):
        return "ByteDance"
    if any(kw in mid for kw in ("kling", "kuaishou", "快手")):
        return "Kuaishou"
    if any(kw in mid for kw in ("ernie", "wenxin", "baidu", "文心", "百度")):
        return "Baidu"
    if any(kw in mid for kw in ("yi-", "lingyi", "零一")):
        return "01.AI"
    if any(kw in mid for kw in ("baichuan", "百川")):
        return "Baichuan"
    if any(kw in mid for kw in ("step-", "stepfun", "阶跃")):
        return "StepFun"
    if any(kw in mid for kw in ("hunyuan", "tencent", "腾讯", "混元")):
        return "Tencent"
    if any(kw in mid for kw in ("spark", "xunfei", "讯飞", "iflytek")):
        return "iFlytek"
    if any(kw in mid for kw in ("sensetime", "商汤")):
        return "SenseTime"
    if any(kw in mid for kw in ("internlm", "internvl", "opengvlab", "shanghai_ai", "intern-s", "intern-")):
        return "ShanghaiAILab"
    if any(kw in mid for kw in ("meituan", "longcat", "美团")):
        return "Meituan"
    if any(kw in mid for kw in ("xiaomi", "mimo", "小米")):
        return "Xiaomi"
    if any(kw in mid for kw in ("opencompass", "compassjudger")):
        return "ShanghaiAILab"
    if "iic" in mid:
        return "Alibaba"
    if "modelscope" in mid:
        return "Alibaba"
    if any(kw in mid for kw in ("antangel", "antgroup", "ant-")):
        return "AntGroup"
    if any(kw in mid for kw in ("huawei", "pangu", "盘古")):
        return "Huawei"
    if any(kw in mid for kw in ("netease", "youdao", "网易")):
        return "NetEase"
    if any(kw in mid for kw in ("megvii", "旷视")):
        return "Megvii"
    if any(kw in mid for kw in ("cloudwalk", "云从")):
        return "Cloudwalk"
    if any(kw in mid for kw in ("yitu", "依图")):
        return "YITU"
    if any(kw in mid for kw in ("kunlun", "昆仑")):
        return "KunlunTech"
    if any(kw in mid for kw in ("facewall", "modelbest", "面壁")):
        return "FaceWall"
    if any(kw in mid for kw in ("langboat", "mengzi", "孟子", "澜舟")):
        return "Langboat"
    if any(kw in mid for kw in ("jd-", "jingdong", "京东")):
        return "JD"
    # 国外厂商
    if "agnes" in mid:
        return "Agnes"
    if any(kw in mid for kw in ("gemini", "nano-banana", "imagen", "veo")):
        return "Google"
    if any(kw in mid for kw in ("gpt", "o1-", "o3-", "o4-", "dall-e", "openai")):
        return "OpenAI"
    if "claude" in mid:
        return "Anthropic"
    if any(kw in mid for kw in ("mistral", "pixtral")):
        return "Mistral"
    if "llama" in mid:
        return "Meta"
    if any(kw in mid for kw in ("stable-", "sd-", "stability")):
        return "Stability"
    if "midjourney" in mid:
        return "Midjourney"
    if "suno" in mid:
        return "Suno"
    if "udio" in mid:
        return "Udio"
    if "runway" in mid:
        return "Runway"
    if "pika" in mid:
        return "Pika Labs"
    if "veo" in mid:
        return "Google"
    if "flux" in mid:
        return "BlackForest"
    if any(kw in mid for kw in ("amazon", "titan", "nova")):
        return "Amazon"
    if any(kw in mid for kw in ("command-r", "cohere", "aya-")):
        return "Cohere"
    return ""


def _models_urls(base_url: str) -> list[str]:
    """根据 Base URL 生成多个可能的 /models 端点 URL。"""
    b = base_url.rstrip("/")
    # 已经是 models 端点
    if b.endswith("/models"):
        return [b]
    # 剥掉已知的 API 端点后缀（V5.3：统一经 utils.strip_known_endpoint，
    # 含 /responses 及带查询串的完整端点）
    from utils import strip_known_endpoint
    b = strip_known_endpoint(b)
    # Gemini（V6.3.1）：OpenAI 兼容入口 /v1beta/openai → /models；
    # 原生 /v1beta → 先试 /openai/models（Bearer），再退回原生 /models（x-goog-api-key）
    if b.endswith("/v1beta/openai"):
        return [f"{b}/models"]
    if b.endswith("/v1beta"):
        return [f"{b}/openai/models", f"{b}/models"]
    # 生成多个可能的 models URL（不同版本前缀）
    candidates = []
    # 如果 base 已经带有 /v1 等版本前缀
    if any(b.endswith(p) for p in ("/v1", "/v2", "/v3", "/v4")):
        candidates.append(f"{b}/models")
    else:
        candidates.append(f"{b}/models")
        candidates.append(f"{b}/v1/models")
    return candidates


async def fetch_aggregator_models() -> list[dict]:
    """从聚合器 API 获取模型列表。依次尝试聚合器默认 URL 和各类型专属 URL。

    兼容两种上游类型：
    - OpenAI 格式：Authorization: Bearer xxx
    - Anthropic 格式：x-api-key: xxx
    """
    raw_urls = []
    for u in [
        settings.AGGREGATOR_BASE_URL,
        settings.CHAT_BASE_URL,
        settings.CODE_BASE_URL,
        settings.IMAGE_BASE_URL,
        settings.VIDEO_BASE_URL,
        settings.AUDIO_BASE_URL,
    ]:
        u = (u or "").strip().rstrip("/")
        if u and u not in raw_urls:
            raw_urls.append(u)
    if not raw_urls:
        logger.error("未配置任何 Base URL")
        return []

    # 兼容两种认证方式（V5.1：附带全局客户端标识头，兼容仅放行特定客户端的中转站）
    from utils import client_profile_headers
    _profile = client_profile_headers(getattr(settings, "UPSTREAM_CLIENT_PROFILE", ""))
    auth_header_sets = [
        {**_profile, "Authorization": f"Bearer {settings.MASTER_API_KEY}", "Accept": "application/json"},
        {**_profile, "x-api-key": settings.MASTER_API_KEY, "Accept": "application/json"},
    ]

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0),
                                # 终审二十一批：统一上游 UA（Cloudflare 托管
                                # 网关按 UA 黑名单拦截库默认标识）
                                headers={"User-Agent": UPSTREAM_USER_AGENT}) as client:
        for base_url in raw_urls:
            _auth_sets = list(auth_header_sets)
            _host = (urlparse(base_url).hostname or "").lower()
            if _host == "generativelanguage.googleapis.com" or _host.endswith(".googleapis.com"):
                # Gemini 原生 ListModels 只认 x-goog-api-key / ?key=（OpenAI 兼容层认 Bearer）
                _auth_sets.append({**_profile, "x-goog-api-key": settings.MASTER_API_KEY,
                                   "Accept": "application/json"})
            for url in _models_urls(base_url):
                for headers in _auth_sets:
                    try:
                        # 修复（P2）：/models 响应大小限制——改流式读取（原
                        # client.get 整份读入内存）。先按 Content-Length 预检
                        # 超限即跳过，再分块累计，超过 MAX_MODELS_RESPONSE 中止。
                        # 注意：流模式下不可调用 response.text/.json()（未读完
                        # 会抛异常），解析统一用 json.loads(raw.decode("utf-8"))。
                        async with client.stream("GET", url, headers=headers) as response:
                            # 修复（终审）：f-string → 惰性 % 格式化——日志级别
                            # 过滤时不格式化
                            logger.info("尝试 %s → %s", url, response.status_code)
                            if response.status_code == 404:
                                continue
                            if response.status_code != 200:
                                logger.warning("%s 返回 %s", url, response.status_code)
                                continue
                            clen = response.headers.get("content-length")
                            if clen and clen.isdigit() and int(clen) > MAX_MODELS_RESPONSE:
                                logger.warning("%s Content-Length=%s 超过 %dMB，跳过",
                                               url, clen, MAX_MODELS_RESPONSE // (1024 * 1024))
                                continue
                            chunks = []
                            total = 0
                            _too_large = False
                            async for chunk in response.aiter_bytes():
                                total += len(chunk)
                                if total > MAX_MODELS_RESPONSE:
                                    _too_large = True
                                    logger.warning("%s 响应超过 %dMB，跳过",
                                                   url, MAX_MODELS_RESPONSE // (1024 * 1024))
                                    break
                                chunks.append(chunk)
                            if _too_large:
                                continue
                            raw = b"".join(chunks)
                        try:
                            data = json.loads(raw.decode("utf-8"))
                        except Exception:
                            logger.warning("%s 返回非 JSON 内容（%.100s），跳过", url, raw[:100])
                            continue
                        models = _parse_model_list(data, base_url=base_url)
                        if models:
                            logger.info("从 %s 同步到 %d 个模型", base_url, len(models))
                            return models
                        logger.warning("%s 返回空模型列表，跳过", url)
                    except httpx.HTTPError as e:
                        logger.warning("%s 连接失败：%s", url, e)
                        continue

    logger.error("所有 Base URL 均无法获取模型列表，请检查上游地址或手动添加模型")
    return []


def _parse_model_list(data: dict, base_url: str = "") -> list[dict]:
    """解析 /v1/models 返回数据，提取模型列表。

    兼容 OpenAI 格式 {"data":[{id,...}]} 与 Gemini 原生 ListModels 格式
    {"models":[{name:"models/gemini-...", displayName, supportedGenerationMethods}]}。
    """
    models = []
    # V5.1.1：上游返回 JSON 数组/标量或 data 非列表时视为空列表（原 .get 抛
    # AttributeError → 同步接口 500，而非"跳过该上游、尝试下一个"）
    items = None
    if isinstance(data, dict):
        if isinstance(data.get("data"), list):
            items = data["data"]
        elif isinstance(data.get("models"), list):
            items = data["models"]
    _from_google = (urlparse(base_url or "").hostname or "").lower() in (
        "generativelanguage.googleapis.com",)
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id") or item.get("name") or ""
        model_id = str(raw_id).strip()
        if model_id.startswith("models/"):
            model_id = model_id[7:]
        if not model_id:
            continue
        mid_lower = model_id.lower()
        model_type = "chat"
        if any(kw in mid_lower for kw in ("embedding", "text-embedding")):
            model_type = "embedding"
        elif any(kw in mid_lower for kw in ("tts", "whisper", "speech", "audio", "suno", "udio",
                                            "cosyvoice", "fishaudio", "asr", "t2a")):
            model_type = "audio"
        elif any(kw in mid_lower for kw in ("sora", "kling", "veo", "gen-3", "pika", "runway", "video",
                                             "seedance", "hailuo", "wan2", "-t2v", "-i2v")) \
                or ("minimax-h3" in mid_lower and "image" not in mid_lower):
            model_type = "video"
        elif any(kw in mid_lower for kw in ("dall-e", "diffusion", "midjourney", "flux", "cogview", "image",
                                             "stable-", "seedream", "wanx", "banana",
                                             "grok-2-image", "grok-image", "grok-imagine",
                                             "nano-banana", "gemini-image")):
            model_type = "image"
        elif any(kw in mid_lower for kw in ("coder", "code-", "codex")):
            model_type = "code"
        provider = _infer_provider(model_id)
        if not provider:
            owned_by = item.get("owned_by", "")
            provider = owned_by if owned_by.lower() not in ("system", "unknown", "") else "Unknown"
        # 推断 API 格式：Anthropic 厂商或 claude 系列 → anthropic，其余默认 openai
        api_format = "openai"
        if provider == "Anthropic" or "claude" in mid_lower:
            api_format = "anthropic"
        if model_type in ("image", "video"):
            from services.media_adapters import infer_media_format
            api_format = infer_media_format(model_id, model_type) or "openai"
            if _from_google:
                # Google 官方直连：Gemini 图像走原生 generateContent，Veo 走原生 predictLongRunning
                if model_type == "image" and ("gemini" in mid_lower or "nano-banana" in mid_lower or "image" in mid_lower):
                    api_format = "gemini_image"
                elif model_type == "video" and "veo" in mid_lower:
                    api_format = "veo"
        elif model_type == "audio":
            # MiniMax 原生语音走专用协议（/v1/speech_to_text、/v1/t2a_v2）
            if provider == "MiniMax" and ("asr" in mid_lower or "speech_to_text" in mid_lower):
                api_format = "minimax_asr"
            elif provider == "MiniMax" and ("speech-" in mid_lower or "t2a" in mid_lower):
                api_format = "minimax_tts"
            elif any(kw in mid_lower for kw in ("whisper", "transcribe", "asr")):
                api_format = "openai_asr"
            elif any(kw in mid_lower for kw in ("tts", "speech", "cosyvoice", "audio")):
                api_format = "openai_tts"
        max_tokens = None
        for token_key in ("max_tokens", "max_output_tokens", "output_token_limit"):
            raw_limit = item.get(token_key)
            if raw_limit is None:
                continue
            try:
                max_tokens = int(raw_limit)
            except (TypeError, ValueError):
                max_tokens = None
            break
        display_name = item.get("display_name") or item.get("displayName") or model_id
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = model_id
        models.append({
            "model_id": model_id,
            "model_name": display_name.strip(),
            "provider": provider,
            "model_type": model_type,
            "api_format": api_format,
            "max_tokens": max_tokens,
        })
    return models


def sync_models_to_database(models: list[dict], database) -> dict:
    """将获取到的模型同步到数据库。"""
    added = 0
    updated = 0
    skipped = 0
    
    for i, m in enumerate(models):
        existing = database["model_configs"].find_one({
            "model_id": m["model_id"]
        })
        
        if existing:
            # 修复：同步仅刷新展示字段（model_name / max_tokens）——
            # provider / model_type / api_format 是业务字段，上游推断可能不准
            # （如 claude 系默认 anthropic、图像模型误判 chat），管理员已手工
            # 修正的值不得被同步覆盖；is_active/display_order 同理保留人工配置。
            # 业务字段只在下方"新建模型"分支写入。
            if (existing.get("model_name") == m["model_name"]
                    and (m.get("max_tokens") is None or existing.get("max_tokens") == m.get("max_tokens"))):
                skipped += 1
                continue
            updates = {
                "model_name": m["model_name"],
                "updated_at": datetime.now(),
            }
            if m.get("max_tokens") is not None:
                updates["max_tokens"] = m.get("max_tokens")
            database["model_configs"].update_one(
                {"_id": existing["_id"]},
                {"$set": updates}
            )
            updated += 1
        else:
            # 添加新模型（默认停用，需管理员手动授权）
            doc = {
                "display_order": i,
                "model_id": m["model_id"],
                "model_name": m["model_name"],
                "provider": m["provider"],
                "model_type": m["model_type"],
                "api_format": m.get("api_format", "openai"),
                "is_active": False,  # 新同步的模型默认停用，需管理员授权
                "created_at": datetime.now(),
                "updated_at": datetime.now(),
            }
            if m.get("max_tokens") is not None:
                doc["max_tokens"] = m.get("max_tokens")
            database["model_configs"].insert_one(doc)
            added += 1
    
    return {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "total": len(models),
    }
