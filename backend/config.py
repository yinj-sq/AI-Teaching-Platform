"""配置管理：从 .env 读取环境变量。

HIGH-1 修复：拒绝使用默认弱口令与默认 SECRET_KEY 启动。
"""
import logging
import os
import re
import stat
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


ENV_FILE = Path(__file__).resolve().parent.parent / "deploy" / ".env"

# 不允许的默认值（启动时校验）
_INSECURE_SECRET_KEYS = {"change-me", "", "secret", "default"}
_INSECURE_PASSWORDS = {"admin123456", "admin", "123456", "password", ""}

# .env.example 模板占位符子串（V4.4.5 修复：占位符长度/黑名单均不命中，
# 照抄模板即可通过校验并以已知固定口令/密钥启动生产——此处一律拒绝）。
_PLACEHOLDER_MARKERS = ("change-this", "change-me", "sk-your")


def _is_template_placeholder(value: str) -> bool:
    """检测值是否为 .env.example 中的模板占位符（忽略大小写）。"""
    low = (value or "").strip().lower()
    return any(m in low for m in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    MASTER_API_KEY: str = ""
    AGGREGATOR_BASE_URL: str = "https://api.oneapi.com"
    CHAT_BASE_URL: str = ""
    CODE_BASE_URL: str = ""
    IMAGE_BASE_URL: str = ""
    VIDEO_BASE_URL: str = ""
    AUDIO_BASE_URL: str = ""
    PUBLIC_BASE_URL: str = ""
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "admin123456"
    DATABASE_URL: str = "mongodb://localhost:27017"
    DATABASE_NAME: str = "ai_classroom"
    SECRET_KEY: str = "change-me"
    MAX_RPM: int = 6                       # 单学生每分钟请求数上限
    MAX_STUDENT_CONCURRENT: int = 3         # 单学生并发请求上限
    MAX_STUDENT_HOURLY: int = 60            # 单学生每小时总请求次数上限（0=不限）
    UPSTREAM_TIMEOUT: int = 300             # 上游请求超时（秒）
    MAX_UPSTREAM_CONCURRENT: int = 20       # 全局并发上限，防止打爆聚合平台
    UPSTREAM_QPS: int = 10                  # 全局每秒请求数上限
    UPSTREAM_RETRY_COUNT: int = 2           # 上游限流时自动重试次数
    UPSTREAM_TLS_VERIFY: int = 1            # 是否校验上游 TLS 证书（1=校验，0=兼容旧服务但不安全）
    MAX_UPSTREAM_TPM: int = 0               # 全局每分钟 token 上限（0=不限，建议设为账号上限的90%）
    MAX_UPSTREAM_TPD: int = 0               # 全局每日 token 上限（0=不限）
    LLM_CACHE_ENABLED: int = 0              # LLM 响应缓存开关（0=关闭，1=开启）
    # ── Redis 缓存 ──
    REDIS_ENABLED: int = 0                 # Redis 缓存开关（0=本地内存缓存，1=Redis）
    REDIS_HOST: str = "127.0.0.1"          # Redis 服务器地址
    REDIS_PORT: int = 6379                 # Redis 端口
    REDIS_PASSWORD: str = ""               # Redis 密码（留空则无密码）
    REDIS_DB: int = 0                      # Redis 数据库编号
    # ── 服务监听 ──
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    KKFILEVIEW_BASE_URL: str = ""  # 已弃用，保留字段兼容旧 .env
    AI_GRADE_MODEL: str = "gpt-5"
    CODE_RUN_TIMEOUT: int = 10
    ENV: str = "development"  # development / production
    ALLOWED_ORIGINS: str = ""  # CORS 允许的域名（逗号分隔），留空=仅同源访问
    TRUSTED_PROXY_IPS: str = "127.0.0.1,::1"  # 可信反向代理来源 IP（逗号分隔），
    # 仅来自这些地址的请求采信 X-Real-IP/X-Forwarded-For（防伪造 IP 头绕过限流/
    # 审计）。支持单个 IP 或 CIDR 网段（V4.4.5 起，如 192.168.1.10 或 172.28.0.0/16）。
    # nginx 与后端同机时保持默认；nginx 在另一台机器时填其内网 IP；
    # Docker Compose 部署默认已由 compose 自动注入 nginx 容器 IP（172.28.0.10）。
    METRICS_ALLOWED_IPS: str = ""  # /api/metrics 访问白名单（逗号分隔，IP 或 CIDR）。
    # 留空则回退到 TRUSTED_PROXY_IPS（默认仅本机）。Prometheus 抓取请填写其
    # 来源 IP（经 nginx 反代时填真实客户端 IP 并保证 TRUSTED_PROXY_IPS 含 nginx 地址，
    # 或填 nginx 内网 IP）。管理员 Bearer token 始终可访问（浏览器调试用）。
    WEB_CONCURRENCY: str = ""  # 多 worker 模式下的 worker 数（覆盖 COLLAB_MODE）
    COLLAB_MODE: str = "single"  # 协作模式：single（单 worker）或 multi（多 worker）
    # ── 沙箱隔离（V4.4.6）──
    SANDBOX_URL: str = ""  # 容器沙箱服务地址（如 http://sandbox:8081）。非空时学生代码
    # 改由独立沙箱容器执行（OS 级隔离：无密钥卷、read-only、无网络外联）；
    # 留空=本地子进程沙箱（进程内补丁 + 资源限制，Windows 裸机默认）。
    SANDBOX_AUTH: str = ""  # 沙箱服务共享密钥（后端调用时携带 X-Sandbox-Auth 头）。
    # 配置 SANDBOX_URL 时两端必须设置同一随机串；sandbox_worker 缺少该值拒绝启动。
    # ── V5.1：第三方中转站兼容 ──
    UPSTREAM_CLIENT_PROFILE: str = ""  # 全局默认客户端标识：""/browser/claude_code/codex
    # （模型级 client_profile 优先）。中转站仅放行 Claude Code/Codex 渠道时设置。
    # ── V5.1：学生登录会话与考勤 ──
    SINGLE_DEVICE_LOGIN: int = 1       # 1=同一学生账号禁止在另一台机器同时登录
    SESSION_IDLE_MINUTES: int = 10     # 会话心跳超时（分钟）：超时视为已离线，可换机登录
    LOGIN_HOSTNAME_LOOKUP: int = 1     # 1=登录时反向解析客户端机器名（局域网 DNS/NetBIOS）
    # ── V5.2：考勤轮次 ──
    ONE_STUDENT_PER_DEVICE: int = 1    # 1=同一台机器同时只允许登录一个学生账号（防代签到）
    # 判据是浏览器设备标识（localStorage），不是 IP——教室 WiFi 下整班共用出口 IP，
    # 按 IP 判断会全班误伤。属合规威慑：清除浏览器数据或换浏览器可绕过。

    model_config = SettingsConfigDict(env_file=str(ENV_FILE), env_file_encoding="utf-8", extra="ignore")


def _enforce_security(settings: "Settings") -> None:
    """身份凭据仍拒绝弱值；上游服务密钥允许稍后在后台配置。

    不放宽管理员密码、JWT签名密钥或已启用的MongoDB root密码要求。
    """
    problems = []
    if settings.SECRET_KEY in _INSECURE_SECRET_KEYS:
        problems.append("SECRET_KEY 仍为默认值/不安全值")
    elif _is_template_placeholder(settings.SECRET_KEY):
        problems.append("SECRET_KEY 仍为 .env.example 模板占位符（CHANGE-ME-*），请生成随机密钥")
    if len(settings.SECRET_KEY) < 32:
        problems.append("SECRET_KEY 长度必须 >= 32 字符")
    if settings.ADMIN_PASSWORD in _INSECURE_PASSWORDS:
        problems.append("ADMIN_PASSWORD 仍为默认值/弱口令")
    elif _is_template_placeholder(settings.ADMIN_PASSWORD):
        problems.append("ADMIN_PASSWORD 仍为 .env.example 模板占位符（change-this-*），请设置强密码")
    if len(settings.ADMIN_PASSWORD) < 12:
        problems.append("ADMIN_PASSWORD 长度必须 >= 12 字符")
    # 终审修复（P3）：bcrypt 上限 72 字节——超长密码（如 25 个以上中文）能通过
    # 长度检查，但 init_db 的 hash_password 抛 ValueError 导致服务启动崩溃
    if len(settings.ADMIN_PASSWORD.encode("utf-8")) > 72:
        problems.append("ADMIN_PASSWORD 超过 72 字节（bcrypt 输入上限），请缩短")
    if not settings.MASTER_API_KEY or _is_template_placeholder(settings.MASTER_API_KEY):
        logger.warning("上游 API Key 尚未配置：管理后台可正常使用，AI 调用须配置后启用。")
    # V5.3 审查修复（P2）：模板示例域名 api.example.local 不可解析——用户只填
    # Key 忘改地址时请求会以网络错误失败，不易定位；启动时明确告警
    if "example.local" in (settings.AGGREGATOR_BASE_URL or ""):
        logger.warning("AGGREGATOR_BASE_URL 仍为模板示例地址（不可解析），请改为真实上游地址。")
    # 终审四批（P1）：MongoDB root 密码防模板占位符——docker-compose 的
    # ${MONGO_ROOT_PASSWORD:?} 只校验"已设置"，照抄 .env.example 的
    # change-this-mongo-root-password 即可通过校验以公开已知口令启动；27017 虽未
    # 发布端口，容器逃逸/同网段直连 Docker 网络即可登录。未设置该变量
    # （Windows 裸机本地 MongoDB 无 root 密码场景）不强制。
    _mongo_root = (os.environ.get("MONGO_ROOT_PASSWORD", "") or "").strip()
    if _mongo_root:
        if _is_template_placeholder(_mongo_root):
            problems.append("MONGO_ROOT_PASSWORD 仍为 .env.example 模板占位符（change-this-*），请生成随机强密码")
        elif len(_mongo_root) < 12:
            problems.append("MONGO_ROOT_PASSWORD 长度必须 >= 12 字符")
    if problems:
        raise RuntimeError(
            "[安全检查失败] 存在以下配置问题，请修复后重启：\n  - " + "\n  - ".join(problems)
            + "\n\n安装/升级场景提示：可运行 backend\\ensure_env_secrets.py 自动生成"
              "可自动化的密钥（SECRET_KEY / ADMIN_PASSWORD 等）。"
              "MASTER_API_KEY 可在服务启动后登录管理后台的系统配置中填写。"
        )


settings = Settings()
# 终审十四批：运维工具开关——AITP_ALLOW_INSECURE_LAUNCH=1 时跳过启动安全
# 检查，供 reset_admin_password.py / ensure_env_secrets.py 等工具在
# 「.env 仍为模板占位符」的中间状态下也能运行（它们需要读 config 获取
# DATABASE_URL 等）。⚠ 服务启动路径（gunicorn / uvicorn / start.bat /
# install-service.bat / Docker）一律不设置此变量——管理员/JWT等身份密钥
# 的弱值或占位符仍须被拒绝；上游API Key按功能单独判断。
if os.environ.get("AITP_ALLOW_INSECURE_LAUNCH", "") == "1":
    logger.warning(
        "AITP_ALLOW_INSECURE_LAUNCH=1：已跳过启动安全检查（仅限运维工具场景，"
        "禁止用于服务启动——服务必须以真实密钥配置启动）")
else:
    _enforce_security(settings)


def upstream_api_key(model_config: dict | None = None) -> str:
    """有效上游密钥：模型独立密钥优先，空值/模板仅影响AI功能，不阻止管理后台启动。"""
    value = ((model_config or {}).get("api_key") or settings.MASTER_API_KEY or "").strip()
    return "" if not value or _is_template_placeholder(value) else value


def update_env(updates: dict) -> None:
    """将 key=value 写回 .env 文件（保留其余字段、注释与空行）。

    MED-3 修复：写入后立即收紧文件权限到 0o600（POSIX）/ 仅当前用户（Windows）。
    """
    normalized_updates: dict[str, str] = {}
    for raw_key, raw_value in updates.items():
        key = str(raw_key)
        value = str(raw_value)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError(f"非法环境变量名: {key}")
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"环境变量 {key} 包含非法换行或空字节")
        normalized_updates[key] = value
    updates = normalized_updates

    out_lines: list[str] = []
    updated_keys: set[str] = set()
    if ENV_FILE.exists():
        for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
            stripped = raw.lstrip()
            # 保留注释行和空行原样输出
            if not stripped or stripped.startswith("#"):
                out_lines.append(raw)
                continue
            if "=" in raw:
                k, v = raw.split("=", 1)
                key = k.strip()
                if key in updates:
                    out_lines.append(f"{key}={updates[key]}")
                    updated_keys.add(key)
                else:
                    out_lines.append(raw)
            else:
                out_lines.append(raw)
    # 追加 .env 中尚不存在的全新 key
    for k, v in updates.items():
        if k not in updated_keys:
            out_lines.append(f"{k}={v}")
    tmp = ENV_FILE.with_suffix(".env.tmp")
    tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    try:
        os.replace(str(tmp), str(ENV_FILE))
    except OSError:
        # 终审十七批（P1）：Docker Compose 将宿主 ./deploy/.env 以「单文件 bind
        # mount」挂入容器（docker-compose.yml volumes）——对挂载点做
        # os.replace/rename 内核返回 EBUSY（与 /etc/hosts 无法 rename 同理），
        # 管理端保存系统配置 / 管理员改密回滚 / 协作 Redis 配置持久化在容器
        # 部署下全部失败。降级为对挂载点就地截断重写（bind mount 文件本身
        # 可写），并清理临时文件；裸机路径不受影响，仍走上面的原子替换。
        with open(ENV_FILE, "w", encoding="utf-8") as _f:
            _f.write("\n".join(out_lines) + "\n")
        try:
            tmp.unlink()
        except OSError:
            pass

    # MED-3 修复：收紧 .env 文件权限
    # 终审九批（P2-1）加固：与 pack/install.bat 的创建期收紧策略对齐，并修复
    # 旧实现（仅授权 USERNAME）的两处缺陷：
    # ① 缺 SYSTEM：NSSM 服务默认 LocalSystem 运行（install-service.bat 未设
    #    ObjectName），首次经后台保存配置收紧后 .env 失去 SYSTEM 读权限 →
    #    服务下次重启读不到 .env；
    # ② 名称授权在服务上下文静默失效：LocalSystem 进程的 USERNAME 为机器名
    #    （或为空），icacls 名称解析失败会中止整条命令（rc!=0 但不抛异常），
    #    收紧形同未执行。
    # 改为 SID 授权（任何上下文均可解析，不受进程账户影响）：
    #   *S-1-5-18=NT AUTHORITY\SYSTEM，*S-1-5-32-544=BUILTIN\Administrators
    # （覆盖交互管理员与自定义服务账户）；USERNAME 名称授权作为兜底单独执行、
    # 失败容忍（解析失败不影响核心 SID 授权）。掩码保持 (R,W)——实测管理员与
    # LocalSystem 上下文下 update_env 自身的 os.replace 均可成功覆盖目标。
    try:
        if os.name == "nt":
            # Windows: 取消继承 + SYSTEM/Administrators/当前用户
            import subprocess as _sp
            _sp.run(
                ["icacls", str(ENV_FILE), "/inheritance:r", "/grant:r",
                 "*S-1-5-18:(R,W)", "*S-1-5-32-544:(R,W)"],
                capture_output=True, timeout=10,
            )
            _user = os.environ.get("USERNAME", "")
            if _user:
                _sp.run(
                    ["icacls", str(ENV_FILE), "/grant:r", f"{_user}:(R,W)"],
                    capture_output=True, timeout=10,
                )
        else:
            os.chmod(ENV_FILE, stat.S_IRUSR | stat.S_IWUSR)  # 0o600
    except Exception as e:
        logger.warning("无法收紧 .env 文件权限（不影响功能，但建议手动加固）: %s", e)

    for k, v in updates.items():
        os.environ[k] = str(v)
        if hasattr(settings, k):
            # V5.3 迭代：类级 model_fields 访问（实例级访问在 Pydantic V3 将移除）
            field_type = Settings.model_fields.get(k)
            if field_type and field_type.annotation is int:
                try:
                    setattr(settings, k, int(v))
                except (TypeError, ValueError):
                    # 修复（P2）：int(v) 转换失败（如手工改 .env 写入非法整数，
                    # 或外部脚本误传）此前直接抛 ValueError → 接口 500。
                    # 保留字符串原值（调用方按字符串处理，运行期校验拦截），
                    # 记 warning 便于排查
                    logger.warning("环境变量 %s 的值 %r 不是合法整数，保留字符串值", k, v)
                    setattr(settings, k, str(v))
            elif field_type and field_type.annotation is float:
                try:
                    setattr(settings, k, float(v))
                except (TypeError, ValueError):
                    logger.warning("环境变量 %s 的值 %r 不是合法浮点数，保留字符串值", k, v)
                    setattr(settings, k, str(v))
            else:
                setattr(settings, k, v)
