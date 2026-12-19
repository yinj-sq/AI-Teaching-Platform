"""逐控件交互验证：驱动真实浏览器遍历教师端与学生端每个页面的按钮/下拉/弹窗。

pytest 不会收集本文件（文件名非 test_*）——它需要"运行中的后端 + 真实浏览器"，
属于手动验收工具，与单元测试的运行前提不同。

依赖（刻意不写进 requirements.txt，避免生产镜像携带浏览器驱动）：
    python -m venv %TEMP%\\uivenv && %TEMP%\\uivenv\\Scripts\\pip install playwright
    # 用系统已装的 Edge，无需 playwright install 下载 Chromium

准备（需要一个测试班级与学生，脚本从 _ui_fixture.json 读取）：
    # 用管理员 token 建班 + generate-codes，把结果写成 backend/_ui_fixture.json：
    # {"class_id": "...", "students": [{"id": "...", "student_id": "...", "invite_code": "..."}]}
    # 其中 "id" 为 DB 学生 id（可选）——提供后学生流程开始前会先重置其登录状态，
    # 避免 V5.1 单机登录把上一次运行残留的活跃会话当成"其他机器已登录"而 409。

用法：
    cd backend && %TEMP%\\uivenv\\Scripts\\python tests/ui_probe.py [admin|student|all]

判定不靠"看起来正常"，而是抓可观测的硬信号：
  - pageerror        未捕获 JS 异常（按钮点击直接报错的最强证据）
  - console.error    前端自报错误
  - 失败请求         5xx / 400
  - 弹窗断言         点击后 #modal-root 是否真的渲染 .modal，标题与输入项数
  - 内容区存活       点击后容器是否被清空（白屏征兆）
  - 渲染稳定         切页后轮询到节点数稳定才开始遍历（否则会漏测慢加载页）

两类控件刻意不触发，只校验其存在与可点击性：
  - MUTATING  点击即改全局配置（协作/Redis/网盘开关、保存、聚合器同步）。
              首轮遍历实测把这四个开关全改掉并同步进 44 条模型记录，必须隔离。
  - AI_CALLING 会真实调用上游 AI（产生费用与配额消耗）。
  两类对应的后端端点均已由 tests/e2e_verify.py 真实调用验证。
破坏性控件（删除/清空/重置…）只验证确认弹窗出现后取消，不执行实际删除；
"请先勾选/请先选择"属前置校验拦下，记为通过而非缺失确认框。
"""
import json
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

# 默认打本机 8000；E2E_BASE 环境变量可指向其他端口（与 e2e_verify.py 同名变量，
# 如 8001 的开发副本），避免与同机正式服务相互干扰
BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8010").rstrip("/")
# V6.3 安全审查：探针会登录并操作页面，默认端口从 8000 改为 8010，
# 且必须指向隔离测试库，避免误跑生产实例污染真实班级/设置。
if not os.environ.get("DATABASE_NAME", "").startswith("aitp_test_"):
    raise SystemExit("UI 探针只能在隔离测试库运行：请通过 run_isolated_review.py 运行，或设置 DATABASE_NAME=aitp_test_* 与 E2E_BASE 指向测试实例")
ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "_ui_shots"
SHOTS.mkdir(exist_ok=True)
ENV = (ROOT.parent / "deploy" / ".env").read_text(encoding="utf-8")
FIXTURE = json.loads((ROOT / "_ui_fixture.json").read_text(encoding="utf-8"))


def _env(k, d=""):
    m = re.search(rf"^{k}=([^#\r\n]*)", ENV, re.M)
    return (m.group(1).strip() if m else d) or d


ADMIN_U, ADMIN_P = _env("ADMIN_USERNAME", "admin"), _env("ADMIN_PASSWORD")

DESTRUCTIVE = re.compile(r"删除|清除|清空|清理|重置|停用|吊销|终止|移除|解散|撤回|批量删")
# 会导航离开/触发下载/打开新窗口的控件：单独验证，不在遍历中点
SKIP_ALWAYS = re.compile(r"退出|登出|PPT\s*编辑器|打开编辑器|下载|导出|模板")
# 「直接生效」的写入类控件：不弹确认框，点击即改全局配置或拉取上游数据。
# 遍历时跳过——它们对应的后端端点已由 tests/e2e_verify.py 真实调用验证过，
# 在 UI 遍历里点击只会污染被测环境（首轮遍历实测把协作开关、Redis 开关、
# 网盘默认开关、默认上传开关全部改掉，并向 model_configs 同步进 44 条记录）。
MUTATING = re.compile(
    r"^(开始考勤|结束考勤|关闭默认|开启默认|禁止默认上传|允许默认上传|开启学生协作|关闭学生协作|"
    r"保存协作参数|开启\s*Redis|关闭\s*Redis|测试连接|🔄?\s*从聚合器同步|"
    r"保存配置|保存修改|保存|应用)")
# 会真实调用上游 AI（产生费用/配额消耗）的控件：只验证其存在与可点击性，不触发。
# 对应链路已由 tests/e2e_verify.py 覆盖到 prompt-preview 且明确不打真实上游。
AI_CALLING = re.compile(r"^(发送|🎨?\s*生成图片|🎬?\s*生成视频|🎵?\s*生成音乐|生成|▶\s*全部运行|"
                        r"🔍\s*代码解释|🐛\s*Bug修复|⚡\s*优化|✅\s*代码检查|📝\s*添加注释|"
                        r"🔄\s*重构|📄\s*生成文档|📝\s*编写排序算法|🔍\s*解释机器学习|"
                        r"📊\s*绘制正弦波|⚡\s*代码性能优化|AI\s)")
# 需要真实业务前置数据（接收班级/学生、有效作业等）的按钮：无前置数据时点击
# 会被后端业务校验以 400 拦下（如作业无接收人发布 → 400「未选择接收班级或
# 学生」）——这是正确行为，不是缺陷；对应成功链路由 e2e_verify 覆盖。
# 终审十三批补充：此前「📢 发布」被 400 误判为 FAIL（遍历环境中的作业均为
# 无班级占位数据，发布校验正确拦下）。
NEEDS_DATA = re.compile(r"^(📢?\s*发布|立即批改|AI\s*批改|开始批改|结束批改)$")

results = []


def rec(page, ctrl, status, detail=""):
    results.append({"page": page, "control": ctrl, "status": status, "detail": detail})
    print(f"  [{status.upper():4}] {page} :: {ctrl}" + (f"  | {detail}" if detail else ""), flush=True)


def wait_render_stable(pg, sel, timeout_ms=6000):
    """等待容器渲染稳定：节点数连续两次采样相同即认为完成。

    首轮遍历教训：切页后固定 sleep 1.6s 就取节点数/遍历按钮，config 页（需等
    /admin/config 与 /admin/collab/redis-settings 两个请求）此时只渲染出外层
    card，于是既误报"仅 1 个节点"，又整页漏测了 6 个按钮与 20 个输入项。
    """
    try:
        pg.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass
    last, stable = -1, 0
    for _ in range(int(timeout_ms / 250)):
        try:
            n = pg.locator(f"{sel} *").count()
        except Exception:
            n = -1
        if n == last and n > 0:
            stable += 1
            if stable >= 2:
                return n
        else:
            stable = 0
        last = n
        pg.wait_for_timeout(250)
    return last



class Probe:
    def __init__(self, pg):
        self.pg = pg
        self.js, self.con, self.bad = [], [], []
        pg.on("pageerror", lambda e: self.js.append(str(e)[:180]))
        pg.on("console", self._console)
        pg.on("response", self._resp)
        pg.on("dialog", lambda d: d.dismiss())   # 原生 confirm/alert 一律取消

    def _console(self, m):
        if m.type == "error" and "Failed to load resource" not in m.text:
            self.con.append(m.text[:180])

    def _resp(self, r):
        if r.status >= 400:
            self.bad.append(f"{r.status} {r.request.method} {r.url.replace(BASE, '')[:70]}")

    def mark(self):
        return (len(self.js), len(self.con), len(self.bad))

    def since(self, m):
        return self.js[m[0]:], self.con[m[1]:], self.bad[m[2]:]

    def modal(self):
        return self.pg.locator("#modal-root .modal").count() > 0

    def modal_title(self):
        try:
            return self.pg.locator("#modal-root .modal h3").first.inner_text(timeout=800).strip()[:30]
        except Exception:
            return ""

    def modal_fields(self):
        try:
            return self.pg.locator("#modal-root .modal-body input, #modal-root .modal-body select,"
                                   " #modal-root .modal-body textarea").count()
        except Exception:
            return 0

    def close_modal(self):
        for _ in range(3):
            if not self.modal():
                return True
            try:
                c = self.pg.locator("#m-cancel")
                if c.count() and c.first.is_visible():
                    c.first.click(timeout=1200)
                else:
                    self.pg.keyboard.press("Escape")
            except Exception:
                try:
                    self.pg.keyboard.press("Escape")
                except Exception:
                    pass
            self.pg.wait_for_timeout(250)
        if self.modal():
            self.pg.evaluate("() => { const r = document.getElementById('modal-root');"
                             " if (r && r._closeModal) r._closeModal(); else if (r) r.innerHTML=''; }")
            self.pg.wait_for_timeout(150)
        return not self.modal()

    def toast(self):
        try:
            return self.pg.locator("#toast-wrap").inner_text(timeout=400).strip().replace("\n", " ")[:70]
        except Exception:
            return ""


def sweep_tab(pb, page_label, content_sel):
    """遍历当前标签页内所有可见 select 与 button。"""
    pg = pb.pg

    # ── 下拉框：逐选项切换 ──
    n_sel = pg.locator(f"{content_sel} select:visible").count()
    for i in range(n_sel):
        try:
            sel = pg.locator(f"{content_sel} select:visible").nth(i)
            sid = sel.get_attribute("id") or sel.get_attribute("class") or f"select#{i}"
            k = sel.locator("option").count()
            if k <= 1:
                continue
            picked = []
            broke = False
            for j in range(min(k, 6)):
                m = pb.mark()
                opt = sel.locator("option").nth(j)
                val = opt.get_attribute("value")
                txt = (opt.inner_text() or "").strip()[:12]
                sel.select_option(value=val if val is not None else txt, timeout=2500)
                pg.wait_for_timeout(400)
                js, con, bad = pb.since(m)
                hard = [b for b in bad if b.startswith("5")]
                if js or con or hard:
                    rec(page_label, f"下拉 {sid} → {txt}", "fail", (js or con or hard)[0][:85])
                    broke = True
                    break
                picked.append(txt or "(空)")
            if not broke:
                rec(page_label, f"下拉 {sid}", "ok", f"{k} 项，逐一切换正常: {'/'.join(picked[:4])}")
        except Exception as e:
            rec(page_label, f"下拉#{i}", "warn", str(e)[:70])

    # ── 按钮：逐个点击 ──
    labels, seen = [], set()
    cnt = pg.locator(f"{content_sel} button:visible").count()
    for i in range(cnt):
        try:
            b = pg.locator(f"{content_sel} button:visible").nth(i)
            t = (b.inner_text(timeout=600) or b.get_attribute("title") or "").strip()
        except Exception:
            continue
        t = t.replace("\n", " ")[:22]
        if not t or t in seen:
            continue
        seen.add(t)
        labels.append(t)

    for label in labels:
        if label == "测试" and "models" in page_label:
            # 专门验证慢响应弹窗，不把“尚未返回”误报为通过；不访问付费上游。
            endpoint = "**/admin/models/*/test"
            def mock_model_test(route):
                import time
                time.sleep(0.8)
                route.fulfill(status=200, json={
                    "model_id": "ui-mock", "ok": True,
                    "results": [{"format": "openai", "ok": True, "status": 200,
                                 "latency_ms": 800, "url": "https://upstream.invalid/v1/chat/completions",
                                 "detail": "受控响应，仅验证 UI"}],
                    "suggestion": "模拟连通性测试完成",
                })
            pg.route(endpoint, mock_model_test)
            mark = pb.mark()
            try:
                pg.locator(f"{content_sel} button[data-test]:visible").first.click()
                pg.locator("#modal-root .modal h3").filter(has_text="连通性测试").wait_for(timeout=10000)
                pg.locator("#m-ok").click()
                pg.locator("#modal-root .modal").wait_for(state="detached")
                js, con, bad = pb.since(mark)
                rec(page_label, label, "fail" if js or con or bad else "ok",
                    (js or con or bad or ["受控慢响应：结果弹窗出现并可关闭，未调用真实上游"])[0])
            except Exception as e:
                rec(page_label, label, "fail", str(e)[:180])
            finally:
                pg.unroute(endpoint, mock_model_test)
                pb.close_modal()
            continue
        if SKIP_ALWAYS.search(label):
            rec(page_label, label, "skip", "导航/下载类，单独验证")
            continue
        if MUTATING.match(label):
            rec(page_label, label, "skip", "写入类（点击即改全局配置），端点由 e2e_verify 验证")
            continue
        if AI_CALLING.match(label):
            # 存在性与可点击性仍然校验，只是不真的触发上游调用
            try:
                el = pg.locator(f"{content_sel} button:visible",
                                has_text=re.compile(re.escape(label))).first
                usable = el.count() > 0 and el.is_enabled()
            except Exception:
                usable = False
            rec(page_label, label, "skip" if usable else "warn",
                "AI 调用类：控件可用，未触发上游（避免费用）" if usable else "控件不可用")
            continue
        if NEEDS_DATA.match(label):
            # 存在性校验；不触发（遍历环境无真实前置数据，点击必然业务校验拦下）
            try:
                el = pg.locator(f"{content_sel} button:visible",
                                has_text=re.compile(re.escape(label))).first
                usable = el.count() > 0 and el.is_enabled()
            except Exception:
                usable = False
            rec(page_label, label, "skip" if usable else "warn",
                "需真实业务前置数据（作业/班级），成功链路由 e2e_verify 覆盖"
                if usable else "控件不可用")
            continue
        try:
            btn = pg.locator(f"{content_sel} button:visible", has_text=re.compile(re.escape(label))).first
            if not btn.count() or not btn.is_visible() or not btn.is_enabled():
                continue
        except Exception:
            continue

        m = pb.mark()
        try:
            btn.click(timeout=3500)
        except Exception as e:
            rec(page_label, label, "warn", f"不可点击: {str(e)[:60]}")
            continue
        pg.wait_for_timeout(500)

        js, con, bad = pb.since(m)
        hard_bad = [b for b in bad if b.startswith("5") or b.startswith("400")]
        has_modal = pb.modal()
        title = pb.modal_title() if has_modal else ""
        fields = pb.modal_fields() if has_modal else 0
        tst = pb.toast()
        alive = pg.locator(content_sel).count() > 0
        # 「请先勾选/请先选择」= 前置校验拦下，本就不该走到确认弹窗，属正确行为
        precheck = bool(re.search(r"请先(勾选|选择|输入|填写)|请选择|未选择", tst))

        if js:
            rec(page_label, label, "fail", f"JS 异常: {js[0][:85]}")
        elif con:
            rec(page_label, label, "fail", f"console.error: {con[0][:85]}")
        elif hard_bad:
            rec(page_label, label, "fail", f"请求失败: {hard_bad[0][:85]}")
        elif not alive:
            rec(page_label, label, "fail", "内容区被清空（疑似白屏）")
        elif DESTRUCTIVE.search(label) and not has_modal and not precheck:
            rec(page_label, label, "warn", f"破坏性控件未弹确认框（toast={tst or '无'}）")
        elif DESTRUCTIVE.search(label) and precheck:
            rec(page_label, label, "ok", f"前置校验拦下：{tst.split()[0] if tst else ''}")
        elif has_modal:
            desc = f"弹窗「{title or '(无标题)'}」"
            if fields:
                desc += f"，{fields} 个输入项"
            rec(page_label, label, "ok", desc)
        elif tst:
            rec(page_label, label, "ok", f"toast: {tst}")
        else:
            rec(page_label, label, "ok", "无异常")

        if has_modal and not pb.close_modal():
            rec(page_label, label, "warn", "弹窗无法关闭")
        pg.wait_for_timeout(120)


def walk_sidebar(pb, side, content_sel, prefix):
    pg = pb.pg
    items = pg.locator(".sidebar .nav-item")
    tabs = []
    for i in range(items.count()):
        t = items.nth(i).get_attribute("data-tab")
        txt = (items.nth(i).inner_text() or "").strip()[:14]
        if t:
            tabs.append((t, txt))
    print(f"\n  {side} 侧边栏标签页 {len(tabs)} 个: {[t for t, _ in tabs]}\n", flush=True)
    for tid, txt in tabs:
        m = pb.mark()
        try:
            pg.locator(f".sidebar .nav-item[data-tab='{tid}']").first.click(timeout=5000)
        except Exception as e:
            rec(f"{prefix}/{tid}", "切换标签页", "fail", str(e)[:80])
            continue
        rendered = wait_render_stable(pg, content_sel)
        js, con, bad = pb.since(m)
        hard = [b for b in bad if b.startswith("5") or b.startswith("400")]
        if js or con or hard:
            rec(f"{prefix}/{tid}", f"切换到「{txt}」", "fail", (js or con or hard)[0][:85])
        else:
            n_in = pg.locator(f"{content_sel} input, {content_sel} select, {content_sel} textarea").count()
            n_btn = pg.locator(f"{content_sel} button").count()
            rec(f"{prefix}/{tid}", f"切换到「{txt}」", "ok",
                f"渲染 {rendered} 节点 / {n_btn} 按钮 / {n_in} 输入项")
        try:
            pg.screenshot(path=str(SHOTS / f"{prefix.replace('/', '_')}_{tid}.png"))
        except Exception:
            pass
        sweep_tab(pb, f"{prefix}/{tid}", content_sel)
    return [t for t, _ in tabs]


def admin_flow(pb):
    pg = pb.pg
    pg.goto(BASE, wait_until="networkidle")
    pg.wait_for_timeout(1800)

    def teacher_tab():
        """确保停留在教师登录页签——登录失败会重渲染登录页并回到学生页签。"""
        for _ in range(3):
            try:
                if pg.locator("#u").is_visible():
                    return True
                pg.click("#tab-tea", timeout=3000)
                pg.wait_for_timeout(400)
            except Exception:
                pg.wait_for_timeout(300)
        return pg.locator("#u").is_visible()

    # 登录页控件
    for bid, name in (("#tab-stu", "学生登录页签"), ("#tab-tea", "教师登录页签")):
        m = pb.mark()
        pg.click(bid, timeout=4000)
        pg.wait_for_timeout(350)
        js, con, _ = pb.since(m)
        rec("登录页", name, "fail" if (js or con) else "ok", (js or con)[0][:70] if (js or con) else "切换正常")

    # 空表单提交（应校验提示而非崩溃）
    teacher_tab()
    m = pb.mark()
    pg.click("#login-tea")
    pg.wait_for_timeout(1000)
    js, _, _ = pb.since(m)
    rec("登录页", "空表单提交「登录」", "fail" if js else "ok", js[0][:70] if js else f"toast: {pb.toast() or '（无）'}")

    # 错误密码（应 401 提示而非崩溃）
    if teacher_tab():
        pg.fill("#u", ADMIN_U)
        pg.fill("#p", "wrong-password-xyz")
        m = pb.mark()
        pg.click("#login-tea")
        pg.wait_for_timeout(1600)
        js, _, bad = pb.since(m)
        rec("登录页", "错误密码登录", "fail" if js else "ok",
            f"已拒绝({[b[:3] for b in bad][:1]})，toast: {pb.toast() or '（无）'}")

    # 正确登录
    if not teacher_tab():
        rec("登录页", "教师正确登录", "fail", "教师表单不可见")
        return
    pg.fill("#u", ADMIN_U)
    pg.fill("#p", ADMIN_P)
    m = pb.mark()
    pg.click("#login-tea")
    pg.wait_for_timeout(3500)
    ok = pg.locator(".sidebar .nav-item").count() > 0
    rec("登录页", "教师正确登录", "ok" if ok else "fail",
        "已进入后台" if ok else f"未进入（toast={pb.toast()}, js={pb.since(m)[0][:1]}）")
    if not ok:
        return
    walk_sidebar(pb, "教师端", "#admin-content", "教师端")

    # 单独验证退出登录
    m = pb.mark()
    pg.click("#logout", timeout=4000)
    pg.wait_for_timeout(1200)
    if pb.modal():
        t = pb.modal_title()
        pg.locator("#m-ok").click(timeout=2000)
        pg.wait_for_timeout(1500)
        rec("教师端", "退出登录", "ok", f"确认弹窗「{t}」后退出")
    js, con, _ = pb.since(m)
    back = pg.locator("#tab-tea").count() > 0
    rec("教师端", "退出后回到登录页", "ok" if back and not js else "fail",
        "已回到登录页" if back else (js[0][:70] if js else "未回到登录页"))


def _release_fixture_sessions():
    """V5.1 单机登录前置：释放 fixture 学生的登录占用。

    上一次探测运行（或外部脚本）可能留下仍活跃的会话（心跳 10 分钟内），
    学生登录会被 409「已在其他机器登录」拒绝——先经管理端重置登录状态。
    fixture 含 DB id 时才生效（可选字段）；失败静默，不影响后续断言。
    """
    import json as _json
    import urllib.request as _ur
    try:
        ids = [s["id"] for s in FIXTURE.get("students", []) if s.get("id")]
        if not ids:
            return
        req = _ur.Request(
            f"{BASE}/admin/login",
            data=_json.dumps({"username": ADMIN_U, "password": ADMIN_P}).encode(),
            headers={"Content-Type": "application/json"})
        tok = _json.loads(_ur.urlopen(req, timeout=10).read())["token"]
        req = _ur.Request(
            f"{BASE}/admin/students/reset-login",
            data=_json.dumps({"student_ids": ids}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
        _ur.urlopen(req, timeout=10).read()
    except Exception:
        pass


def student_flow(pb):
    _release_fixture_sessions()
    pg = pb.pg
    stu = FIXTURE["students"][0]
    pg.goto(BASE, wait_until="networkidle")
    pg.wait_for_timeout(1500)
    pg.click("#tab-stu")
    pg.wait_for_timeout(300)

    # 错误邀请码
    pg.fill("#sid", stu["student_id"])
    pg.fill("#invite", "INV-WRONG-000000")
    m = pb.mark()
    pg.click("#login-stu")
    pg.wait_for_timeout(1500)
    js, _, bad = pb.since(m)
    rec("登录页", "学生错误邀请码", "fail" if js else "ok",
        f"已拒绝({[b[:3] for b in bad][:1]})，toast: {pb.toast() or '（无）'}")

    for _ in range(3):
        if pg.locator("#sid").count() and pg.locator("#sid").is_visible():
            break
        try:
            pg.click("#tab-stu", timeout=2500)
        except Exception:
            pass
        pg.wait_for_timeout(400)
    pg.fill("#sid", stu["student_id"])
    pg.fill("#invite", stu["invite_code"])
    m = pb.mark()
    pg.click("#login-stu")
    pg.wait_for_timeout(3800)
    ok = pg.locator(".sidebar .nav-item").count() > 0
    rec("登录页", "学生正确登录", "ok" if ok else "fail",
        f"学号 {stu['student_id']} 已进入" if ok else f"未进入（toast={pb.toast()}）")
    if not ok:
        return

    # 顶栏控件
    m = pb.mark()
    pg.click("#reset-code", timeout=4000)
    pg.wait_for_timeout(700)
    if pb.modal():
        rec("学生端/顶栏", "设置邀请码", "ok", f"弹窗「{pb.modal_title()}」，{pb.modal_fields()} 个输入项")
        pb.close_modal()
    else:
        js, con, _ = pb.since(m)
        rec("学生端/顶栏", "设置邀请码", "fail" if (js or con) else "warn",
            (js or con)[0][:70] if (js or con) else "未弹出弹窗")

    # AI 对话页的 5 个模式（对话/编程/图片/视频/音频）——各自是独立界面
    pg.locator(".sidebar .nav-item[data-tab='chat']").first.click()
    wait_render_stable(pg, "#student-main")
    for mid, name in (("#mode-chat", "💬 对话"), ("#mode-code", "💻 编程"),
                      ("#mode-image", "🎨 图片"), ("#mode-video", "🎬 视频"),
                      ("#mode-audio", "🎵 音频")):
        if not pg.locator(mid).count():
            rec("学生端/chat", f"模式 {name}", "warn", "按钮不存在")
            continue
        m = pb.mark()
        try:
            pg.locator(mid).first.click(timeout=4000)
        except Exception as e:
            rec("学生端/chat", f"模式 {name}", "fail", str(e)[:70])
            continue
        rendered = wait_render_stable(pg, "#student-main")
        js, con, bad = pb.since(m)
        hard = [b for b in bad if b.startswith("5") or b.startswith("400")]
        if js or con or hard:
            rec("学生端/chat", f"切换模式 {name}", "fail", (js or con or hard)[0][:85])
        else:
            n_btn = pg.locator("#student-main button").count()
            n_in = pg.locator("#student-main input, #student-main select, #student-main textarea").count()
            rec("学生端/chat", f"切换模式 {name}", "ok",
                f"渲染 {rendered} 节点 / {n_btn} 按钮 / {n_in} 输入项")
        try:
            pg.screenshot(path=str(SHOTS / f"student_chat_{mid.strip('#')}.png"))
        except Exception:
            pass
        sweep_tab(pb, f"学生端/chat:{name}", "#student-main")

    # 其余标签页（网盘 / 作业 / Python 题库）
    for tid, txt in (("files", "☁️ 我的网盘"), ("assignments", "📋 我的作业"),
                     ("python-bank", "🧪 Python 题库")):
        m = pb.mark()
        try:
            pg.locator(f".sidebar .nav-item[data-tab='{tid}']").first.click(timeout=5000)
        except Exception as e:
            rec(f"学生端/{tid}", "切换标签页", "fail", str(e)[:80])
            continue
        rendered = wait_render_stable(pg, "#student-main")
        js, con, bad = pb.since(m)
        hard = [b for b in bad if b.startswith("5") or b.startswith("400")]
        if js or con or hard:
            rec(f"学生端/{tid}", f"切换到「{txt}」", "fail", (js or con or hard)[0][:85])
        else:
            n_btn = pg.locator("#student-main button").count()
            n_in = pg.locator("#student-main input, #student-main select, #student-main textarea").count()
            rec(f"学生端/{tid}", f"切换到「{txt}」", "ok",
                f"渲染 {rendered} 节点 / {n_btn} 按钮 / {n_in} 输入项")
        try:
            pg.screenshot(path=str(SHOTS / f"student_{tid}.png"))
        except Exception:
            pass
        sweep_tab(pb, f"学生端/{tid}", "#student-main")

    # 底栏：API Key 复制 / 使用说明
    for sel, name in (("#copy-key", "复制 API Key"), ("#how-use", "如何使用（说明弹窗）")):
        if not pg.locator(sel).count():
            continue
        m = pb.mark()
        try:
            pg.locator(sel).first.click(timeout=3000)
            pg.wait_for_timeout(600)
        except Exception as e:
            rec("学生端/底栏", name, "warn", str(e)[:60])
            continue
        js, con, _ = pb.since(m)
        if js or con:
            rec("学生端/底栏", name, "fail", (js or con)[0][:80])
        elif pb.modal():
            rec("学生端/底栏", name, "ok", f"弹窗「{pb.modal_title()}」")
            pb.close_modal()
        else:
            rec("学生端/底栏", name, "ok", f"toast: {pb.toast() or '（无）'}")

    # 学生端退出
    m = pb.mark()
    pg.click("#logout", timeout=4000)
    pg.wait_for_timeout(1000)
    if pb.modal():
        t = pb.modal_title()
        pg.locator("#m-ok").click(timeout=2000)
        pg.wait_for_timeout(1500)
        rec("学生端", "退出登录", "ok", f"确认弹窗「{t}」后退出")
    back = pg.locator("#tab-stu").count() > 0
    js, _, _ = pb.since(m)
    rec("学生端", "退出后回到登录页", "ok" if back and not js else "fail",
        "已回到登录页" if back else (js[0][:70] if js else "未回到登录页"))


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    with sync_playwright() as p:
        b = p.chromium.launch(channel="msedge", headless=True)
        ctx = b.new_context(viewport={"width": 1680, "height": 1050})
        pg = ctx.new_page()
        pb = Probe(pg)
        try:
            if which in ("admin", "all"):
                print("\n########## 教师端 ##########")
                admin_flow(pb)
            if which in ("student", "all"):
                print("\n########## 学生端 ##########")
                ctx.clear_cookies()
                # 清 localStorage 前必须先有同源文档（单独跑 student 时页面还是
                # about:blank，直接 evaluate 会 SecurityError）
                if not pg.url.startswith(BASE):
                    pg.goto(BASE, wait_until="domcontentloaded")
                    pg.wait_for_timeout(500)
                try:
                    pg.evaluate("() => { try { localStorage.clear(); } catch (e) {} }")
                except Exception:
                    pass
                student_flow(pb)
        finally:
            b.close()

    n = {k: sum(1 for r in results if r["status"] == k) for k in ("ok", "warn", "fail", "skip")}
    print("\n" + "=" * 70)
    print(f"逐控件交互验证：{n['ok']} PASS / {n['warn']} WARN / {n['fail']} FAIL / {n['skip']} SKIP"
          f"（共 {len(results)} 项）")
    for tag, title in (("fail", "失败明细"), ("warn", "需复核")):
        rows = [r for r in results if r["status"] == tag]
        if rows:
            print(f"\n{title}（{len(rows)}）：")
            for r in rows:
                print(f"  - {r['page']} :: {r['control']}  → {r['detail']}")
    (ROOT / "_ui_result.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print("=" * 70)
    return 1 if n["fail"] else 0


sys.exit(main())