"""Pydantic 请求/响应模型。"""
from datetime import datetime
from typing import Optional, List, Any
from pydantic import BaseModel, ConfigDict, Field


class AdminLogin(BaseModel):
    username: str
    password: str


class AdminInit(BaseModel):
    """V4.4.6：/admin/init 端点已删除（死代码），此 schema 保留仅为兼容历史导入。"""

    username: str
    password: str
    master_api_key: str
    aggregator_base_url: str = "https://api.oneapi.com"


class AdminConfig(BaseModel):
    one_student_per_device: Optional[int] = Field(None, ge=0, le=1)
    master_api_key: Optional[str] = None
    aggregator_base_url: Optional[str] = None
    chat_base_url: Optional[str] = None
    code_base_url: Optional[str] = None
    image_base_url: Optional[str] = None
    video_base_url: Optional[str] = None
    audio_base_url: Optional[str] = None
    public_base_url: Optional[str] = None
    kkfileview_base_url: Optional[str] = None  # 已弃用，保留兼容
    max_rpm: Optional[int] = Field(None, ge=1, le=1000)
    max_student_concurrent: Optional[int] = Field(None, ge=1, le=20)
    max_student_hourly: Optional[int] = Field(None, ge=0, le=10000)
    # 终审四批（P1）：上限 1800 → 900——与 gunicorn 超时封顶（UPSTREAM_TIMEOUT+30，
    # max 900s，见 gunicorn_conf.py）及 nginx 代理超时（930s）对齐。原先可配 1800s，
    # 但 gunicorn 在 900s 即杀 worker、nginx 930s 掐断，配置超过 900s 的请求必被
    # 下游先行中断；三端统一后任意合法配置（5~900s）均不被 nginx/gunicorn 误杀。
    upstream_timeout: Optional[int] = Field(None, ge=5, le=900)
    max_upstream_concurrent: Optional[int] = Field(None, ge=1, le=200)
    upstream_qps: Optional[int] = Field(None, ge=1, le=1000)
    # V5.0（P2-9）：上限对齐容器沙箱 worker 侧硬上限（sandbox_worker.py
    # max(…,30)）——原配置可到 60 但容器模式 >30 被 worker 静默截断，
    # 学生看到"执行超时（60 秒）"与实际被杀时间（30s）不一致；
    # 统一 1~30，前端/提示文案随之对齐。
    code_run_timeout: Optional[int] = Field(None, ge=1, le=30)


class AdminConfigOut(BaseModel):
    upstream_configured: bool = False
    one_student_per_device: int = 1
    master_api_key_masked: str
    aggregator_base_url: str
    chat_base_url: str = ""
    code_base_url: str = ""
    image_base_url: str = ""
    video_base_url: str = ""
    audio_base_url: str = ""
    public_base_url: str = ""
    kkfileview_base_url: str = ""  # 已弃用，保留兼容
    max_rpm: int = 6
    max_student_concurrent: int = 3
    max_student_hourly: int = 60
    upstream_timeout: int = 300
    max_upstream_concurrent: int = 20
    upstream_qps: int = 10
    code_run_timeout: int = 10


class StudentLogin(BaseModel):
    student_id: str
    invite_code: str


class ResetCodeOut(BaseModel):
    invite_code: str


class ClassCreate(BaseModel):
    class_name: str
    grade: Optional[str] = ""


class ClassOut(BaseModel):
    id: str
    class_name: str
    grade: Optional[str] = ""
    is_active: bool
    student_count: int = 0
    active_count: int = 0
    coded_count: int = 0
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class StudentOut(BaseModel):
    id: str
    student_id: Optional[str] = ""
    name: Optional[str] = ""
    class_id: str
    class_name: Optional[str] = ""
    invite_code: Optional[str] = ""
    is_active: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class GenerateCodes(BaseModel):
    class_id: Optional[str] = None
    class_ids: Optional[List[str]] = None
    student_count: Optional[int] = 0


class BatchToggle(BaseModel):
    class_id: Optional[str] = None
    student_ids: Optional[List[str]] = None
    is_active: bool


class ModelIn(BaseModel):
    model_id: str
    # V6.0：上游真实模型 ID（可空）。不同厂商提供同名模型时，平台内 model_id
    # 用作唯一别名（如 deepseek-v3@厂商A），实际发给上游的 model 字段用本值；
    # 留空则与 model_id 相同（历史行为）。
    upstream_model_id: str | None = None
    model_name: str
    provider: str
    model_type: str  # chat | code | image | video | audio
    api_format: str = "openai"  # openai | anthropic | openai_responses | 各媒体协议 | 音频协议
    api_key: str | None = None  # 可选：自定义API Key，默认继承系统配置
    api_url: str | None = None  # 可选：自定义API URL，默认继承系统配置
    max_tokens: int | None = None  # 可选：按模型配置最大输出；OpenAI 兼容留空则不传
    # V5.1：第三方中转站兼容——客户端标识预设（""/browser/claude_code/codex）与自定义附加头
    client_profile: str | None = None
    extra_headers: dict[str, str] | str | None = None
    # V5.3：完整 URL 开关（api_url 原样使用，不再拼接路径）；请求头协议按 URL 后缀自动识别
    full_url: bool = False
    # V5.3：启用 1M 上下文（Anthropic 格式自动附加 anthropic-beta: context-1m-2025-08-07）
    enable_1m_context: bool = False


class ModelOut(ModelIn):
    id: str
    is_active: bool
    is_chinese: bool = False
    has_custom_api: bool = False  # 是否有自定义API配置

    model_config = ConfigDict(from_attributes=True)


class KeyCreate(BaseModel):
    key_name: str = "默认密钥"


class KeyOut(BaseModel):
    id: str
    key_name: str
    api_key: str
    is_active: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ChatMessage(BaseModel):
    role: str
    content: Any


class ChatCompletionRequest(BaseModel):
    model: str
    messages: List[ChatMessage]
    stream: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None

    model_config = ConfigDict(extra="allow")
