"""终审十三批（最后一次全面审查）修复项回归测试。

覆盖（对应审查发现，均已在真实运行环境实测复现后修复）：
  P3×13  请求体字段类型防护——非字符串（脚本直调传 int/list/dict）时原
          .strip()/.lower()/len() 抛 AttributeError/TypeError → 500：
          · 学生登录（免鉴权入口，攻击面最大）student_id/invite_code
          · student_workspace：write/delete/rename(path+new_name)/
            move(path+dest_dir)/mkdir/pptist-save 共 7 字段
          · student_notebook：import 的 content/format
          · admin_workspace：teacher-mkdir/teacher-rename(path+new_name)/
            teacher-delete 共 4 字段
  测试脚本 ui_probe：新增 NEEDS_DATA 分类——「📢 发布」等按钮在无真实前置
          数据（作业无接收班级）时被后端业务校验 400 拦下是正确行为，
          此前被误判为 FAIL。

执行：cd backend && pytest tests/test_final_review13_fixes.py -q
"""
import inspect
import os
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parent.parent
PROJECT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

os.environ.setdefault("ENV", "development")

_failed = 0


def _check(name, ok, detail=""):
    global _failed
    label = "[PASS]" if ok else "[FAIL]"
    print(f"  {label} {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failed += 1
        if "pytest" in sys.modules:
            raise AssertionError(f"{name}: {detail or 'check failed'}")


def _src(rel):
    return (PROJECT / rel).read_text(encoding="utf-8")


def _no_comments(text, marker="#"):
    """词法感知的注释剥离（V5.3 迭代）：字符串内的 #（URL/颜色值）不截断。"""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith(marker):
            continue
        quote = None
        for i, ch in enumerate(line):
            if ch in ("'", '"', "`"):
                if quote is None:
                    quote = ch
                elif quote == ch:
                    quote = None
            if quote is None and ch == marker:
                line = line[:i]
                break
        out.append(line)
    return "\n".join(out)


# ── P3：请求体字段类型防护 ───────────────────────────────────────────────

def test_student_login_field_type_guard():
    """学生登录（免鉴权入口）：student_id/invite_code 非字符串 → 400。"""
    from routers import student_auth as sa
    body = _no_comments(inspect.getsource(sa.login))
    _check("login 对 student_id/invite_code 做 isinstance 校验",
           "isinstance(_sid_raw, str) or not isinstance(_inv_raw, str)" in body
           or "not isinstance(_sid_raw, str) or not isinstance(_inv_raw, str)" in body)
    _check("校验在 .strip() 之前（非字符串不进入 strip）",
           body.index("isinstance(_sid_raw, str)") < body.index("_sid_raw.strip()"))
    # 集成：真实 MongoDB + TestClient（不可用时跳过）
    try:
        from database import get_db
        db = get_db(); db.command("ping")
    except Exception as e:  # pragma: no cover - 环境相关
        print(f"  [SKIP] MongoDB 不可用，跳过集成验证：{type(e).__name__}")
        return
    from fastapi.testclient import TestClient
    from main import app
    with TestClient(app) as c:
        r = c.post("/student/login", json={"student_id": 123, "invite_code": "x"})
        _check("实测 {'student_id': 123} → 400（修复前 500）",
               r.status_code == 400, f"status={r.status_code}")
        r2 = c.post("/student/login", json={"student_id": "s", "invite_code": 123})
        _check("实测 {'invite_code': 123} → 400（修复前 500）",
               r2.status_code == 400, f"status={r2.status_code}")


def test_student_workspace_field_type_guards():
    """student_workspace：write/delete/rename/move/mkdir/pptist-save 类型防护。"""
    from routers import student_workspace as sw
    for fname in ("write_file", "delete_file", "rename_file", "move_file", "mkdir", "save_pptist_data"):
        fn = getattr(sw, fname, None)
        _check(f"{fname} 存在", fn is not None)
        if fn is None:
            continue
        body = _no_comments(inspect.getsource(fn))
        has_guard = ("isinstance(_path_raw, str)" in body
                     or "isinstance(_path_raw, str) or not isinstance(_name_raw, str)" in body
                     or "not isinstance(_path_raw, str) or not isinstance(_name_raw, str)" in body
                     or "not isinstance(_path_raw, str) or not isinstance(_dest_raw, str)" in body
                     or ("isinstance(_path_raw, str)" in body and "isinstance(_name_raw, str)" in body))
        _check(f"{fname} 对 path 等字段做类型防护", has_guard)
        _check(f"{fname} 校验在 .strip() 之前",
               body.find("isinstance(_path_raw, str)") < body.find("_path_raw.strip()"))


def test_student_notebook_import_type_guard():
    """notebook/import：content/format 非字符串 → 400。"""
    from routers import student_notebook as sn
    body = _no_comments(inspect.getsource(sn.notebook_import))
    _check("content/format 做 isinstance 校验",
           "not isinstance(content, str) or not isinstance(fmt_raw, str)" in body)
    _check("校验在 len(content) 之前（非字符串不进入长度判定）",
           body.index("isinstance(content, str)") < body.index("len(content)"))


def test_admin_workspace_teacher_field_type_guards():
    """admin_workspace：teacher-mkdir/rename/delete 类型防护。"""
    from routers import admin_workspace as aw
    for fname in ("teacher_mkdir", "teacher_rename", "teacher_delete_post"):
        fn = getattr(aw, fname, None)
        _check(f"{fname} 存在", fn is not None)
        if fn is None:
            continue
        body = _no_comments(inspect.getsource(fn))
        _check(f"{fname} 对 path 做 isinstance 校验",
               "isinstance(_path_raw, str)" in body)
        _check(f"{fname} 校验在 .strip() 之前",
               body.find("isinstance(_path_raw, str)") < body.find("_path_raw.strip()"))


def test_ui_probe_needs_data_classification():
    """ui_probe：发布/批改类按钮按「需真实前置数据」skip，不再被业务校验
    400 误判为 FAIL。"""
    src = _src("backend/tests/ui_probe.py")
    _check("定义 NEEDS_DATA 分类", "NEEDS_DATA = re.compile" in src)
    _check("分类包含 📢 发布", "📢?\\s*发布" in src or "发布" in src)
    _check("遍历分支对 NEEDS_DATA skip",
           "if NEEDS_DATA.match(label):" in src
           and "需真实业务前置数据" in src)


def _run_all():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    print(f"终审十三批修复回归测试（{len(fns)} 组）")
    for fn in fns:
        print(f"\n[{fn.__name__}]")
        try:
            fn()
        except AssertionError as e:
            print(f"  [FAIL] {e}")
    print(f"\n{'='*60}")
    print("全部通过" if _failed == 0 else f"失败 {_failed} 项")
    print("=" * 60)
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    sys.exit(_run_all())