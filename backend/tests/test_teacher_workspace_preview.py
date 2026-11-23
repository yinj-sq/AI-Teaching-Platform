"""管理端网盘预览接入 JitViewer/PPTist 回归测试。

背景：管理端查看网盘内容（学生网盘详情、教师资源库、作业附件）此前
缺少 JitViewer/PPTist 调用：
  1. 管理端从未按需加载 JitViewer SDK（仅学生端调用 loadJitViewer），
     window.JitViewer 恒为 undefined → pdf/docx 等全部降级为下载；
  2. 教师资源库文件行点击无任何预览/下载行为；
  3. 管理端作业附件 .pptx 不识别（window.open 下载）。

本测试覆盖：
  P1  后端新增 GET /admin/workspace/teacher-raw（教师资源库文件内容，
       前端 fetch 为 Blob 供 JitViewer/PPTist/原生/文本预览与下载）
  P2  学生网盘详情页 / 管理端附件预览在检查 window.JitViewer 前先按需
       加载 SDK（loadJitViewer 幂等）
  P2  教师资源库文件行点击接入预览（openTfOverlay + teacher-raw）与
       行内下载按钮

执行：cd backend && pytest tests/test_teacher_workspace_preview.py -q
"""
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _read(rel):
    return (PROJECT / rel).read_text(encoding="utf-8")


# ── 后端：GET /admin/workspace/teacher-raw ──────────────────────────────

def _make_client(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import admin_workspace

    monkeypatch.setattr(admin_workspace, "TEACHER_DIR", tmp_path)

    app = FastAPI()
    app.include_router(admin_workspace.router)

    def _fake_admin():
        return {}

    app.dependency_overrides[admin_workspace.get_current_admin] = _fake_admin
    return TestClient(app)


def test_teacher_raw_returns_file(monkeypatch, tmp_path):
    """P1：teacher-raw 返回文件内容（预览/下载数据源），路径穿越/未存在被拒。"""
    client = _make_client(monkeypatch, tmp_path)
    (tmp_path / "课件.pdf").write_bytes(b"%PDF-1.4 fake for test")

    r = client.get("/admin/workspace/teacher-raw", params={"path": "课件.pdf"})
    _check("teacher-raw 返回 200", r.status_code == 200, f"实际 {r.status_code}")
    _check("teacher-raw 内容一致", r.content == b"%PDF-1.4 fake for test")
    # 与学生 raw 一致的有意行为：不带 Content-Disposition（否则 JitViewer
    # fetchWithProxy 无法正确检测文件格式），仅附安全头防 MIME 嗅探
    _check("teacher-raw 缺省绝不强制下载", "content-disposition" not in r.headers,
           str(dict(r.headers)))
    ct = r.headers.get("x-content-type-options", "")
    _check("teacher-raw 附 nosniff 安全头", ct == "nosniff", ct)

    r403 = client.get("/admin/workspace/teacher-raw", params={"path": "../secret.txt"})
    _check("teacher-raw 路径穿越 403", r403.status_code == 403, f"实际 {r403.status_code}")

    r404 = client.get("/admin/workspace/teacher-raw", params={"path": "不存在.pdf"})
    _check("teacher-raw 未存在 404", r404.status_code == 404, f"实际 {r404.status_code}")


def test_teacher_raw_requires_admin(monkeypatch, tmp_path):
    """P1：未认证访问 teacher-raw 被拒（前端下载/预览均带 Authorization）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import admin_workspace

    monkeypatch.setattr(admin_workspace, "TEACHER_DIR", tmp_path)
    app = FastAPI()
    app.include_router(admin_workspace.router)
    r = TestClient(app).get("/admin/workspace/teacher-raw", params={"path": "a.pdf"})
    _check("teacher-raw 未认证 401", r.status_code in (401, 403), f"实际 {r.status_code}")


# ── 前端：JitViewer / PPTist 调用点静态断言 ───────────────────────────────

def test_frontend_management_preview_calls():
    """P2：管理端三处预览入口均已接通 JitViewer/PPTist。

    断言依据（均为新增改动）：
      a. 检查 window.JitViewer 前先 await loadJitViewer()（管理端页面未预载 SDK）——
         学生网盘详情页（row.onclick）与管理端附件预览（att-preview）各一处；
      b. 教师资源库文件行点击接入 openTfOverlay 预览 + teacher-raw 数据源 +
         行内下载按钮；
      c. 管理端附件预览 .pptx 走 PPTist iframe 分支。
    """
    js = _read("frontend/app.js")

    ok = js.count("if (jitExts.includes(ext)) await loadJitViewer();") >= 2
    _check("管理端两处预览前按需加载 JitViewer SDK", ok,
           f"出现 {js.count('if (jitExts.includes(ext)) await loadJitViewer();')} 处")

    ok = js.count("teacher-raw?path=") >= 2 and "/admin/workspace/teacher-raw?" in js
    _check("教师资源库预览/下载使用 teacher-raw 数据源", ok)

    ok = "openTfOverlay" in js and "[data-dl]" in js
    _check("教师资源库接入 openTfOverlay 预览与行内下载按钮", ok)

    # 教师资源库 .pptx → PPTist（iframe postMessage loadPPTX）
    ok = "pptist-tf-" in js and "loadPPTX" in js
    _check("教师资源库 .pptx 走 PPTist 预览", ok)

    # 管理端附件预览 .pptx → PPTist 分支
    ok = "pptist-att-" in js
    _check("管理端附件预览 .pptx 走 PPTist 预览", ok)
    assert _failed == 0


# ── 终审十八批 P1：cross_worker 缓存"写入即蒸发"行为修复 ─────────────────

def test_cross_worker_cache_hit_after_set(monkeypatch):
    """多 worker 部署且 cache_versions 有历史失效记录时，set 后的首次
    get 必须命中——原实现首次观察按 old=0 比较，历史 max_ver>0 一律判
    stale（写入即蒸发）。基线建立后的更高版本仍须正确判失效。"""
    import cache as _cache_mod
    from cache import TTLCache

    monkeypatch.setattr(_cache_mod, "_multi_worker_deployed", lambda: True)

    class _FakeColl:
        def __init__(self, versions):
            self._versions = versions

        def find(self, *a, **k):
            return [{"cache_name": f"class:{i}", "version": v}
                    for i, v in enumerate(self._versions)]

        def update_one(self, *a, **k):
            self._versions.append(self._versions[-1] + 1 if self._versions else 1)

    class _FakeDb:
        def __init__(self):
            self.coll = _FakeColl([3])

        def __getitem__(self, name):
            assert name == "cache_versions"
            return self.coll

    fake = _FakeDb()
    import database as _database
    monkeypatch.setattr(_database, "get_db", lambda: fake)

    c = TTLCache(ttl=60, name="class", cross_worker=True)
    c.set("k1", {"v": 1})
    got = c.get("k1")
    _check("多 worker + 历史失效记录下 set 后 get 命中", got == {"v": 1}, repr(got))

    # 其他 worker bump 版本（3→4）后本地必须失效。
    # 注意：不能 clear() 版本缓存——那会丢基线触发"首次观察"路径（与生产
    # 不符）；应把时间戳置 0 使 3s 查询缓存过期，保留 ver 基线强制重查。
    fake.coll._versions = [4]
    c._cw_versions["k1"]["ts"] = 0
    got2 = c.get("k1")
    _check("基线后更高版本仍正确判定失效", got2 is None, repr(got2))
    assert _failed == 0