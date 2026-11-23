"""隔离环境下真实浏览器专项回归；配合 run_isolated_review.py 使用。"""
import json
import os
from pathlib import Path
import sys

import httpx
from dotenv import dotenv_values
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parent.parent
BASE = os.environ["E2E_BASE"]
if not os.environ.get("DATABASE_NAME", "").startswith("aitp_test_"):
    raise SystemExit("只能在隔离测试库运行")
ENV = dotenv_values(ROOT.parent / "deploy" / ".env")
FIXTURE = json.loads((ROOT / "_ui_fixture.json").read_text(encoding="utf-8"))


def main():
    passed = []
    errors = []
    with httpx.Client(base_url=BASE, timeout=20) as c, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        pg = browser.new_page(viewport={"width": 1440, "height": 900})
        pg.on("pageerror", lambda err: errors.append(str(err)))
        pg.goto(BASE)
        pg.locator("#tab-tea").click()
        pg.locator("#u").fill(ENV["ADMIN_USERNAME"])
        pg.locator("#p").fill(ENV["ADMIN_PASSWORD"])
        pg.locator("#login-tea").click()
        pg.locator(".sidebar").wait_for()
        h = {"Authorization": "Bearer " + pg.evaluate("State.token")}
        pg.locator('[data-tab="models"]').click()
        toggle = pg.locator('input[data-toggle]').first
        expect(toggle).to_be_checked()
        with pg.expect_response(lambda r: "/toggle?" in r.url and r.request.method == "PUT"):
            toggle.locator("..").click()
        pg.reload()
        expect(pg.locator('input[data-toggle]').first).not_to_be_checked()
        with pg.expect_response(lambda r: "/toggle?" in r.url and r.request.method == "PUT"):
            pg.locator('input[data-toggle]').first.locator("..").click()
        passed.append("模型启用状态回显及切换持久化")

        # 用延迟响应复现：切走以后不得让旧页面的测试结果弹窗抢占新页面。
        requests = []
        def defer(route):
            requests.append(route)
        pg.route("**/admin/models/*/test", defer)
        pg.locator('button[data-test]').first.click()
        pg.wait_for_timeout(300)
        assert requests
        pg.locator('[data-tab="overview"]').click()
        requests[0].fulfill(json={"model_id": "slow", "ok": True, "results": [], "suggestion": "mock"})
        pg.wait_for_timeout(600)
        expect(pg.locator("#modal-root .modal")).to_have_count(0)
        pg.unroute("**/admin/models/*/test", defer)
        passed.append("模型测试迟到响应不会在其他页面弹窗")

        xss_name = '<img src=x onerror="window.__xss_hit=1">'
        r = c.post("/admin/classes", headers=h, json={"class_name": xss_name})
        r.raise_for_status()
        cid = r.json()["id"]
        pg.locator('[data-tab="classes"]').click()
        pg.locator(f'[data-gen="{cid}"]').click()
        expect(pg.locator("#modal-root img")).to_have_count(0)
        assert pg.evaluate("window.__xss_hit || 0") == 0
        pg.locator("#m-cancel").click()
        c.delete(f"/admin/classes/{cid}", headers=h).raise_for_status()
        passed.append("班级名包含 HTML 时弹窗仍为纯文本")
        pg.screenshot(path=str(ROOT / "_ui_shots" / "review-classes.png"), full_page=True)

        stu = FIXTURE["students"][0]
        c.post("/admin/students/reset-login", headers=h, json={"student_ids": [stu["id"]]}).raise_for_status()
        pg.locator("#logout").click()
        pg.locator("#sid").fill(stu["student_id"])
        pg.locator("#invite").fill("bad-code")
        pg.locator("#login-stu").click()
        expect(pg.locator("#toast-wrap")).to_contain_text("错误")
        expect(pg.locator("#sid")).to_have_value(stu["student_id"])
        expect(pg.locator("#invite")).to_have_value("bad-code")
        passed.append("错误登录保留已输入凭据")
        pg.locator("#invite").fill(stu["invite_code"])
        pg.locator("#login-stu").click()
        pg.locator("#reset-code").wait_for()
        pg.locator("#reset-code").click()
        pg.locator("#m-ok").click()
        expect(pg.locator("#new-code-input")).to_be_visible()
        pg.locator("#new-code-input").fill("abc")
        pg.locator("#m-ok").click()
        expect(pg.locator("#new-code-input")).to_have_value("abc")
        pg.locator("#m-cancel").click()
        passed.append("邀请码校验失败保留弹窗及输入")
        pg.locator('[data-tab="files"]').click()
        for button, field in (("#fm-new-file", "#nf-name"), ("#fm-new-dir", "#nd-name")):
            pg.locator(button).click()
            pg.locator("#m-ok").click()
            expect(pg.locator(field)).to_be_visible()
            pg.locator("#m-cancel").click()
        passed.append("新建文件及目录空值校验不关闭弹窗")

        sh = {"Authorization": "Bearer " + pg.evaluate("State.token")}
        c.post("/student/workspace/write", headers=sh,
               json={"path": "source/check.txt", "content": "保留文件"}).raise_for_status()
        c.post("/student/workspace/move", headers=sh,
               json={"path": "source/check.txt", "dest_dir": ""}).raise_for_status()
        assert c.get("/student/workspace/read", headers=sh, params={"path": "check.txt"}).json()["content"] == "保留文件"
        passed.append("网盘文件可移动到根目录（真实 API）")
        pg.reload()
        expect(pg.locator("#student-main")).to_contain_text("check.txt")
        pg.wait_for_timeout(500)
        key_box = pg.locator("#my-key").bounding_box()
        footer_box = pg.locator("#app-copyright").bounding_box()
        assert key_box["y"] + key_box["height"] < footer_box["y"], "版权页脚不得遮挡 API Key"
        pg.screenshot(path=str(ROOT / "_ui_shots" / "review-workspace.png"), full_page=True)
        assert not errors, errors
        passed.append("浏览器无未捕获 JS 异常")
        browser.close()
    for item in passed:
        print("[PASS] " + item)
    print(f"专项回归：{len(passed)} PASS / 0 FAIL")


if __name__ == "__main__":
    main()
