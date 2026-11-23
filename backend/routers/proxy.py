"""核心代理路由（组合器）。

原单文件 2317 行已按职责拆分为：
- proxy_common.py  基础设施：SSL/共享客户端、SSRF 校验、限流信号量与令牌桶、
                   请求排队系统、认证/模型检查、URL 解析、用量日志、媒体持久化
- proxy_chat.py    /models + /chat/completions（OpenAI/Anthropic 兼容，含流式）
- proxy_media.py   /images/generations、/videos/generations、/music/generation、/download

本文件保持 `router` 与 `_queue_processor` / `shutdown_shared_clients` 导出不变，
main.py 无需改动。
"""
from fastapi import APIRouter

from .proxy_chat import router as _chat_router
from .proxy_media import router as _media_router
from .proxy_audio import router as _audio_router
from .proxy_passthrough import router as _passthrough_router
from .proxy_common import (
    shutdown_shared_clients,
    _queue_processor,
)

router = APIRouter(prefix="/v1", tags=["proxy"])
router.include_router(_chat_router)      # /models /chat/completions
router.include_router(_media_router)     # /images/generations /videos/* /music/generation /download*
router.include_router(_audio_router)     # /audio/transcriptions /audio/speech（V5.3）
router.include_router(_passthrough_router)  # /messages（Claude Code） /responses（Codex）

__all__ = ["router", "shutdown_shared_clients", "_queue_processor"]
