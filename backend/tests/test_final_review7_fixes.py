"""终审七批（最后一次全面审查）修复项回归测试。

覆盖：
  P0   docker-compose：MongoDB root 密码环境变量名（MONGO_INITDB_ROOT_PASSWORD）
       ——写错变量名会使 mongo 官方 entrypoint 拒绝创建 root 用户，整个 Docker
       部署链路不可用（backend 因 depends_on: service_healthy 永不启动）。
  P1-1 worker 数判定统一到 utils.deployment_worker_count（环境变量优先、
       deploy/.env 兜底），四处调用点（gunicorn_conf / main / cache /
       proxy_common）口径一致。
  P1-2 gunicorn timeout 可从 deploy/.env 读到 UPSTREAM_TIMEOUT（原只读
       os.environ，setup.sh 场景下调大的超时读不到，长 AI 请求被 330s 掐断）。
  P3-1 四个反向代理配置的安全响应头一致（全部带 always，pptist location
       不缺 Referrer-Policy / Permissions-Policy / X-XSS-Protection）。
"""
import importlib
import os
import re
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("ENV", "development")


# ── P0：docker-compose MongoDB root 凭据变量名 ──────────────────────────

def test_compose_mongo_root_password_env_name():
    """P0：mongo 服务必须注入 MONGO_INITDB_ROOT_PASSWORD（官方镜像唯一识别的
    密码变量名）。此前误写为宿主侧的 MONGO_ROOT_PASSWORD——entrypoint 只看到
    USERNAME 而无 PASSWORD 时直接 exit 1（"both must be specified"），root
    用户永不创建，backend 带认证的 DATABASE_URL 必然认证失败。"""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # 定位 mongodb 服务的 environment 段（到下一个顶层服务前）
    mongo_block = compose.split("  mongodb:", 1)[1].split("\n  backend:", 1)[0]
    assert "MONGO_INITDB_ROOT_USERNAME=" in mongo_block
    assert "MONGO_INITDB_ROOT_PASSWORD=" in mongo_block, \
        "mongo 容器缺少 MONGO_INITDB_ROOT_PASSWORD：root 用户不会被创建"
    # 密码取值仍来自宿主 deploy/.env 的 MONGO_ROOT_PASSWORD，且保留 :? 强校验
    assert re.search(r"MONGO_INITDB_ROOT_PASSWORD=\$\{MONGO_ROOT_PASSWORD:\?", mongo_block), \
        "MONGO_INITDB_ROOT_PASSWORD 应取 ${MONGO_ROOT_PASSWORD:?...}（保留未设置即拒绝启动）"
    # 容器内不应再出现裸 MONGO_ROOT_PASSWORD=（mongo 镜像不识别该名）
    assert not re.search(r"^\s+- MONGO_ROOT_PASSWORD=", mongo_block, re.M), \
        "mongo 容器仍注入 mongo 镜像不识别的 MONGO_ROOT_PASSWORD"
    # backend 的连接串与之同源
    backend_block = compose.split("\n  backend:", 1)[1]
    assert "${MONGO_ROOT_PASSWORD}@mongodb:27017" in backend_block


# ── P1-1：worker 数判定统一 ────────────────────────────────────────────

def _fresh_utils(monkeypatch, env_text: str, tmp_path):
    """构造一个只有 deploy/.env（无相关环境变量）的判定环境。"""
    import utils
    envf = tmp_path / ".env"
    envf.write_text(env_text, encoding="utf-8")
    monkeypatch.setattr(utils, "_ENV_FILE_PATH", envf, raising=True)
    for k in ("COLLAB_MODE", "WEB_CONCURRENCY", "WORKERS"):
        monkeypatch.delenv(k, raising=False)
    utils.reset_deployment_cache()
    return utils


def test_worker_count_reads_dotenv_when_env_absent(monkeypatch, tmp_path):
    """P1-1：环境变量缺失时从 deploy/.env 读取——setup.sh 直接 exec gunicorn
    时 .env 不进环境变量，原实现只读 os.environ 会把 multi 当 single（恒 1
    worker），限流额度也按错误的 worker 数均摊。行内注释按 dotenv 口径剥离。"""
    utils = _fresh_utils(monkeypatch,
                         "COLLAB_MODE=multi   # 多 worker\nWEB_CONCURRENCY=6  # worker 数\n",
                         tmp_path)
    assert utils.deployment_worker_count() == 6


def test_worker_count_single_and_empty_fall_back_to_one(monkeypatch, tmp_path):
    """P1-1：single 与空值/缺失均回落 1（协作内存态不被多进程打散）。"""
    utils = _fresh_utils(monkeypatch, "COLLAB_MODE=single\nWEB_CONCURRENCY=8\n", tmp_path)
    assert utils.deployment_worker_count() == 1, "single 下 WEB_CONCURRENCY 不得覆盖为多 worker"
    utils = _fresh_utils(monkeypatch, "COLLAB_MODE=\n", tmp_path)
    assert utils.deployment_worker_count() == 1
    utils = _fresh_utils(monkeypatch, "MASTER_API_KEY=x\n", tmp_path)
    assert utils.deployment_worker_count() == 1


def test_worker_count_env_wins_and_bounds(monkeypatch, tmp_path):
    """P1-1：环境变量优先于 .env；非法值回退 4；上限截断 16。"""
    import utils
    utils_mod = _fresh_utils(monkeypatch, "COLLAB_MODE=multi\nWEB_CONCURRENCY=6\n", tmp_path)
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    utils_mod.reset_deployment_cache()
    assert utils_mod.deployment_worker_count() == 2, "环境变量应优先于 .env"
    monkeypatch.setenv("WEB_CONCURRENCY", "abc")
    utils_mod.reset_deployment_cache()
    assert utils_mod.deployment_worker_count() == 4, "非法值应回退 4"
    monkeypatch.setenv("WEB_CONCURRENCY", "99")
    utils_mod.reset_deployment_cache()
    assert utils_mod.deployment_worker_count() == 16, "应截断到上限 16"
    utils.reset_deployment_cache()


def test_worker_count_call_sites_share_one_judgment(monkeypatch, tmp_path):
    """P1-1：cache 与 proxy_common 的判定必须与统一函数同源——原各写一份，
    NSSM 场景（--workers 6 但未设 WEB_CONCURRENCY）下 proxy_common 按缺省 4
    均摊全局并发/QPS/TPM，实际 6 worker → 上游配额超发 50%。"""
    import utils
    from cache import _multi_worker_deployed
    from routers.proxy_common import _worker_count

    _fresh_utils(monkeypatch, "COLLAB_MODE=multi\nWEB_CONCURRENCY=6\n", tmp_path)
    assert _worker_count() == 6
    assert _multi_worker_deployed() is True

    _fresh_utils(monkeypatch, "COLLAB_MODE=single\n", tmp_path)
    assert _worker_count() == 1
    assert _multi_worker_deployed() is False
    utils.reset_deployment_cache()


# ── P1-2：gunicorn timeout 读取 deploy/.env ─────────────────────────────

def test_gunicorn_timeout_reads_dotenv_upstream_timeout(monkeypatch, tmp_path):
    """P1-2：UPSTREAM_TIMEOUT 从 deploy/.env 读取——原 _env_int 只读 os.environ，
    setup.sh/systemd 未显式声明 Environment 时，管理员在 .env 调大的上游超时
    读不到，gunicorn 仍按 330s 杀 worker，长 AI 请求被掐断（与本文件
    "gunicorn 超时恒大于上游超时"的设计声明相悖）。"""
    import utils
    envf = tmp_path / ".env"
    envf.write_text("COLLAB_MODE=single\nUPSTREAM_TIMEOUT=900\n", encoding="utf-8")
    monkeypatch.setattr(utils, "_ENV_FILE_PATH", envf, raising=True)
    for k in ("COLLAB_MODE", "WEB_CONCURRENCY", "WORKERS", "UPSTREAM_TIMEOUT"):
        monkeypatch.delenv(k, raising=False)
    utils.reset_deployment_cache()

    import gunicorn_conf
    importlib.reload(gunicorn_conf)
    # 900 + 30 余量，封顶 900 → 恒 ≥ 上游超时
    assert gunicorn_conf.timeout == 900  # 封顶 900：保持 nginx(930) > gunicorn
    assert gunicorn_conf.workers == 1
    utils.reset_deployment_cache()


# ── P3-1：四个反向代理配置的安全响应头一致 ──────────────────────────────

CONF_FILES = [
    "nginx.conf",
    "nginx.https.conf",
    "docs/AI-Teaching-Platform-nossl.conf",
    "docs/AI-Teaching-Platform-ssl.conf",
]
SECURITY_HEADERS = [
    "X-Content-Type-Options",
    "X-Frame-Options",
    "X-XSS-Protection",
    "Referrer-Policy",
    "Permissions-Policy",
    "Content-Security-Policy",
]


@pytest.mark.parametrize("conf", CONF_FILES)
def test_nginx_security_headers_always(conf):
    """P3-1：安全头一律带 always——否则 nginx 只在 2xx/3xx 下发，404/50x 响应
    缺头（点击劫持/MIME 嗅探防护在错误页失效）。Cache-Control 不在此列。"""
    text = (ROOT / conf).read_text(encoding="utf-8")
    missing = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("add_header ") or s.startswith("#"):
            continue
        if not any(h in s for h in SECURITY_HEADERS):
            continue  # Cache-Control 等非安全头不要求 always
        if " always;" not in s:
            missing.append(s[:70])
    assert not missing, f"{conf} 存在未带 always 的安全头: {missing}"


@pytest.mark.parametrize("conf", CONF_FILES)
def test_nginx_pptist_location_has_full_header_set(conf):
    """P3-1：声明了 add_header 的 location 会整体覆盖 server 级安全头，故
    /pptist/ 及其 .html 入口必须重列全部 6 个头——裸机模板此前只重列 3 个，
    PPT 编辑器页面缺 Referrer-Policy / Permissions-Policy / X-XSS-Protection。"""
    text = (ROOT / conf).read_text(encoding="utf-8")
    blocks = re.findall(r"location [^\n{]*pptist[^\n{]*\{(.*?)\n    \}", text, re.S)
    assert blocks, f"{conf} 未找到 pptist location"
    for block in blocks:
        for header in SECURITY_HEADERS:
            assert f"add_header {header}" in block, \
                f"{conf} 的 pptist location 缺少 {header}"


# ── P2：Windows 本地沙箱特权前置探测 ────────────────────────────────────

def test_sandbox_privilege_probe_returns_bool():
    """P2：特权探测必须返回 bool 且不抛异常（非 Windows 上走异常兜底返回 True，
    保持原有"尝试后降级"行为）。"""
    from utils_sandbox import _win_can_assign_primary_token
    assert isinstance(_win_can_assign_primary_token(), bool)


def test_sandbox_account_short_circuits_without_privilege(monkeypatch):
    """P2：无 SeAssignPrimaryTokenPrivilege 时直接降级——不读凭据文件、不创建
    账户、不递归改 ACL。原实现要先付出"创建账户 + 六个目录递归 icacls DENY"
    （实测约 27 秒，学生首次点运行代码会等到前端超时）才在 CreateProcessAsUserW
    处拿到 1314 并降级：代价白付，还留下残留账户与永久 DENY ACE。"""
    import utils_sandbox as us

    calls = []
    monkeypatch.setattr(us, "_win_can_assign_primary_token", lambda: False)
    monkeypatch.setattr(us, "_win_account_exists",
                        lambda name: calls.append("account_exists") or True)
    monkeypatch.setattr(us, "_win_ps_run",
                        lambda script, timeout=120: calls.append("ps_run") or (0, ""))
    monkeypatch.setattr(us, "_win_ps_acl",
                        lambda *a, **k: calls.append("acl") or True)
    monkeypatch.setattr(us, "_win_cleanup_orphan_accounts",
                        lambda keep: calls.append("cleanup") or 0)
    monkeypatch.setattr(us, "_win_acct_cache", None, raising=False)

    assert us._win_ensure_sandbox_account() is None, "无特权时必须返回 None（降级）"
    assert calls == [], f"无特权时不应有任何账户/ACL 操作，实际发生: {calls}"
    # 缓存为 False：同一进程内后续执行不再重复探测
    assert us._win_acct_cache is False
    monkeypatch.setattr(us, "_win_acct_cache", None, raising=False)


def test_sandbox_deny_acl_is_idempotent(monkeypatch):
    """P1：DENY ACE 必须幂等——icacls /deny 是**追加**语义（不同于 /grant:r 的
    替换），而 ACL 就绪标记只在进程内缓存，于是服务每重启一次就给六个敏感目录
    各追加一条重复 DENY ACE。本机实测已累积到每目录 26~27 条（同一账户），
    后果：① Windows ACL 64KB 上限，持续累积最终使 ACL 写入失败并引发难定位的
    权限故障；② icacls /T 随 ACE 条数变慢。修复为同一命令内先 /remove:d 再 /deny。"""
    import utils_sandbox as us

    captured = []
    monkeypatch.setattr(us.subprocess, "run",
                        lambda args, **kw: captured.append(list(args)) or
                        type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())

    assert us._win_ps_acl(r"C:\x", "HOST\\acct", "Read", "Deny") is True
    args = captured[-1]
    assert "/deny" in args, "DENY 分支应写入 deny ACE"
    assert "/remove:d" in args, "DENY 前必须先 /remove:d，否则 ACE 无限累积"
    assert args.index("/remove:d") < args.index("/deny"), "/remove:d 必须在 /deny 之前"

    # Allow 分支用 /grant:r（自带替换语义），不应额外 remove
    captured.clear()
    assert us._win_ps_acl(r"C:\y", "HOST\\acct", "ReadAndExecute", "Allow") is True
    args = captured[-1]
    assert "/grant:r" in args and "/remove:d" not in args


def test_sandbox_orphan_cleanup_purges_aces_before_delete(monkeypatch):
    """P1：删账户前必须先清其 ACE——Remove-LocalUser 不会清理目录 ACL 上的条目，
    账户消失后它们退化为孤儿 SID 永久残留（继续占用 64KB ACL 预算）。
    且清理只针对 AITP-Sandbox-* 前缀，绝不误删其他账户。"""
    import utils_sandbox as us

    order = []

    def _fake_run(args, **kw):
        if args and args[0] == "powershell":
            order.append("enumerate")
            return type("R", (), {"returncode": 0, "stdout": "AITP-Sandbox-aaa111\nEvilAdmin\n",
                                  "stderr": ""})()
        order.append(f"icacls:{args[3] if len(args) > 3 else '?'}")
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(us.subprocess, "run", _fake_run)
    monkeypatch.setattr(us, "_win_ps_run",
                        lambda script, timeout=120: order.append(f"remove_user:{script}") or (0, ""))

    removed = us._win_cleanup_orphan_accounts({"AITP-Sandbox-keepme"})
    assert removed == 1, "只应删除 1 个（非本平台前缀的 EvilAdmin 必须跳过）"
    joined = " | ".join(order)
    assert "EvilAdmin" not in joined, "绝不能触碰非 AITP-Sandbox-* 前缀的账户"
    purge_at = next(i for i, s in enumerate(order) if s.startswith("icacls:"))
    delete_at = next(i for i, s in enumerate(order) if s.startswith("remove_user:"))
    assert purge_at < delete_at, "必须先清 ACE 再删账户（否则残留孤儿 SID）"