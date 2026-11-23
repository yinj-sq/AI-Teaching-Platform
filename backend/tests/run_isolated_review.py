"""隔离验收：复制当前源码到临时目录，使用随机测试库、虚拟上游和独立数据目录。

用法：python backend/tests/run_isolated_review.py [--skip-unit] [--skip-ui] [--port 8010]
不读取生产 .env，不安装/卸载服务；只终止本脚本创建的进程。日志和截图保留在临时目录。
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8010)
    ap.add_argument("--skip-unit", action="store_true")
    ap.add_argument("--skip-ui", action="store_true")
    args = ap.parse_args()
    if args.port == 8000:
        raise SystemExit("拒绝使用生产端口 8000")
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", args.port))
        except OSError:
            raise SystemExit(f"端口 {args.port} 已被占用；不会停止已有进程")

    project = Path(__file__).resolve().parents[2]
    root = Path(tempfile.mkdtemp(prefix="aitp-review-"))
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=project
    ).decode("utf-8").split("\0")
    for rel in set(paths):
        if not rel or rel.startswith((".git/", ".claude/", "data/", "logs/")):
            continue
        if rel.startswith("deploy/") and rel != "deploy/backup_mongodb.bat" and rel != "deploy/backup_mongodb.sh":
            continue
        src = project / rel
        if src.is_file():
            dst = root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    dbname = "aitp_test_" + secrets.token_hex(8)
    values = {
        "DATABASE_URL": "mongodb://127.0.0.1:27017", "DATABASE_NAME": dbname,
        "MASTER_API_KEY": "sk-isolated-not-a-real-key", "AGGREGATOR_BASE_URL": "https://upstream.invalid",
        "ADMIN_USERNAME": "review_admin", "ADMIN_PASSWORD": secrets.token_hex(12),
        "SECRET_KEY": secrets.token_hex(32), "ENV": "production", "COLLAB_MODE": "single",
        "WEB_CONCURRENCY": "1", "REDIS_ENABLED": "0", "SANDBOX_URL": "",
        "PUBLIC_BASE_URL": "", "ALLOWED_ORIGINS": "", "LOGIN_HOSTNAME_LOOKUP": "0",
        "LOG_DIR": str(root / "logs"),
    }
    (root / "deploy").mkdir(exist_ok=True)
    (root / "deploy" / ".env").write_text(
        "\n".join(f"{k}={v}" for k, v in values.items()) + "\n", encoding="utf-8")
    env = dict(os.environ, **values, PYTHONIOENCODING="utf-8", E2E_BASE=f"http://127.0.0.1:{args.port}")
    env.pop("AITP_ALLOW_INSECURE_LAUNCH", None)
    env.pop("PYTHONPATH", None)
    env.pop("MONGO_ROOT_PASSWORD", None)
    outcomes = {}
    print(f"隔离目录：{root}\n测试库：{dbname}\n测试端口：{args.port}", flush=True)

    def run(name, command):
        with (root / (name + ".log")).open("w", encoding="utf-8") as log:
            r = subprocess.run([sys.executable, *command], cwd=root / "backend", env=env,
                               stdout=log, stderr=subprocess.STDOUT, timeout=1800)
        outcomes[name] = r.returncode
        print(f"{name}: exit={r.returncode}，日志 {root / (name + '.log')}", flush=True)
        return r.returncode

    proc = None
    from pymongo import MongoClient
    mc = MongoClient(values["DATABASE_URL"], serverSelectionTimeoutMS=3000)
    mc.admin.command("ping")
    try:
        if not args.skip_unit:
            run("pytest", ["-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"])
        with (root / "server.log").open("w", encoding="utf-8") as log:
            proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
                                     "--port", str(args.port), "--log-level", "warning"],
                                    cwd=root / "backend", env=env, stdout=log, stderr=subprocess.STDOUT)
        import httpx
        with httpx.Client(base_url=env["E2E_BASE"], timeout=15, trust_env=False) as c:
            for _ in range(60):
                if proc.poll() is not None:
                    raise RuntimeError("隔离后端启动失败，见 server.log")
                try:
                    if c.get("/api/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("隔离后端未就绪")
            assert c.get("/docs").status_code == 404
            assert c.get("/openapi.json").status_code == 404
            run("e2e", ["tests/e2e_verify.py"])
            run("websocket", ["tests/e2e_ws_verify.py"])
            r = c.post("/admin/login", json={"username": values["ADMIN_USERNAME"],
                                            "password": values["ADMIN_PASSWORD"]})
            r.raise_for_status()
            h = {"Authorization": "Bearer " + r.json()["token"]}
            r = c.post("/admin/classes", headers=h, json={"class_name": "隔离验收班", "grade": "测试"})
            r.raise_for_status()
            cid = r.json()["id"]
            c.post("/admin/students/generate-codes", headers=h,
                   json={"class_id": cid, "student_count": 2}).raise_for_status()
            students = c.get("/admin/students", headers=h, params={"class_id": cid}).json()["items"]
            fixture = {"class_id": cid, "students": students}
            (root / "backend" / "_ui_fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
            for fmt, typ in (("openai", "chat"), ("anthropic", "code"), ("openai", "image"),
                             ("openai_video", "video"), ("minimax_music", "audio")):
                r = c.post("/admin/models", headers=h, json={"model_id": f"review-{typ}",
                       "model_name": f"验收{typ}", "provider": "Review", "model_type": typ,
                       "api_format": fmt})
                r.raise_for_status()
                c.put(f"/admin/models/{r.json()['id']}/toggle", headers=h,
                      params={"is_active": "true"}).raise_for_status()
            if not args.skip_ui:
                run("ui", ["tests/ui_probe.py", "all"])
                run("ui-workspace", ["tests/ui_workspace_files_probe.py"])
                run("ui-regressions", ["tests/ui_review_regressions.py"])
                run("ui-attendance", ["tests/ui_attendance_rounds.py"])
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        # 只删除此进程创建的随机测试库，绝不根据外部配置选择清理目标。
        assert dbname.startswith("aitp_test_")
        mc.drop_database(dbname)
        mc.close()
        (root / "results.json").write_text(json.dumps(outcomes, indent=2), encoding="utf-8")
    print("隔离验收结束：" + json.dumps(outcomes), flush=True)
    return 1 if any(outcomes.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
