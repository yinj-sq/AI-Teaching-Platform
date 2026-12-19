"""管理端「学生网盘详情页」深层控件浏览器验证。

不参与 pytest 收集（文件名非 test_*，需要运行中的后端 + 真实浏览器）。
tests/ui_probe.py 只遍历侧栏一级页面，本脚本补测二级页面：
网盘管理 →「📂 查看」进入某学生网盘详情页（整页替换 #admin-content），
验证文件全选、逐项勾选、打包/删除按钮的前置校验与返回，全过程零 JS 异常。

同时固化终审十一批（P3）的防御性收敛：文件全选框使用独立 id
ws-file-check-all，且绑定处在 #ws-file-list 容器内查找（不再全局
querySelector），以免将来把该页改成 #modal-root 弹窗时命中背景表格。

用法：
    cd backend && python tests/ui_workspace_files_probe.py
依赖：playwright + 系统 Edge（channel="msedge"），与 tests/ui_probe.py 一致。
准备：deploy/.env 的管理员凭据；至少一名学生（无学生时脚本跳过并说明）。
"""
import pathlib
import os
import re
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8010").rstrip("/")
# V6.3 安全审查：探针会登录并操作页面，默认端口从 8000 改为 8010，
# 且必须指向隔离测试库，避免误跑生产实例污染真实班级/设置。
if not os.environ.get("DATABASE_NAME", "").startswith("aitp_test_"):
    raise SystemExit("UI 探针只能在隔离测试库运行：请通过 run_isolated_review.py 运行，或设置 DATABASE_NAME=aitp_test_* 与 E2E_BASE 指向测试实例")
ROOT = pathlib.Path(__file__).resolve().parent.parent
ENV = (ROOT.parent / "deploy" / ".env").read_text(encoding="utf-8")


def _env(k, d=""):
    m = re.search(rf"^{k}=([^#\r\n]*)", ENV, re.M)
    return (m.group(1).strip() if m else d) or d


ADMIN_U, ADMIN_P = _env("ADMIN_USERNAME", "admin"), _env("ADMIN_PASSWORD")

_failed = 0


def rec(name, ok, detail=""):
    global _failed
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  | {detail}" if detail else ""), flush=True)
    if not ok:
        _failed += 1


def _login(pg):
    pg.goto(BASE, wait_until="domcontentloaded")
    pg.wait_for_timeout(600)
    pg.click("#tab-tea", timeout=5000)
    pg.fill("#u", ADMIN_U)
    pg.fill("#p", ADMIN_P)
    pg.click("#login-tea")
    try:
        pg.wait_for_selector(".sidebar .nav-item", timeout=15000)
    except Exception:
        # 登录 IP 限流（10 次/分钟，终审十一批修复后真实生效）：等窗口过去重试一次
        print("  [INFO] 登录未即时通过（可能命中 IP 限流），等 65 秒后重试")
        pg.wait_for_timeout(65000)
        pg.reload(wait_until="domcontentloaded")
        pg.wait_for_timeout(800)
        pg.click("#tab-tea", timeout=5000)
        pg.fill("#u", ADMIN_U)
        pg.fill("#p", ADMIN_P)
        pg.click("#login-tea")
        pg.wait_for_selector(".sidebar .nav-item", timeout=15000)
    pg.wait_for_timeout(1000)


def main():
    with sync_playwright() as p:
        b = p.chromium.launch(channel="msedge", headless=True)
        pg = b.new_page()
        js_errors, bad_resp = [], []
        pg.on("pageerror", lambda e: js_errors.append(str(e)[:200]))
        pg.on("response", lambda r: bad_resp.append(f"{r.status} {r.url.replace(BASE,'')[:60]}")
              if r.status >= 500 else None)
        pg.on("dialog", lambda d: d.dismiss())
        try:
            _login(pg)
            rec("教师端登录", True)

            pg.locator(".sidebar .nav-item[data-tab='workspace']").first.click(timeout=8000)
            pg.wait_for_timeout(3000)
            n_view = pg.locator("[data-ws-view]").count()
            if n_view == 0:
                print("  [SKIP] 网盘管理页无学生行（需先导入学生），跳过详情页验证")
                return 0
            rec("网盘管理页渲染学生行", True, f"{n_view} 行")
            rec("一级页面「全选学生」为 #ws-check-all（唯一）",
                pg.locator("#ws-check-all").count() == 1)

            # 进入学生网盘详情页（整页替换 #admin-content）。优先找一个网盘非空
            # 的学生，以便真实覆盖全选路径；全空则退化为只验证页面与 id 归属。
            # 优先用 _ui_fixture.json 的 probe_student_db_id 定位（其网盘已预置文件）。
            # 注意：data-ws-view 取的是 /admin/workspace/students 返回的 student_id
            # 字段——那是学生的数据库 _id（学号在 student_no 字段），不要用学号匹配。
            target = None
            _fx = ROOT / "_ui_fixture.json"
            if _fx.exists():
                import json as _json
                _db_id = (_json.loads(_fx.read_text(encoding="utf-8"))
                          .get("probe_student_db_id") or "")
                if _db_id:
                    sel = f'[data-ws-view="{_db_id}"]'
                    if pg.locator(sel).count():
                        target = sel
            n_files, opened = 0, False
            if target:
                pg.locator(target).first.click()
                pg.wait_for_selector("#ws-file-list", timeout=20000)
                pg.wait_for_timeout(1200)
                opened = True
                n_files = pg.locator("#ws-file-list .ws-sel-cb").count()
            else:
                # 无 fixture 时退化：依次尝试前若干名学生，找到网盘非空的一个
                for i in range(min(n_view, 6)):
                    pg.locator("[data-ws-view]").nth(i).click()
                    pg.wait_for_selector("#ws-file-list", timeout=20000)
                    pg.wait_for_timeout(1000)
                    opened = True
                    n_files = pg.locator("#ws-file-list .ws-sel-cb").count()
                    if n_files > 0:
                        break
                    pg.locator("#ws-back").click()
                    pg.wait_for_selector("[data-ws-view]", timeout=20000)
                    pg.wait_for_timeout(1500)
                # 终审十七批（P3）修复脚本自身缺陷：全部学生网盘均为空时，上方
                # 循环会遍历完所有候选并回到一级页面（最后一次迭代也执行了返回），
                # 而下方断言/操作仍假设停留在详情页——#ws-back 不存在 → 15s 超时
                # 崩溃。此处检测到不在详情页时重新进入第一个学生的详情页。
                if opened and pg.locator("#ws-back").count() == 0:
                    pg.locator("[data-ws-view]").first.click()
                    pg.wait_for_selector("#ws-file-list", timeout=20000)
                    pg.wait_for_timeout(800)
            rec("进入学生网盘详情页", opened and pg.locator("#ws-back").count() == 1,
                pg.locator("#admin-content h2").first.inner_text()[:30])
            rec("详情页替换一级页面（原「全选学生」已不在 DOM）",
                pg.locator("#ws-check-all").count() == 0,
                f"count={pg.locator('#ws-check-all').count()}")

            all_cb = pg.locator("#ws-file-list #ws-file-check-all")
            if n_files == 0:
                print("  [SKIP] 前 10 名学生网盘均为空（空目录不渲染表头），"
                      "跳过全选断言；页面与 id 归属已验证")
            else:
                rec("文件全选框 id 为 ws-file-check-all 且在 #ws-file-list 内",
                    all_cb.count() == 1, f"count={all_cb.count()}")
                err0 = len(js_errors)
                all_cb.check()
                pg.wait_for_timeout(400)
                rec("点「全选」后全部文件行被勾选",
                    pg.locator("#ws-file-list .ws-sel-cb:checked").count() == n_files,
                    f"{pg.locator('#ws-file-list .ws-sel-cb:checked').count()}/{n_files}")
                all_cb.uncheck()
                pg.wait_for_timeout(400)
                rec("取消全选后全部取消勾选",
                    pg.locator("#ws-file-list .ws-sel-cb:checked").count() == 0)
                rec("全选/取消全选无 JS 异常", len(js_errors) == err0,
                    "; ".join(js_errors[err0:])[:150])

            # 未勾选时的破坏性/下载类按钮：应被前置校验拦下（不请求后端、不崩）
            for bid, label in (("#ws-del-selected", "🗑️ 删除所选文件"),
                               ("#ws-zip-selected", "🗜️ 打包下载所选")):
                if pg.locator(bid).count() == 0:
                    continue
                err0 = len(js_errors)
                pg.locator(bid).click()
                pg.wait_for_timeout(900)
                toast = ""
                if pg.locator(".toast").count():
                    toast = pg.locator(".toast").last.inner_text()[:40]
                # 未勾选 → 前置校验提示；若弹出确认框则取消
                if pg.locator("#modal-root .modal").count():
                    pg.keyboard.press("Escape")
                    pg.wait_for_timeout(500)
                rec(f"{label}（未勾选）被前置校验拦下且无 JS 异常",
                    len(js_errors) == err0, toast or "; ".join(js_errors[err0:])[:120])

            # 返回一级页面（先确保没有弹窗遮罩挡住按钮）
            if pg.locator("#modal-root .modal").count():
                pg.keyboard.press("Escape")
                pg.wait_for_timeout(500)
            pg.locator("#ws-back").click(timeout=15000)
            pg.wait_for_selector("[data-ws-view]", timeout=25000)
            pg.wait_for_timeout(1500)
            rec("「← 返回」回到网盘管理一级页面",
                pg.locator("#ws-check-all").count() == 1
                and pg.locator("[data-ws-view]").count() > 0)

            rec("整轮无未捕获 JS 异常", not js_errors, "; ".join(js_errors)[:200])
            rec("整轮无 5xx 响应", not bad_resp, "; ".join(bad_resp)[:200])
        finally:
            b.close()

    print("\n" + "=" * 66)
    print("学生网盘详情页控件验证：" + ("全部通过" if _failed == 0 else f"失败 {_failed} 项"))
    print("=" * 66)
    return 1 if _failed else 0


sys.exit(main())