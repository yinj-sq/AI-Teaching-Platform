"""Notebook 多格式导入/导出测试。"""
import importlib.util
import sys
import types
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
ROUTER_PATH = BACKEND / "routers" / "student_notebook.py"
_MISSING = object()


def _load_student_notebook_module():
    """加载待测模块，并避免 fake auth/utils_sandbox 泄漏到其他测试。"""
    old_auth = sys.modules.get("auth", _MISSING)
    old_sandbox = sys.modules.get("utils_sandbox", _MISSING)

    fake_auth = types.ModuleType("auth")
    fake_auth.get_current_student = lambda: None
    fake_sb = types.ModuleType("utils_sandbox")

    def _fake_run(*a, **k):
        return {"stdout": "", "stderr": "", "returncode": 0, "timed_out": False}

    # V4.4.6：路由统一走 run_code_isolated 入口，fake 需同时提供
    fake_sb.run_code_sandbox = _fake_run
    fake_sb.run_code_isolated = _fake_run

    try:
        sys.modules["auth"] = fake_auth
        sys.modules["utils_sandbox"] = fake_sb
        spec = importlib.util.spec_from_file_location("student_notebook_under_test", ROUTER_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if old_auth is _MISSING:
            sys.modules.pop("auth", None)
        else:
            sys.modules["auth"] = old_auth
        if old_sandbox is _MISSING:
            sys.modules.pop("utils_sandbox", None)
        else:
            sys.modules["utils_sandbox"] = old_sandbox


mod = _load_student_notebook_module()


def test_ext_from_format_whitelist():
    assert mod._ext_from_format("ipynb") == "ipynb"
    assert mod._ext_from_format("py") == "py"
    assert mod._ext_from_format("PY") == "py"
    assert mod._ext_from_format(".pyw") == "pyw"
    assert mod._ext_from_format("pyi") == "pyi"
    assert mod._ext_from_format("") == "ipynb"
    assert mod._ext_from_format(None) == "ipynb"


def test_ext_from_format_rejects_unsupported():
    try:
        mod._ext_from_format("exe")
    except Exception as e:
        detail = getattr(e, "detail", str(e))
        assert "不支持" in str(detail)
    else:
        raise AssertionError("应抛异常")


def _sample_cells():
    return [
        {"cell_type": "code", "source": "x = 1\nprint(x)"},
        {"cell_type": "markdown", "source": "# 标题\n这是说明"},
        {"cell_type": "code", "source": "x + 1"},
    ]


def test_cells_to_py_serialization():
    py_out = mod._cells_to_py(_sample_cells(), include_cell_marker=True)
    assert "# %% [cell 1] code" in py_out
    assert "In[1]" in py_out
    assert "In[2]" in py_out
    assert "# # 标题" in py_out and "# 这是说明" in py_out
    assert "x = 1" in py_out and "print(x)" in py_out
    assert "# Exported from AI Teaching Platform" in py_out
    assert "# -*- coding: utf-8 -*-" in py_out


def test_cells_to_pyi_stub_export():
    pyi_out = mod._cells_to_py(_sample_cells(), include_cell_marker=False)
    assert "# %%" not in pyi_out
    assert "In[" not in pyi_out
    assert "# ---- Cell 1 (code) ----" in pyi_out
    assert "Stub-only export" in pyi_out


def test_py_to_cells_with_markers():
    py_src = """# -*- coding: utf-8 -*-
# Exported from somewhere
import os

# %% [cell 1] code
# In[1]
x = 1
print(x)

# %% [cell 2] markdown
# In[2]
# 标题
# 正文

# %% [cell 3] code
# In[3]
y = 2
"""
    cells = mod._py_to_cells(py_src)
    assert len(cells) == 3
    assert cells[0]["cell_type"] == "code"
    assert "x = 1" in cells[0]["source"] and "print(x)" in cells[0]["source"]
    assert cells[1]["cell_type"] == "markdown"
    assert cells[2]["cell_type"] == "code"


def test_py_to_cells_boundaries():
    assert len(mod._py_to_cells("")) == 1
    plain = mod._py_to_cells("print('hi')\n")
    assert len(plain) == 1 and plain[0]["cell_type"] == "code"
    assert len(mod._py_to_cells("# %%\nprint(1)\n")) >= 1
    assert mod._cells_to_py([], include_cell_marker=True) is not None


def test_detect_import_format():
    assert mod._detect_import_format('{"cells": []}') == "ipynb"
    assert mod._detect_import_format("[1,2,3]") == "ipynb"
    assert mod._detect_import_format("# %% [cell 1]\nprint(1)\n") == "py"
    assert mod._detect_import_format("import os\n# %%\nprint(1)\n") == "py"
    assert mod._detect_import_format("print('hi')\n") == "py"


def test_cells_to_py_roundtrip():
    sample_cells = _sample_cells()
    roundtrip = mod._py_to_cells(mod._cells_to_py(sample_cells, include_cell_marker=True))
    assert len(roundtrip) == len(sample_cells)
    assert roundtrip[0]["cell_type"] == sample_cells[0]["cell_type"]
    assert "x = 1" in roundtrip[0]["source"]
    assert roundtrip[1]["cell_type"] == "markdown"


def run_checks() -> int:
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  [PASS] {name}")
            except Exception as e:
                failures += 1
                print(f"  [FAIL] {name}: {e}")
    return failures


if __name__ == "__main__":
    sys.exit(0 if run_checks() == 0 else 1)
