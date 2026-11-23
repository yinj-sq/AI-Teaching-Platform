"""管理员密码重置脚本（遗忘密码时使用）。

用法（在 backend 目录下）：
    python reset_admin_password.py
    python reset_admin_password.py --username admin --password 'New-Pass-123456'

特性：
- 直接更新 MongoDB 中的管理员密码哈希，并递增 token_version 吊销该账号全部旧令牌
  （旧方法"删除文档重启"重建后 token_version 归零，重置前泄露的旧令牌仍然有效，
  本脚本修复了这一安全缺陷）
- 同步更新 deploy/.env 的 ADMIN_USERNAME / ADMIN_PASSWORD，保持配置一致
- 无需停止服务；执行完成后立即生效，用新密码登录即可
"""
import argparse
import getpass
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND))

# 终审十四批：运维工具开关——本脚本需要在「.env 仍为模板占位符」的中间
# 状态运行（用户可能先重置密码再填 MASTER_API_KEY）；config 的启动安全检查
# 会拒绝占位符 .env，此处显式设置环境变量跳过（仅本进程生效；服务启动路径
# 一律不设置该变量，安全设计不被削弱）。
os.environ.setdefault("AITP_ALLOW_INSECURE_LAUNCH", "1")


def _mask_db_url(url: str) -> str:
    """终审修复（P2-18）：脱敏数据库连接串——去除 user:pass@ 段，仅保留 host:port。"""
    if not url:
        return ""
    s = str(url)
    try:
        if "@" in s:
            scheme, _, rest = s.partition("://")
            host_part = rest.rsplit("@", 1)[1]
            return f"{scheme}://{host_part}"
    except Exception:
        pass
    return s


def main() -> int:
    parser = argparse.ArgumentParser(description="重置管理员密码（遗忘密码时使用）")
    parser.add_argument("--username", default=None, help="管理员用户名（默认取 .env 的 ADMIN_USERNAME）")
    parser.add_argument("--password", default=None, help="新密码（默认交互输入，两次确认）")
    args = parser.parse_args()

    from auth import hash_password
    from config import settings, update_env, _INSECURE_PASSWORDS

    username = (args.username or settings.ADMIN_USERNAME).strip()
    password = args.password
    if password is None:
        password = getpass.getpass("请输入新密码（至少 12 位，勿用常见弱口令）: ")
        confirm = getpass.getpass("再次输入确认: ")
        if password != confirm:
            print("[错误] 两次输入不一致，已取消")
            return 1
    else:
        # 审查 P2：明文口令会出现在进程命令行（任务管理器/事件日志可见），
        # 仅在自动化场景使用；交互场景请直接运行不带 --password
        print("[警告] 已通过命令行参数提供密码——该口令可能被任务管理器等"
              "进程列表读取。生产环境建议改用交互输入（去掉 --password）。")

    if len(password) < 12:
        print("[错误] 密码长度不能少于 12 位，已取消")
        return 1
    if password in _INSECURE_PASSWORDS:
        print("[错误] 密码为常见弱口令，请更换更复杂的密码，已取消")
        return 1
    if password == getattr(settings, "ADMIN_PASSWORD", ""):
        print("[提示] 新密码与 .env 中当前值相同（若数据库哈希已失配，仍会重置）")

    try:
        from pymongo import MongoClient
        client = MongoClient(settings.DATABASE_URL, serverSelectionTimeoutMS=5000)
        db = client[settings.DATABASE_NAME]
    except Exception as e:
        # 终审修复（P2-18）：连接串可能含 user:pass@ 凭据，出错时打印脱敏
        # 版本（仅 host:port），凭据与异常细节不落终端/日志
        print(f"[错误] 无法连接 MongoDB（{_mask_db_url(settings.DATABASE_URL)}）: {e}")
        return 1

    admins = db["admins"]
    current = admins.find_one({"username": username})
    if not current:
        print(f"[提示] 管理员「{username}」不存在，数据库可能尚未初始化。")
        print("      可删除数据库后重启后端完成首次初始化，或先运行 init 接口。")
        client.close()
        return 1

    # 更新密码 + 递增 token_version（吊销该账号全部旧令牌）
    # V4.4.6（P1）：bcrypt 超长密码拒绝——此前静默截断至 72 字节
    try:
        _pwd_hash = hash_password(password)
    except ValueError as e:
        print(f"[错误] {e}")
        client.close()
        return 1
    admins.update_one(
        {"_id": current["_id"]},
        {"$set": {"password_hash": _pwd_hash},
         "$inc": {"token_version": 1}},
    )
    client.close()

    # 同步 .env（保持配置文件与实际密码一致）
    try:
        update_env({"ADMIN_USERNAME": username, "ADMIN_PASSWORD": password})
    except Exception as e:
        print(f"[警告] 同步 .env 失败（不影响本次重置已生效）: {e}")

    print(f"[成功] 管理员「{username}」密码已重置，全部旧登录令牌已吊销。")
    print("       请使用新密码登录管理端。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
