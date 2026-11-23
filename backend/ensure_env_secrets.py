"""安装引导：自动为 deploy/.env 填充可自动生成的密钥（幂等）。

背景（终审十四批修复）：install.bat / setup.nsi 此前把 backend/.env.example
原样复制为 deploy/.env（模板占位符），而 V4.4.8 起 config.py 的启动安全检查
（_enforce_security）会拒绝任何模板占位符启动（防"零配置以公开已知口令启动
生产"）——安装后直接启动服务必然报「安全检查失败」。本脚本在安装时幂等补填：

  可自动生成（无人工成本、无泄漏风险）：
    SECRET_KEY             secrets.token_urlsafe(48)   （≥32 ✓）
    SANDBOX_AUTH           secrets.token_hex(32)       （64 字符）
    MONGO_ROOT_PASSWORD    24 位 [A-Za-z0-9]（≥12 ✓，字符集合规，不破坏 URL）
    ADMIN_PASSWORD         16 位 [A-Za-z0-9]（≥12 ✓）—— 打印给用户登录用
  需人工填写（脚本不编造、不传播密钥）：
    MASTER_API_KEY         上游真实密钥；检测到模板占位符时醒目提示

幂等：已填写的键一律不覆盖（用户配置过的值不会被改动）；重复运行安全。
返回码：0 = 全部安全键就绪（可启动）；1 = MASTER_API_KEY 仍为模板占位符
（调用方据此提示用户先填密钥再启动服务）。

用法：
    python backend/ensure_env_secrets.py [--env 路径] [--show]
  --env    覆盖 .env 路径（默认 项目根/deploy/.env；测试用）
  --show   明文显示生成值（默认 ADMIN_PASSWORD 始终显示，其余仅打码显示）

管理员凭据落盘：自动生成的 ADMIN_PASSWORD 会写入 deploy/admin_credentials.txt
（权限收紧为 SYSTEM + 当前用户），并在 install.bat 中提示用户查看——交互窗口
可能被关闭/滚动丢失，仅靠窗口打印用户会找不到密码。密码已存在但凭据文件缺失
时（升级/重装场景）补写当前值；密码未改动且文件已存在时不覆盖。

注：本脚本只依赖标准库（secrets/pathlib/re），不 import config（config 导入
会在占位符 .env 上抛安全检查异常）。
"""
import argparse
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

# V5.1 审查修复（P1，纵深防御）：本脚本是安装链路的关键环节——它的退出码被
# install.bat / install-service.bat / start.bat / setup.nsi 用来判定
# "MASTER_API_KEY 是否仍为占位符"，任何 print 崩溃都会被误判为 rc=1 并中止
# 服务注册（V5.0.2 的 "✓"、V5.1 的 "⚠" 两次同型事故）。Windows 中文控制台
# 默认 GBK(936)，无法编码的字符降级为替代符而非抛 UnicodeEncodeError。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass  # 非 TextIO（重定向到管道对象等）时跳过，不影响功能

# 与 config.py 的 _PLACEHOLDER_MARKERS 保持一致（勿分叉）
_PLACEHOLDER_MARKERS = ("change-this", "change-me", "sk-your")

# 可自动生成的键及其生成器
_SAFE_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"


def _is_placeholder(value: str) -> bool:
    low = (value or "").strip().lower()
    return any(m in low for m in _PLACEHOLDER_MARKERS)


def _gen_password(n: int) -> str:
    return "".join(secrets.choice(_SAFE_CHARS) for _ in range(n))


_GENERATORS = {
    # 键名 -> (生成器, 说明)
    "SECRET_KEY": (lambda: secrets.token_urlsafe(48), "JWT 签名密钥"),
    "SANDBOX_AUTH": (lambda: secrets.token_hex(32), "沙箱共享密钥（Docker 部署用）"),
    "MONGO_ROOT_PASSWORD": (lambda: _gen_password(24), "MongoDB root 密码（Docker 部署用）"),
    "ADMIN_PASSWORD": (lambda: _gen_password(16), "管理员密码（登录后台用，可登录后修改）"),
}
_NEEDS_HUMAN = "MASTER_API_KEY"  # 上游真实密钥，无法自动生成


def _get_env_val(lines: list[str], key: str) -> str:
    for raw in lines:
        if raw.lstrip().startswith(f"{key}="):
            return raw.split("=", 1)[1].strip()
    return ""


def _sync_admin_password(env_path: Path) -> None:
    """把 DB 中 admin 密码哈希同步为 .env 的 ADMIN_PASSWORD（幂等）。

    场景：安装实例的数据库可能已由旧版本初始化过（V4.4.8 之前无启动安全
    检查，占位符 .env 也能跑起来并创建 admin），此时 .env 自动生成了新
    密码但 DB 哈希仍是旧密码——服务能启动但管理员用新密码登录失败。
    本步骤：DB 可连且存在 admin 时校验哈希，不匹配则重置为 .env 当前密码
    （递增 token_version 吊销旧令牌，与 reset_admin_password.py 同口径）；
    DB 不可连或无 admin（首次安装，init_db 会用 .env 创建）时静默跳过。
    """
    try:
        import re as _re
        env_text = env_path.read_text(encoding="utf-8")
        def _val(k):
            m = _re.search(rf"^{k}=([^#\r\n]*)", env_text, re.M)
            return (m.group(1).strip() if m else "")
        url, dbname, username, password = (
            _val("DATABASE_URL"), _val("DATABASE_NAME") or "ai_classroom",
            _val("ADMIN_USERNAME") or "admin", _val("ADMIN_PASSWORD"))
        if not url or not password:
            return
        from passlib.context import CryptContext
        _ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
        from pymongo import MongoClient
        client = MongoClient(url, serverSelectionTimeoutMS=4000)
        try:
            client.admin.command("ping")
            admins = client[dbname]["admins"]
            current = admins.find_one({"username": username})
            if not current:
                print("  [sync-admin] 管理员「%s」不存在（首次安装由 init_db 创建），跳过"
                      % username)
                return
            if _ctx.verify(password, current.get("password_hash", "")):
                print("  [sync-admin] 管理员密码哈希与 .env 一致 [OK]")
                return
            admins.update_one(
                {"_id": current["_id"]},
                {"$set": {"password_hash": _ctx.hash(password)},
                 "$inc": {"token_version": 1}},
            )
            print("  [sync-admin] 管理员「%s」密码已同步为 .env 当前值，旧登录令牌已吊销"
                  % username)
        finally:
            client.close()
    except Exception as e:
        print(f"  [sync-admin] 跳过（{type(e).__name__}: {str(e)[:90]}）"
              f"——安装实例会在首次启动时用 .env 创建管理员")


def _restrict_env_permissions(env_path: Path) -> None:
    """V5.3 审查修复（P2）：收紧 .env 权限（POSIX 600 / Windows SYSTEM+Admins+当前用户）。

    Docker 快速开始只做 copy + 本脚本，不经过 install.bat/setup.sh 的 chmod——
    SECRET_KEY 与 Mongo root 密码可能被本机其他用户读取。失败不阻断初始化。
    """
    try:
        if os.name != "nt":
            os.chmod(env_path, 0o600)
            return
        _user = os.environ.get("USERNAME", "")
        args = ["icacls", str(env_path), "/inheritance:r", "/grant:r",
                "*S-1-5-18:(R,W)", "*S-1-5-32-544:(R,W)"]
        if _user:
            args.append(f"{_user}:(R,W)")
        args += ["/remove", "Everyone", "/remove", "Users"]
        subprocess.run(args, capture_output=True, timeout=10)
    except Exception:
        pass


def _write_admin_credentials(env_path: Path, admin_password: str) -> Path:
    """把管理员凭据写入 deploy/admin_credentials.txt 并收紧权限。

    密码是自动生成的随机串，仅靠 install.bat 窗口打印用户可能找不到
    （窗口关闭/滚动丢失）——落盘供用户查看，并在文件头提示登录后修改。
    """
    env_lines = env_path.read_text(encoding="utf-8").splitlines()
    username = _get_env_val(env_lines, "ADMIN_USERNAME") or "admin"
    cred_file = env_path.parent / "admin_credentials.txt"
    content = (
        "AI Teaching Platform - 初始管理员凭据（安装时自动生成）\n"
        "========================================================\n"
        f"  用户名：{username}\n"
        f"  密码：  {admin_password}\n"
        "========================================================\n"
        "⚠ 请立即抄录并妥善保管；登录后台后请在「系统配置 → 账号设置」中\n"
        "  修改为便于记忆的强密码（修改后本文件信息即失效）。\n"
        "注：本文件仅限当前用户与 SYSTEM 可读；随 deploy 目录一并由卸载程序删除。\n"
    )
    if os.name != "nt":
        fd = os.open(cred_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.chmod(cred_file, 0o600)
    else:
        cred_file.write_text(content, encoding="utf-8")
    if os.name == "nt":
        try:
            subprocess.run(
                ["icacls", str(cred_file), "/inheritance:r", "/grant:r",
                 "*S-1-5-18:(R,W)", "*S-1-5-32-544:(R,W)"],
                capture_output=True, timeout=10)
            _user = os.environ.get("USERNAME", "")
            if _user:
                subprocess.run(
                    ["icacls", str(cred_file), "/grant:r", f"{_user}:(R,W)"],
                    capture_output=True, timeout=10)
        except Exception:
            pass
    return cred_file


def ensure_env_secrets(env_path: Path, show: bool = False, allow_unconfigured_upstream: bool = False) -> int:
    """填充占位符并写回。返回 0=可启动，1=MASTER_API_KEY 待填。"""
    if not env_path.exists():
        print(f"[ERROR] 未找到 {env_path}——请先复制 backend/.env.example 到该路径"
              f"（install.bat 会自动完成），再运行本脚本。")
        return 2

    lines = env_path.read_text(encoding="utf-8").splitlines()
    updated: dict[str, tuple[str, str]] = {}   # 键 -> (新值, 说明)
    present: set[str] = set()
    out = []
    for raw in lines:
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in raw:
            out.append(raw)
            continue
        k, v = raw.split("=", 1)
        key = k.strip()
        val = v.strip()
        present.add(key)
        if key in _GENERATORS and (not val or _is_placeholder(val)):
            gen, desc = _GENERATORS[key]
            new_val = gen()
            out.append(f"{key}={new_val}")
            updated[key] = (new_val, desc)
        else:
            out.append(raw)
    for key, (gen, desc) in _GENERATORS.items():
        if key not in present:
            new_val = gen()
            out.append(f"{key}={new_val}")
            updated[key] = (new_val, desc)

    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    _restrict_env_permissions(env_path)

    # 管理员凭据落盘：本次生成了密码，或密码已存在但凭据文件缺失（升级/重装）
    admin_pw = updated.get("ADMIN_PASSWORD", (None,))[0]
    if admin_pw is None:
        admin_pw = _get_env_val(out, "ADMIN_PASSWORD")
    cred_file = None
    if admin_pw:
        _cred = env_path.parent / "admin_credentials.txt"
        if "ADMIN_PASSWORD" in updated or not _cred.exists():
            cred_file = _write_admin_credentials(env_path, admin_pw)

    print("=" * 62)
    print("deploy/.env 密钥初始化完成")
    print("=" * 62)
    for key, (val, desc) in updated.items():
        if key == "ADMIN_PASSWORD" or show:
            print(f"  [生成] {key} = {val}   （{desc}）")
        else:
            print(f"  [生成] {key} = {val[:6]}...（{desc}，已写入 .env）")
    for key in sorted(present):
        if key in _GENERATORS and key not in updated:
            print(f"  [保留] {key}（已配置，未改动）")
    if cred_file is not None:
        print(f"  [凭据] 管理员账号密码已写入 {cred_file}")
        print(f"         （{_get_env_val(out, 'ADMIN_USERNAME') or 'admin'} / {admin_pw}）")
        # V5.1 审查修复（P1）：此处原为 "⚠"（U+26A0）——Windows 中文控制台默认
        # GBK(936) 无法编码，print 抛 UnicodeEncodeError 使本脚本以退出码 1 结束。
        # 而调用方（install.bat / install-service.bat / start.bat / setup.nsi 生成的
        # register-service.bat）一律把 rc=1 解释为"MASTER_API_KEY 仍为模板占位符"
        # → 首次安装（必然生成 ADMIN_PASSWORD 并走到本分支）即便密钥填写正确也会
        # 被判定为未填，服务注册被中止、start.bat 拒绝启动。改为纯 ASCII 标记
        # （与 V5.0.2 把 "✓" 改成 "[OK]" 同口径）。
        print("         [!] 请立即抄录；登录后台后到「系统配置 → 账号设置」修改密码")
    print("─" * 62)
    master = ""
    for raw in out:
        if raw.lstrip().startswith("MASTER_API_KEY="):
            master = raw.split("=", 1)[1].strip()
            break
    if not master or _is_placeholder(master):
        print("  [待填] MASTER_API_KEY 尚未配置，暂不能使用 AI 功能。")
        print("         安装/注册可以继续；启动后登录管理后台，在系统配置中填写")
        print("         真实上游 API Key 与 AGGREGATOR_BASE_URL。")
        print("=" * 62)
        return 0 if allow_unconfigured_upstream else 1
    print("  [OK] MASTER_API_KEY 已配置。")
    print("=" * 62)
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="填充 deploy/.env 可自动生成的密钥")
    ap.add_argument("--env", default=None, help=".env 路径（默认 项目根/deploy/.env）")
    ap.add_argument("--show", action="store_true", help="明文显示全部生成值")
    ap.add_argument("--sync-admin", action="store_true",
                    help="同时把 DB 中 admin 密码哈希同步为 .env 当前值（幂等，"
                         "DB 不可连/无 admin 时跳过）")
    ap.add_argument("--allow-unconfigured-upstream", action="store_true",
                    help="安装/注册允许上游密钥暂空，稍后从管理后台配置；不跳过管理员/JWT密钥初始化")
    args = ap.parse_args(argv)
    env_path = Path(args.env) if args.env else (
        Path(__file__).resolve().parent.parent / "deploy" / ".env")
    rc = ensure_env_secrets(env_path, show=args.show, allow_unconfigured_upstream=args.allow_unconfigured_upstream)
    if args.sync_admin:
        _sync_admin_password(env_path)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))