"""终审二十批（新装环境预览空白实测事故）回归测试。

事故：V4.4.8 新装部署（192.168.0.9:8080）管理员端查看学生网盘，
md/txt/docx/xlsx 预览空白 + pptx 白屏。控制台两类报错：
  1) ReferenceError: fileSrc is not defined（app.js 网盘详情页 JitViewer 分支）
     —— 十九批删除 xls 死分支时误删了变量声明，而下方 createViewer 仍引用；
  2) CSP "connect-src 'self'" 拦截 blob: fetch —— PPTist 管理端 blob 预览、
     JitViewer blob 拉取均被 nginx 安全头拦截（CSP 规范中 'self' 不含 blob scheme）。

执行：cd backend && pytest tests/test_final_review20_hotfix.py -q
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


def test_no_dangling_filesrc_reference():
    """学生端仅有的两处 xls 分支（各自带 let 声明）之外，createViewer 不得
    引用未声明的 fileSrc；管理端网盘详情页必须内联 pv.url。
    （十九批曾删声明留引用，md/txt/docx/xlsx 预览全部空白——ReferenceError
    在 setTimeout 回调内抛出，node --check 与既有静态断言均无法发现，
    故此处锁定确切代码形态。）"""
    js = _read("frontend/app.js")
    n_uses = js.count("file: fileSrc")            # 学生端 xls 两处合法引用
    # 行首缩进 + let 开头的真实声明（注释中反引号包裹的提及不计）
    import re as _re
    n_decls = len(_re.findall(r"^\s*let fileSrc", js, _re.M))
    _check("fileSrc 声明/引用配对（学生端两处 xls 分支）",
           n_uses == 2 and n_decls == 2,
           f"声明 {n_decls} / 引用 {n_uses}")
    anchor = "终审二十批（P0）修复"
    idx = js.find(anchor)
    _check("管理端详情页修复标记存在", idx > 0)
    seg = js[idx:idx + 600]
    _check("网盘详情页 createViewer 内联 pv.url",
           idx > 0 and "file: pv.url, filename" in seg
           and "file: fileSrc" not in seg)
    assert _failed == 0


def test_csp_connect_src_allows_blob():
    """四份 nginx 模板的所有 CSP 指令必须放行 data:/blob: 连接——PPTist 管理
    端 blob 预览与 JitViewer blob 拉取依赖 fetch blob: URL，CSP 规范中
    'self' 不覆盖 blob scheme，实测拦截报
    'Connecting to blob:... violates ... connect-src self'。"""
    for conf in ("nginx.conf", "nginx.https.conf",
                 "docs/AI-Teaching-Platform-nossl.conf",
                 "docs/AI-Teaching-Platform-ssl.conf"):
        src = _read(conf)
        n_new = src.count("connect-src 'self' data: blob:;")
        n_old = src.count("connect-src 'self';")
        _check(f"{conf} connect-src 全部含 data:/blob:（新 {n_new} / 旧残留 {n_old}）",
               n_new >= 5 and n_old == 0)
    assert _failed == 0