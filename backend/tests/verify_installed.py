"""已安装实例验收（仅显式 --allow-production 才允许写测试数据）。

新建的班级、学生、文件均精确按本次 ID 在 finally 清理，不批量匹配生产名称。
不改变原有模型/全局开关，不调用付费上游。使用安装目录中的配置而非源码 .env。
"""
import argparse
import json
from pathlib import Path
import time
import uuid

import httpx
from dotenv import dotenv_values


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--allow-production", action="store_true")
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--install-dir", default="C:/AITP")
    ap.add_argument("--sandbox-only", action="store_true")
    args = ap.parse_args()
    if not args.allow_production:
        raise SystemExit("必须显式指定 --allow-production；普通回归请用 run_isolated_review.py")
    root = Path(args.install_dir)
    config = dotenv_values(root / "deploy" / ".env")
    results, owned_classes = [], []
    def check(name, ok, detail=""):
        results.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)
    with httpx.Client(base_url=args.base, timeout=120, trust_env=False) as c:
        r = c.post("/admin/login", json={"username": config.get("ADMIN_USERNAME", "admin"),
                                        "password": config["ADMIN_PASSWORD"]})
        r.raise_for_status()
        h = {"Authorization": "Bearer " + r.json()["token"]}
        before_classes = {x["id"] for x in c.get("/admin/classes", headers=h).json()}
        before_count = c.get("/admin/students", headers=h, params={"page_size": 1}).json()["total"]
        check("管理员登录", True)
        check("HTTP 健康", c.get("/api/health").json().get("status") == "ok")
        check("生产接口文档关闭", all(c.get(p).status_code == 404 for p in ("/docs", "/openapi.json", "/redoc")))
        models = c.get("/admin/models", headers=h).json()
        check("模型返回启用状态", bool(models) and all("is_active" in m for m in models), f"{len(models)} 个模型")
        try:
            name = "V511-Computer-Science-Verification-" + uuid.uuid4().hex[:8]
            r = c.post("/admin/classes", headers=h, json={"class_name": name, "grade": "验收"})
            r.raise_for_status()
            cid = r.json()["id"]
            owned_classes.append(cid)
            c.post("/admin/students/generate-codes", headers=h,
                   json={"class_id": cid, "student_count": 1}).raise_for_status()
            s = c.get("/admin/students", headers=h, params={"class_id": cid}).json()["items"][0]
            check("长班名邀请码长度", len(s["invite_code"]) <= 30)
            body = {"student_id": s["student_id"], "invite_code": s["invite_code"], "device_id": uuid.uuid4().hex}
            r = c.post("/student/login", json=body)
            r.raise_for_status()
            sh = {"Authorization": "Bearer " + r.json()["token"]}
            check("长班名学生实际登录", True)
            start = time.monotonic()
            r = c.post("/student/run-code", headers=sh, json={"code": "print('verified-sandbox')"})
            r.raise_for_status()
            check("实际沙箱运行", r.json().get("returncode") == 0 and "verified-sandbox" in r.json().get("stdout", ""),
                  f"{time.monotonic() - start:.2f}s rc={r.json().get('returncode')} stderr={r.json().get('stderr', '')[:240]}")
            ov = c.get("/admin/usage/overview", headers=h).json()
            check("执行后 OS 隔离状态", ov.get("sandbox_isolation") in ("os_account", "container"), str(ov.get("sandbox_isolation")))
            # 只探测受保护路径能否打开，不读取或输出真实密钥。
            r = c.post("/student/run-code", headers=sh, json={"code": "open(r'C:\\AITP\\deploy\\.env').close()"})
            r.raise_for_status()
            check("沙箱拒绝打开配置", r.json().get("returncode") != 0 and "PermissionError" in r.json().get("stderr", ""))
            if not args.sandbox_only:
                second = {**body, "device_id": uuid.uuid4().hex}
                check("单机登录拒绝他机", c.post("/student/login", json=second).status_code == 409)
                check("心跳续期", c.post("/student/heartbeat", headers=sh).status_code == 200)
                c.post("/student/workspace/write", headers=sh, json={"path": "source/test.txt", "content": "验收内容"}).raise_for_status()
                c.post("/student/workspace/move", headers=sh, json={"path": "source/test.txt", "dest_dir": ""}).raise_for_status()
                check("网盘根目录移动", c.get("/student/workspace/read", headers=sh, params={"path": "test.txt"}).json().get("content") == "验收内容")
                r = c.post("/student/workspace/upload", headers=sh, files={"file": ("upload.txt", b"test upload", "text/plain")})
                check("真实文件上传", r.status_code == 200)
                reset = c.post(f"/admin/students/{s['id']}/reset-code", headers=h)
                reset.raise_for_status()
                check("重置后旧令牌失效", c.get("/student/profile", headers=sh).status_code == 401)
                r = c.post("/student/login", json={**second, "invite_code": reset.json()["invite_code"]})
                check("重置后换机可登录", r.status_code == 200)
                if r.status_code == 200:
                    c.post("/student/logout", headers={"Authorization": "Bearer " + r.json()["token"]})
                # 真机浏览器：教师实际登录和导航、学生只用本次专属账号。
                from playwright.sync_api import sync_playwright
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel="msedge", headless=True)
                    page = browser.new_page(viewport={"width": 1440, "height": 900})
                    errors = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    page.goto(args.base)
                    page.locator("#tab-tea").click()
                    page.locator("#u").fill(config.get("ADMIN_USERNAME", "admin"))
                    page.locator("#p").fill(config["ADMIN_PASSWORD"])
                    page.locator("#login-tea").click()
                    page.locator(".sidebar").wait_for()
                    for tab in ("overview", "classes", "students", "attendance", "models", "assignments", "workspace"):
                        page.locator(f'[data-tab="{tab}"]').first.click()
                        page.wait_for_load_state("networkidle")
                        page.wait_for_function("!document.querySelector('#admin-content').innerText.includes('加载中')", timeout=30000)
                        if tab == "attendance":
                            page.locator('#att-begin').wait_for()
                            check("轮次考勤默认IP排序", page.locator('#att-sort').input_value() == 'ip'
                                  and page.locator('#att-order').input_value() == 'asc')
                        check("已安装前端导航 " + tab, not errors and page.locator("#admin-content").inner_text().strip() != "")
                    page.screenshot(path=str(root / "logs" / "review-installed-admin.png"))
                    page.locator("#logout").click()
                    page.locator("#sid").fill(s["student_id"])
                    page.locator("#invite").fill(reset.json()["invite_code"])
                    page.locator("#login-stu").click()
                    page.locator("#student-main").wait_for()
                    page.locator('[data-tab="files"]').click()
                    page.get_by_text("test.txt", exact=True).wait_for()
                    page.screenshot(path=str(root / "logs" / "review-installed-student.png"))
                    check("已安装学生网盘页面", not errors)
                    page.locator("#logout").click()
                    browser.close()
        finally:
            for cid in owned_classes:
                r = c.delete(f"/admin/classes/{cid}", headers=h)
                check("清理本次专属班级和学生", r.status_code == 200)
            after_classes = {x["id"] for x in c.get("/admin/classes", headers=h).json()}
            after_count = c.get("/admin/students", headers=h, params={"page_size": 1}).json()["total"]
            check("既有班级 ID 集合不变", before_classes == after_classes)
            check("学生总数不变", before_count == after_count, str(after_count))
            (root / "logs" / "review-installed-results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    failed = sum(not r["ok"] for r in results)
    print(f"实际环境：{len(results) - failed} PASS / {failed} FAIL")
    return bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
