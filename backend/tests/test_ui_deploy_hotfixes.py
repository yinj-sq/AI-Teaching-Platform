"""学生端/部署前端缺陷修复回归测试（本批三项）。

覆盖：
- P1 学生端流式排队：handleStreamPayload 闭包访问的 lastQueuePos 原声明在
  try 块内（内层作用域），排队分支（obj.type==='queue' 且 position>0）抛
  ReferenceError: lastQueuePos is not defined——大批量学生同时对话排队时
  学生端流式中断；上移到 sendChat 函数作用域顶层。
- P1 学生端布局：#student-main 内联样式仅 flex:1; min-height:0，内容溢出
  直接撑高文档（55 张作业卡片 → body.scrollHeight≈5000px），滚动后
  status-bar（我的 API Key）位移到视口中部；补 overflow:auto 后内容在
  #student-main 内滚动，status-bar 恒在视口底部（与教师端 .content 口径一致）。
- P1 部署后新功能不可见：app.js 版本戳自 20260819d 未随版本更新递增
  （index.html 注释明确约定"app.js 有更新时递增版本戳"），安装到其他设备
  后浏览器命中旧 ?v= 缓存 → 批量发布/清除提交/分页均不可见；递增到
  20260831（与本次修复同日）。

执行：cd backend && python -m pytest tests/test_ui_deploy_hotfixes.py -q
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
    print(f"  {label} {name}{(' — ' + detail) if detail and not ok else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _js():
    return (PROJECT / "frontend" / "app.js").read_text(encoding="utf-8")


def _html():
    return (PROJECT / "frontend" / "index.html").read_text(encoding="utf-8")


def test_lastqueuepos_scope():
    """lastQueuePos 必须声明在 handleStreamPayload 闭包定义之前（函数顶层作用域），
    且全文件仅一处声明（原 try 块内重复声明已删除）。"""
    src = _js()
    decl = "let lastQueuePos = -1;"
    _check("lastQueuePos 全文件仅声明一次", src.count(decl) == 1,
           f"count={src.count(decl)}")
    _check("声明先于闭包定义（闭包可见）",
           src.index(decl) < src.index("const handleStreamPayload"))
    _check("读变量处（obj.position !== lastQueuePos）仍在排队分支",
           "obj.position !== lastQueuePos" in src
           and 'obj.type === \'queue\'' in src)
    _check("try 块内残留声明已删除",
           src.count("\n    let lastQueuePos = -1;\n") == 0)
    # 语法级：node --check 通过（node 缺失时跳过）
    import shutil
    if shutil.which("node"):
        import subprocess
        r = subprocess.run(["node", "--check", str(PROJECT / "frontend" / "app.js")],
                           capture_output=True, text=True)
        _check("node --check 通过", r.returncode == 0, r.stderr[:200])


def test_student_main_scroll_container():
    """#student-main 必须为滚动容器（overflow:auto）——内容不再撑高文档，
    status-bar 恒在视口底部。"""
    src = _js()
    _check("#student-main 含 overflow:auto",
           'id="student-main" style="flex:1; min-height:0; overflow:auto;"' in src,
           "")
    _check("仍保留 min-height:0（flex 压缩）", "min-height:0" in src)


def test_appjs_version_stamp_bumped():
    """index.html 中 app.js 版本戳必须随本次更新递增（≠ 旧值 20260819d/20260831）。"""
    html = _html()
    # V5.3 补：静态资源戳统一升级为 20261018（app.js/style.css/lib 全量同步）
    _check("app.js 版本戳已更新为 20261018",
           "app.js?v=20261018f" in html)
    _check("旧版本戳不再出现（20260819d/20260831/20260901/20260926/20261005/20261016 均已淘汰）",
           "app.js?v=20260819d" not in html and "app.js?v=20260831" not in html
           and "app.js?v=20260901" not in html and "app.js?v=20260926" not in html
           and "app.js?v=20261005" not in html and "app.js?v=20261016" not in html)
    _check("全部静态资源戳与本批同一版本戳（同批递增契约，防漏升）",
           "style.css?v=20261018f" in html)


def test_new_features_present_in_frontend():
    """上批三大功能必须仍存在于当前前端源码（与批发布回归测试同款守护：
    防止打包/合并丢失时的静默回归）。"""
    src = _js()
    for marker in ("batch-pub-assign", "clear-sub-assign", "assign-pager",
                   "/admin/assignments/batch-publish",
                   "/admin/assignments/submissions/clear-batch",
                   "const PAGE_SIZE = 20;"):
        _check(f"前端含 {marker[:40]}", marker in src, "")


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"学生端/部署前端缺陷修复回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())
