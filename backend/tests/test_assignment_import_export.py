"""作业批量导入/导出测试（数据迁移）。

参照 test_admin_collab.py / test_fill_blank_grading.py 的 FakeDb 模式，
附件落盘目录 monkeypatch 到临时目录（ATTACH_DIR 在 common 与 transfer 两个
模块中都有引用，须双处 patch）。
"""
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest
from bson import ObjectId
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from routers import admin_assignments_common as common
from routers import admin_assignments_transfer as transfer


def _export_bytes(db):
    """调用 build_export_zip 并读取临时文件内容（返回 bytes，测毕清理临时文件）。

    V4.4.6 终审修复后 build_export_zip 改为磁盘临时文件 + 流式回传（P2-8），
    返回 (临时路径, 文件名) 而非 (bytes, 文件名)。
    """
    tmp_path, filename = transfer.build_export_zip(db)
    try:
        with open(tmp_path, 'rb') as f:
            return f.read(), filename
    finally:
        try:
            Path(tmp_path).unlink()
        except OSError:
            pass


class _Cursor(list):
    def sort(self, key_or_list, direction=None):
        return self


class FakeCollection:
    def __init__(self):
        self.docs = []

    def find(self, query=None, projection=None):
        return _Cursor(dict(d) for d in self.docs)

    def find_one(self, query=None, projection=None):
        for d in self.docs:
            if all(d.get(k) == v or str(d.get(k)) == str(v) for k, v in (query or {}).items()):
                return dict(d)
        return None

    def insert_one(self, doc):
        doc.setdefault("_id", ObjectId())
        self.docs.append(doc)
        return type("R", (), {"inserted_id": doc["_id"]})()


class FakeDb:
    def __init__(self):
        self.assignments = FakeCollection()

    def __getitem__(self, name):
        if name != "assignments":
            raise KeyError(name)
        return self.assignments


@pytest.fixture
def attach_dir(tmp_path, monkeypatch):
    """附件落盘目录：common 与 transfer 双模块 patch。"""
    d = tmp_path / "attachments"
    monkeypatch.setattr(common, "ATTACH_DIR", d)
    monkeypatch.setattr(transfer, "ATTACH_DIR", d)
    return d


def _mk_doc(title="测试作业", fid=None, att_name="附件.docx", att_content=b"hello-attach"):
    return {
        "_id": ObjectId(),
        "title": title,
        "description": "题目描述",
        "due_date": "2026-09-01",
        "template_files": [{"name": "answer.py", "content": "x = ①\n"}],
        "reference_solution": "参考答案",
        "excellent_threshold": 80,
        "excellent_threshold_mode": "percent",
        "assignment_type": "fill_blank",
        "fill_blank_items": [{"key": "blank_1", "answer": "6", "score": 10, "alt_answers": []}],
        "max_score": 10,
        "attachments": [{"id": fid, "name": att_name, "size": len(att_content), "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "url": f"/admin/assignments/attachment/{fid}"}] if fid else [],
        "target_class_ids": [ObjectId()],
        "target_student_ids": [ObjectId()],
        "status": "published",
        "created_by": "admin",
        "created_at": "2026-08-01T00:00:00",
    }


def _write_attach(attach_dir, fid, content=b"hello-attach"):
    attach_dir.mkdir(parents=True, exist_ok=True)
    (attach_dir / fid).write_bytes(content)


# ── 导出 ─────────────────────────────────────────────────────────────────

def test_export_manifest_and_attachments(attach_dir):
    fid = "20260101000000000_abcd_附件.docx"
    _write_attach(attach_dir, fid, b"hello-attach")
    db = FakeDb()
    doc = _mk_doc(fid=fid)
    doc2 = _mk_doc(title="共享附件作业", fid=fid)  # 与 doc 共享同一附件
    db.assignments.docs.extend([doc, doc2])

    data, filename = _export_bytes(db)

    assert filename.startswith("assignments_export_")
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = zf.namelist()
    assert "manifest.json" in names
    # 共享 fid 只写一次
    assert names.count(f"attachments/{fid}") == 1
    assert zf.read(f"attachments/{fid}") == b"hello-attach"

    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["format"] == "aitp-assignments"
    assert manifest["version"] == 1
    assert len(manifest["assignments"]) == 2
    entry = manifest["assignments"][0]
    # 12 个业务字段齐全
    for f in ("title", "description", "due_date", "template_files", "reference_solution",
              "excellent_threshold", "excellent_threshold_mode", "assignment_type",
              "fill_blank_items", "max_score", "attachments"):
        assert f in entry
    # 不导出内部/引用字段
    for f in ("_id", "created_at", "created_by", "status", "target_class_ids", "target_student_ids"):
        assert f not in entry
    # 附件重写为 file 引用，不含 id/url；mime 原样保留
    att = entry["attachments"][0]
    assert att["name"] == "附件.docx"
    assert att["size"] == 12
    assert att["mime"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert att["file"] == f"attachments/{fid}"
    assert "id" not in att and "url" not in att


def test_export_missing_attachment_marked(attach_dir):
    fid = "20260101000000000_abcd_missing.docx"  # 磁盘无此文件
    db = FakeDb()
    db.assignments.docs.append(_mk_doc(fid=fid))

    data, _ = _export_bytes(db)

    zf = zipfile.ZipFile(io.BytesIO(data))
    manifest = json.loads(zf.read("manifest.json"))
    att = manifest["assignments"][0]["attachments"][0]
    assert att.get("missing") is True


def test_export_empty_raises_404():
    db = FakeDb()
    with pytest.raises(HTTPException) as exc:
        transfer.build_export_zip(db)
    assert exc.value.status_code == 404


# ── 导入 ─────────────────────────────────────────────────────────────────

def test_import_roundtrip(attach_dir):
    fid = "20260101000000000_abcd_附件.docx"
    _write_attach(attach_dir, fid, b"hello-attach")
    db = FakeDb()
    db.assignments.docs.append(_mk_doc(fid=fid))
    data, _ = _export_bytes(db)

    # 清空源库，导入到"新库"
    db2 = FakeDb()
    result = transfer.import_zip_bytes(data, db2)

    assert result["ok"] is True
    assert result["total"] == 1
    assert result["imported"][0]["title"] == "测试作业"
    assert result["skipped"] == []
    doc = db2.assignments.docs[0]
    assert doc["title"] == "测试作业"
    assert doc["assignment_type"] == "fill_blank"
    assert doc["fill_blank_items"][0]["answer"] == "6"
    assert doc["template_files"][0]["name"] == "answer.py"
    assert doc["status"] == "draft"
    assert doc["created_by"] == "admin"
    assert doc["target_class_ids"] == []
    assert doc["target_student_ids"] == []
    # 附件重建：新 aid（≠ 原 fid）、文件落盘、记录结构正确
    from urllib.parse import quote
    att = doc["attachments"][0]
    assert att["id"] != fid
    assert att["name"] == "附件.docx"
    assert att["size"] == 12
    assert att["url"] == f"/admin/assignments/attachment/{quote(att['id'], safe='')}"
    assert (attach_dir / att["id"]).read_bytes() == b"hello-attach"


def test_import_title_dedup(attach_dir):
    db = FakeDb()
    db.assignments.docs.append(_mk_doc(fid=None))  # 已有同标题作业
    data, _ = _export_bytes(db)

    # 导入到含同标题的库
    result = transfer.import_zip_bytes(data, db)
    assert result["imported"][0]["new_title"] == "测试作业 (1)"

    # 再次导入 → (2)
    result2 = transfer.import_zip_bytes(data, db)
    assert result2["imported"][0]["new_title"] == "测试作业 (2)"


def test_import_missing_attachment_reported(attach_dir):
    fid = "20260101000000000_abcd_missing.docx"
    db = FakeDb()
    db.assignments.docs.append(_mk_doc(fid=fid))  # 导出时磁盘无文件 → missing:true
    data, _ = _export_bytes(db)

    db2 = FakeDb()
    result = transfer.import_zip_bytes(data, db2)

    assert result["imported"][0]["attachments_skipped"] == ["附件.docx"]
    assert db2.assignments.docs[0]["attachments"] == []
    # 未写盘任何附件文件
    assert list(attach_dir.iterdir()) == [] if attach_dir.exists() else True


def test_import_zip_slip_rejected(attach_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.txt", "bad")
        zf.writestr("manifest.json", json.dumps({"format": "aitp-assignments", "version": 1, "assignments": []}))
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400
    assert "非法路径" in exc.value.detail


def test_import_bad_manifest():
    # 无 manifest
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("x.txt", "1")
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400
    assert "manifest" in exc.value.detail

    # format 错误
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": "other", "version": 1, "assignments": []}))
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400
    assert "format" in exc.value.detail

    # version 不支持
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": "aitp-assignments", "version": 2, "assignments": []}))
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400
    assert "version" in exc.value.detail


def test_import_entry_limit(attach_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(501):
            zf.writestr(f"attachments/f{i}", b"")
        zf.writestr("manifest.json", json.dumps({"format": "aitp-assignments", "version": 1, "assignments": []}))
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400


def test_import_single_entry_too_large(attach_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("attachments/big", b"\x00" * (20 * 1024 * 1024 + 1))  # 零字节可压缩
        zf.writestr("manifest.json", json.dumps({"format": "aitp-assignments", "version": 1, "assignments": []}))
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400
    assert "单个文件" in exc.value.detail


def test_import_partial_failure(attach_dir):
    """无 title 的作业 skipped，其余正常导入。"""
    good = {"title": "测试作业", "description": "描述", "due_date": "2026-09-01",
            "template_files": [], "reference_solution": "", "excellent_threshold": 80,
            "excellent_threshold_mode": "percent", "assignment_type": "programming",
            "fill_blank_items": [], "max_score": 100, "attachments": []}
    bad = dict(good, title="")
    manifest = {
        "format": "aitp-assignments", "version": 1,
        "exported_at": "2026-08-15T00:00:00",
        "assignments": [bad, good],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
    data = buf.getvalue()

    db = FakeDb()
    result = transfer.import_zip_bytes(data, db)

    assert result["total"] == 2
    assert len(result["imported"]) == 1
    assert len(result["skipped"]) == 1
    assert result["skipped"][0]["title"] == "(无标题)"
    assert result["skipped"][0]["reason"]  # 标题不能为空
    assert db.assignments.docs[0]["title"] == "测试作业"  # 正常作业已插入


def test_import_not_zip(attach_dir):
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(b"not a zip file", FakeDb())
    assert exc.value.status_code == 400
    assert "zip" in exc.value.detail


def test_import_entry_not_in_whitelist_rejected(attach_dir):
    """白名单外条目（非 manifest.json / 非 attachments/ 前缀）拒绝。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("evil.txt", "bad")  # 不在白名单
        zf.writestr("manifest.json", json.dumps({"format": "aitp-assignments", "version": 1, "assignments": []}))
    with pytest.raises(HTTPException) as exc:
        transfer.import_zip_bytes(buf.getvalue(), FakeDb())
    assert exc.value.status_code == 400
    assert "非法路径" in exc.value.detail
