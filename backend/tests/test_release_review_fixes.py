"""上线前全面审查（终审四批）修复项回归测试。

覆盖：
  P1-2 upstream_timeout 上限 1800 → 900（与 gunicorn/nginx 超时对齐）
  P1-3 gunicorn max_requests：COLLAB_MODE=single 禁用（协作房间不被周期重启清空）
  P1-4 MONGO_ROOT_PASSWORD 模板占位符/弱密码拒绝启动
  P2-1 pptist-save 配额与开关收敛（原文件存在 / 配额 / 上传开关 / data 类型）
  P2-2 空提交自动 0 分不覆盖有效人工批改（has_valid_human 对齐）
  P3-2 /raw 大文本预览截断（8MB 上限，下载走流式）
  P3-4 notebook 导入 source 类型保护（null/数字/list 不 500）
"""
import importlib
import json
import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# 抑制 config 启动时的 .env 副作用
os.environ.setdefault("ENV", "development")


# ── P1-2：upstream_timeout 上限与 gunicorn/nginx 对齐 ───────────────────

def test_upstream_timeout_schema_upper_bound_900():
    """P1-2：upstream_timeout 合法上限 900s——超过 900（gunicorn 封顶）拒绝。"""
    from pydantic import ValidationError
    from schemas import AdminConfig

    ok = AdminConfig(upstream_timeout=900)
    assert ok.upstream_timeout == 900
    with pytest.raises(ValidationError):
        AdminConfig(upstream_timeout=901)
    with pytest.raises(ValidationError):
        AdminConfig(upstream_timeout=1800)


# ── P1-3：gunicorn max_requests 按协作模式区分 ──────────────────────────

def test_gunicorn_max_requests_single_disabled(monkeypatch):
    """P1-3：COLLAB_MODE=single 时 max_requests=0（禁用）——协作房间/流式响应
    不被 5000 请求后的强制重启清空。"""
    monkeypatch.setenv("COLLAB_MODE", "single")
    import gunicorn_conf
    importlib.reload(gunicorn_conf)
    assert gunicorn_conf.max_requests == 0
    assert gunicorn_conf.max_requests_jitter == 0


def test_gunicorn_max_requests_multi_kept(monkeypatch):
    """P1-3：COLLAB_MODE=multi 时保留 5000+jitter（多 worker 协作在 Redis，
    worker 重启仅影响进行中请求，5000 仍作内存泄漏兜底）。"""
    monkeypatch.setenv("COLLAB_MODE", "multi")
    import gunicorn_conf
    importlib.reload(gunicorn_conf)
    assert gunicorn_conf.max_requests == 5000
    assert gunicorn_conf.max_requests_jitter == 500
    monkeypatch.setenv("COLLAB_MODE", "single")
    importlib.reload(gunicorn_conf)  # 还原，避免影响其他用例


# ── P1-4：MONGO_ROOT_PASSWORD 启动强校验 ────────────────────────────────

def test_mongo_password_placeholder_rejected(monkeypatch):
    """P1-4：MONGO_ROOT_PASSWORD 为 .env.example 模板值（change-this-*）时
    _enforce_security 拒绝启动（此前 compose 的 :? 校验只查"已设置"）。"""
    from config import _enforce_security, Settings
    monkeypatch.setenv("SECRET_KEY", "t" * 40)
    monkeypatch.setenv("ADMIN_PASSWORD", "StrongPass123!")
    monkeypatch.setenv("MASTER_API_KEY", "sk-test-1234567890")
    monkeypatch.setenv("MONGO_ROOT_PASSWORD", "change-this-mongo-root-password")
    with pytest.raises(RuntimeError) as ei:
        _enforce_security(Settings())
    assert "MONGO_ROOT_PASSWORD" in str(ei.value)


def test_mongo_password_short_rejected(monkeypatch):
    """P1-4：MONGO_ROOT_PASSWORD 长度 < 12 拒绝启动。"""
    from config import _enforce_security, Settings
    monkeypatch.setenv("SECRET_KEY", "t" * 40)
    monkeypatch.setenv("ADMIN_PASSWORD", "StrongPass123!")
    monkeypatch.setenv("MASTER_API_KEY", "sk-test-1234567890")
    monkeypatch.setenv("MONGO_ROOT_PASSWORD", "short1")
    with pytest.raises(RuntimeError) as ei:
        _enforce_security(Settings())
    assert "MONGO_ROOT_PASSWORD" in str(ei.value)


def test_mongo_password_strong_accepted(monkeypatch):
    """P1-4：强密码（≥12 且非模板）通过校验；未设置该变量（裸机场景）不强制。"""
    from config import _enforce_security, Settings
    monkeypatch.setenv("SECRET_KEY", "t" * 40)
    monkeypatch.setenv("ADMIN_PASSWORD", "StrongPass123!")
    monkeypatch.setenv("MASTER_API_KEY", "sk-test-1234567890")
    monkeypatch.setenv("MONGO_ROOT_PASSWORD", "mQ9xV2!kL7pR4sW8")
    _enforce_security(Settings())  # 不应抛
    monkeypatch.delenv("MONGO_ROOT_PASSWORD", raising=False)
    _enforce_security(Settings())  # 裸机场景不强制，也不应抛


# ── P2-1：pptist-save 配额与开关收敛 ────────────────────────────────────

def _pptist_env(monkeypatch, tmp_path):
    """构造 pptist-save 测试环境：BASE 指向 tmp、学生目录 + 原文件。"""
    from routers import student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path)
    monkeypatch.setattr(sw, "_require_workspace_enabled", lambda sid: None)
    stu_dir = tmp_path / "stu1"
    stu_dir.mkdir(parents=True, exist_ok=True)
    (stu_dir / "slide.pptx").write_bytes(b"PPTX")
    return sw


def test_pptist_save_rejects_missing_original(monkeypatch, tmp_path):
    """P2-1：原文件不存在（任意 path）→ 404——此前可对任意 path 循环写
    ≤10MB 隐藏文件无限占盘。"""
    sw = _pptist_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda sid: True)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        sw.save_pptist_data({"path": "no_such.pptx", "data": {"k": "v"}}, {"id": "stu1"})
    assert ei.value.status_code == 404


def test_pptist_save_rejects_non_dict_data(monkeypatch, tmp_path):
    """P2-1/P3：data 为 list/str → 400（原抛 TypeError → 500）。"""
    sw = _pptist_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda sid: True)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        sw.save_pptist_data({"path": "slide.pptx", "data": ["a", "b"]}, {"id": "stu1"})
    assert ei.value.status_code == 400


def test_pptist_save_respects_upload_switch(monkeypatch, tmp_path):
    """P2-1：上传开关关闭时保存被拒（403）——原仅检查网盘总开关。"""
    sw = _pptist_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda sid: False)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        sw.save_pptist_data({"path": "slide.pptx", "data": {"k": "v"}}, {"id": "stu1"})
    assert ei.value.status_code == 403


def test_pptist_save_enforces_quota(monkeypatch, tmp_path):
    """P2-1：写入计入配额——配额极小（1KB）时保存 400，且不落盘。"""
    sw = _pptist_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda sid: True)
    monkeypatch.setattr(sw, "_get_quota_mb", lambda sid: 0.001)  # ~1KB
    from fastapi import HTTPException
    big_data = {"k": "x" * 5000}
    with pytest.raises(HTTPException) as ei:
        sw.save_pptist_data({"path": "slide.pptx", "data": big_data}, {"id": "stu1"})
    assert ei.value.status_code == 400
    assert not (tmp_path / "stu1" / "slide.pptx.pptist.json").exists()


def test_pptist_save_normal_flow_writes(monkeypatch, tmp_path):
    """P2-1：正常路径（原文件存在、开关开、配额足）保存成功并写文件。"""
    sw = _pptist_env(monkeypatch, tmp_path)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda sid: True)
    monkeypatch.setattr(sw, "_get_quota_mb", lambda sid: 100)
    r = sw.save_pptist_data({"path": "slide.pptx", "data": {"k": "v"}}, {"id": "stu1"})
    assert r.get("ok")
    saved = json.loads((tmp_path / "stu1" / "slide.pptx.pptist.json").read_text(encoding="utf-8"))
    assert saved.get("_v") == sw.PPTIST_DATA_VERSION
    assert saved.get("k") == "v"


# ── P2-2：空提交自动 0 分不覆盖有效人工批改 ─────────────────────────────

def test_empty_submission_keeps_human_grading(monkeypatch):
    """P2-2：教师已人工批改的空提交（有效人工批改未 superseded），AI 空提交
    路径只写 ai_* 字段——score/comment/graded_by 不再被 0 分覆盖。"""
    from routers import admin_assignments_grading as g
    monkeypatch.setattr(g, "_get_student_code", lambda sub: "   \n  # 仅注释\n")

    writes = []

    class FakeGradings:
        def find_one(self, q):
            return {"graded_by": "admin", "superseded": None}  # 有效人工批改

        def update_one(self, q, upd, upsert=False):
            writes.append(upd)

    class FakeSubs:
        def find_one(self, q):
            return {"submit_count": 1}  # 快照一致 → _unchanged() 放行

        def update_one(self, q, upd):
            pass

    class FakeDb:
        def __getitem__(self, name):
            if name == "gradings":
                return FakeGradings()
            if name == "submissions":
                return FakeSubs()
            raise KeyError(name)

    sub = {"_id": "507f1f77bcf86cd799439011", "student_id": "stu1"}
    assignment = {"assignment_type": "programming", "_id": "507f1f77bcf86cd799439022"}

    r = g._ai_do_grade(sub, assignment, FakeDb(), expected_submit_count=1)
    assert r.get("ok")
    set_op = writes[0]["$set"]
    assert "score" not in set_op, "空提交分支不得覆盖人工 score"
    assert "comment" not in set_op, "空提交分支不得覆盖人工 comment"
    assert "graded_by" not in set_op, "空提交分支不得覆盖人工 graded_by"
    assert set_op["ai_score"] == 0, "ai_* 字段应照常写入"
    assert set_op.get("is_ai_assisted") is True


# ── P2-3：Redis 依赖校验语义（multi + 关闭 Redis 允许启动）─────────────

def test_redis_check_multi_without_redis_allowed(monkeypatch):
    """P2-3：COLLAB_MODE=multi + REDIS_ENABLED=0 且协作已关闭 → 允许启动。

    multi 本身就是"关闭协作后提升吞吐"的正常配置，此场景无协作房间需要跨
    worker 同步，不得因缺少 Redis 阻断启动。
    """
    import main
    from config import settings
    monkeypatch.setattr(settings, "REDIS_ENABLED", 0, raising=False)
    monkeypatch.setattr(settings, "COLLAB_MODE", "multi", raising=False)

    class FakeCfg:
        def find_one(self, q):
            return {"_id": "collab_settings", "enabled": False}  # 协作已关闭

    class FakeDb:
        def __getitem__(self, name):
            return FakeCfg()

    monkeypatch.setattr("database.get_db", lambda: FakeDb())
    main._check_redis_requirements()  # 不应抛


def test_redis_check_multi_collab_on_warns_not_blocks(monkeypatch, capsys):
    """P2-3：multi + Redis 关闭但协作仍开启 → 告警但不阻断（开关在 DB 中，
    阻断启动会让管理员无法进后台关闭协作，形成死锁）。"""
    import main
    from config import settings
    monkeypatch.setattr(settings, "REDIS_ENABLED", 0, raising=False)
    monkeypatch.setattr(settings, "COLLAB_MODE", "multi", raising=False)

    class FakeCfg:
        def find_one(self, q):
            return {"_id": "collab_settings", "enabled": True}  # 协作开启

    class FakeDb:
        def __getitem__(self, name):
            return FakeCfg()

    monkeypatch.setattr("database.get_db", lambda: FakeDb())
    main._check_redis_requirements()  # 不应抛
    out = capsys.readouterr().out
    assert "COLLAB_MODE=multi" in out and "REDIS_ENABLED=0" in out


def test_redis_check_single_mode_noop(monkeypatch):
    """P2-3：COLLAB_MODE=single + Redis 关闭 → 直接放行（不查 DB）。"""
    import main
    from config import settings
    monkeypatch.setattr(settings, "REDIS_ENABLED", 0, raising=False)
    monkeypatch.setattr(settings, "COLLAB_MODE", "single", raising=False)

    def _boom():
        raise AssertionError("single 模式不应查询 DB")

    monkeypatch.setattr("database.get_db", _boom)
    main._check_redis_requirements()  # 不应抛


def test_redis_check_enabled_but_unreachable_fails(monkeypatch):
    """P2-3：REDIS_ENABLED=1 但 Redis 不可达 → 拒绝启动（.env 可直接修正，无死锁）。"""
    import main
    from config import settings
    monkeypatch.setattr(settings, "REDIS_ENABLED", 1, raising=False)
    monkeypatch.setattr("collab_hub._is_redis_available", lambda: False)
    with pytest.raises(RuntimeError) as ei:
        main._check_redis_requirements()
    assert "REDIS_ENABLED=1" in str(ei.value)


def test_redis_check_enabled_and_reachable_ok(monkeypatch):
    """P2-3：REDIS_ENABLED=1 且可达 → 放行（防回归：此前误用不存在的
    cache.get_llm_cache，会使 REDIS_ENABLED=1 的部署恒启动失败）。"""
    import main
    from config import settings
    monkeypatch.setattr(settings, "REDIS_ENABLED", 1, raising=False)
    monkeypatch.setattr("collab_hub._is_redis_available", lambda: True)
    main._check_redis_requirements()  # 不应抛


def test_empty_submission_overwrite_human_allowed(monkeypatch):
    """P2-2：批量任务 overwrite_human=True 时空提交仍覆盖人工成绩（与主路径语义一致）。"""
    from routers import admin_assignments_grading as g
    monkeypatch.setattr(g, "_get_student_code", lambda sub: "")

    writes = []

    class FakeGradings:
        def find_one(self, q):
            return {"graded_by": "admin", "superseded": None}

        def update_one(self, q, upd, upsert=False):
            writes.append(upd)

    class FakeSubs:
        def find_one(self, q):
            return {"submit_count": 1}

        def update_one(self, q, upd):
            pass

    class FakeDb:
        def __getitem__(self, name):
            if name == "gradings":
                return FakeGradings()
            if name == "submissions":
                return FakeSubs()
            raise KeyError(name)

    sub = {"_id": "507f1f77bcf86cd799439051", "student_id": "stu3"}
    assignment = {"assignment_type": "programming", "_id": "507f1f77bcf86cd799439062"}

    r = g._ai_do_grade(sub, assignment, FakeDb(), expected_submit_count=1,
                       overwrite_human=True)
    assert r.get("ok")
    set_op = writes[0]["$set"]
    assert set_op["score"] == 0, "overwrite_human=True 时应覆盖人工 score"
    assert set_op["graded_by"] == "ai"


def test_empty_submission_no_human_grading_writes_zero(monkeypatch):
    """P2-2：无人工批改时空提交路径保持原行为——写 score:0 / graded_by:ai。"""
    from routers import admin_assignments_grading as g
    monkeypatch.setattr(g, "_get_student_code", lambda sub: "")

    writes = []

    class FakeGradings:
        def find_one(self, q):
            return None  # 无既有批改

        def update_one(self, q, upd, upsert=False):
            writes.append(upd)

    class FakeSubs:
        def find_one(self, q):
            return {"submit_count": 1}

        def update_one(self, q, upd):
            pass

    class FakeDb:
        def __getitem__(self, name):
            if name == "gradings":
                return FakeGradings()
            if name == "submissions":
                return FakeSubs()
            raise KeyError(name)

    sub = {"_id": "507f1f77bcf86cd799439031", "student_id": "stu2"}
    assignment = {"assignment_type": "programming", "_id": "507f1f77bcf86cd799439042"}

    r = g._ai_do_grade(sub, assignment, FakeDb(), expected_submit_count=1)
    assert r.get("ok")
    set_op = writes[0]["$set"]
    assert set_op["score"] == 0
    assert set_op["graded_by"] == "ai"
    assert set_op["is_excellent"] is False


# ── P3-2：/raw 大文本预览截断 ───────────────────────────────────────────

def test_raw_large_text_preview_truncated(monkeypatch, tmp_path):
    """P3-2：>8MB 文本文件 inline 预览只读前 8MB 并追加截断提示（原全量读入）。"""
    from routers import student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path)
    stu_dir = tmp_path / "stu3"
    stu_dir.mkdir(parents=True)
    big = stu_dir / "big.txt"
    big.write_bytes(b"a" * (9 * 1024 * 1024))  # 9MB

    token = sw._make_raw_token("stu3", "big.txt")
    resp = sw.raw_file(token=token, fp="big.txt", dl=False)
    assert resp.status_code == 200
    body = resp.body if hasattr(resp, "body") else resp.content
    assert len(body) < 9 * 1024 * 1024, "大文本预览必须截断"
    assert "仅预览前 8MB" in body.decode("utf-8", errors="ignore")


def test_raw_large_text_download_streams(monkeypatch, tmp_path):
    """P3-2：>8MB 文本文件下载（dl=True）走 FileResponse 流式，不截断。"""
    from routers import student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path)
    stu_dir = tmp_path / "stu4"
    stu_dir.mkdir(parents=True)
    big = stu_dir / "big.log"
    big.write_bytes(b"log line\n" * 1300000)  # ~11.7MB > 8MB 阈值

    token = sw._make_raw_token("stu4", "big.log")
    resp = sw.raw_file(token=token, fp="big.log", dl=True)
    from fastapi.responses import FileResponse
    assert isinstance(resp, FileResponse), "大文本下载应走 FileResponse 流式"


# ── P3-4：notebook 导入 source 类型保护 ─────────────────────────────────

def test_notebook_import_handles_bad_source_types():
    """P3-4：.ipynb 导入遇 source=null/数字/list 均不 500，按类型宽容转换。"""
    from routers.student_notebook import notebook_import
    nb = json.dumps({"cells": [
        {"cell_type": "code", "source": None},
        {"cell_type": "code", "source": 123},
        {"cell_type": "code", "source": ["print(1)\n", "print(2)\n"]},
    ]})
    r = notebook_import({"content": nb, "format": "ipynb"}, {"id": "stu1"})
    cells = r["cells"]
    assert len(cells) == 3
    assert cells[0]["source"] == ""
    assert cells[1]["source"] == "123"
    assert cells[2]["source"] == "print(1)\nprint(2)\n"

# ── 终审五批：pptist-save 配额隐藏口径（P1）─────────────────────────────

def test_pptist_save_hidden_files_accumulate_to_quota(monkeypatch, tmp_path):
    """P1：隐藏 .pptist.json 计入配额——同一配额下保存第 2 个文件的 pptist
    数据时被拒（原隐藏文件永不进入占用统计，每次对新文件保存消耗 0 头寸）。"""
    from routers import student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path)
    monkeypatch.setattr(sw, "_require_workspace_enabled", lambda sid: None)
    monkeypatch.setattr(sw, "_get_upload_enabled", lambda sid: True)
    stu_dir = tmp_path / "stu1"
    stu_dir.mkdir(parents=True)
    (stu_dir / "a.pptx").write_bytes(b"PPTX")
    (stu_dir / "b.pptx").write_bytes(b"PPTX")
    # 配额约 3.5KB：单份 pptist 数据 ~2KB 可保存，两份累积 ~4KB 超限
    monkeypatch.setattr(sw, "_get_quota_mb", lambda sid: 0.0035)
    from fastapi import HTTPException
    payload = {"slides": [{"text": "x" * 2000}]}  # 序列化后约 2026 字节
    # 第一份：配额内，成功
    r = sw.save_pptist_data({"path": "a.pptx", "data": payload}, {"id": "stu1"})
    assert r.get("ok")
    # 第二份：隐藏文件已计入占用，累积超限 → 400 且不落盘
    with pytest.raises(HTTPException) as ei:
        sw.save_pptist_data({"path": "b.pptx", "data": payload}, {"id": "stu1"})
    assert ei.value.status_code == 400
    assert not (stu_dir / "b.pptx.pptist.json").exists()


def test_dir_size_include_hidden_consistency(monkeypatch, tmp_path):
    """P1：_dir_size include_hidden 两种口径一致且缓存 key 互不污染。"""
    from routers import student_workspace as sw
    monkeypatch.setattr(sw, "BASE", tmp_path)
    d = tmp_path / "stu1"
    d.mkdir(parents=True)
    (d / "visible.txt").write_bytes(b"A" * 100)
    (d / "data.pptist.json").write_bytes(b"B" * 50)
    visible = sw._dir_size(d)
    full = sw._dir_size(d, include_hidden=True)
    assert visible == 100, "展示口径应排除隐藏后缀"
    assert full == 150, "配额口径应含隐藏后缀"
    # 缓存不串口径：再查一次仍各自正确
    assert sw._dir_size(d) == 100
    assert sw._dir_size(d, include_hidden=True) == 150


# ── 终审五批：COLLAB_MODE 空串回落 single（P3）──────────────────────────

def test_gunicorn_collab_mode_empty_falls_back_single(monkeypatch):
    """P3（终审五批）：COLLAB_MODE 空串显式回落 single（原误入 multi 4 workers，
    与 config.py settings 默认 single 语义分歧）。
    终审十八批适配：终审七批把 worker 判定统一到 utils._env_or_dotenv
    （环境变量优先、deploy/.env 兜底），空串语义随之变为"环境变量与 .env 均空
    才回落 single"。此处桩掉 .env 兜底，隔离部署机 deploy/.env（如
    COLLAB_MODE=multi + WEB_CONCURRENCY=4）对本用例的影响，在现行语义下断言
    两处均空 → single 单 worker 且 max_requests 禁用。"""
    monkeypatch.setenv("COLLAB_MODE", "")
    import utils as _utils
    import gunicorn_conf
    _real_env = _utils._env_or_dotenv
    monkeypatch.setattr(_utils, "_env_or_dotenv",
                        lambda name: "" if name == "COLLAB_MODE" else _real_env(name))
    importlib.reload(gunicorn_conf)
    assert gunicorn_conf.workers == 1, "空串应回落 single（单 worker）"
    assert gunicorn_conf.max_requests == 0
    monkeypatch.setenv("COLLAB_MODE", "single")
    importlib.reload(gunicorn_conf)  # 还原（single 显式设置时环境变量优先于桩/.env）


# ── 终审五批：限流配置解析容错（P3）─────────────────────────────────────

def test_rate_config_parse_fallback_on_non_numeric():
    """P3：DB 中限流值非数字（直改库可达）时解析回落默认值，不再 500。"""
    from routers.proxy_common import _parse_rate_value
    assert _parse_rate_value("30", 6) == 30          # 正常字符串数字
    assert _parse_rate_value(30, 6) == 30            # 正常 int
    assert _parse_rate_value("abc", 6) == 6          # 非数字 → 默认
    assert _parse_rate_value(None, 6) == 6           # None → 默认
    assert _parse_rate_value("2.5", 1.0) == 2.5      # float 正常
    assert _parse_rate_value("x", 1.0) == 1.0        # float 非数字 → 默认
    assert _parse_rate_value([1, 2], 6) == 6         # 容器类型 → 默认
