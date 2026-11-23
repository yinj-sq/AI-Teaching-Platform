"""管理员协作设置回归测试。"""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from pymongo.errors import WriteError

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from routers import admin_collab


class FakeCollection:
    def __init__(self, doc=None):
        self.doc = doc
        self.updates = []

    def find_one_and_update(self, query, update, upsert=False, return_document=None):
        if self.doc is None:
            self.doc = {"_id": query["_id"], **update.get("$setOnInsert", {})}
        return dict(self.doc)

    def find_one(self, query):
        if self.doc and self.doc.get("_id") == query.get("_id"):
            return dict(self.doc)
        return None

    def update_one(self, query, update, upsert=False):
        self.updates.append((query, update, upsert))
        conflicts = set(update.get("$set", {})) & set(update.get("$setOnInsert", {}))
        if conflicts:
            raise WriteError(f"conflicting update paths: {', '.join(sorted(conflicts))}")
        if self.doc is None:
            self.doc = {"_id": query["_id"]}
            self.doc.update(update.get("$setOnInsert", {}))
        self.doc.update(update.get("$set", {}))
        return type("Result", (), {"modified_count": 1})()


class FakeDb:
    def __init__(self, collab_doc=None):
        self.system_config = FakeCollection(collab_doc)

    def __getitem__(self, name):
        if name == "system_config":
            return self.system_config
        raise KeyError(name)


def test_get_collab_settings_fills_missing_history_fields():
    db = FakeDb({"_id": "collab_settings", "enabled": False})

    doc = admin_collab._get_collab_settings(db)

    assert doc["enabled"] is False
    assert doc["max_collaborators"] == 5
    assert doc["same_class_only"] is True
    assert db.system_config.updates[-1][1]["$set"] == {
        "max_collaborators": 5,
        "same_class_only": True,
    }


def test_update_settings_rejects_non_bool_enabled():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin_collab.update_settings({"enabled": "false"}, database=FakeDb(), _={}))

    assert exc.value.status_code == 400


def test_update_settings_close_terminates_rooms_and_skips_duplicate_messages(monkeypatch):
    class DummyHub:
        def __init__(self):
            self.ended = []
            self.skip_ids = None
            self.invalidated = False

        def invalidate_settings_cache(self):
            self.invalidated = True

        def get_active_sessions(self):
            return [
                {
                    "room_id": "room-1",
                    "participants": [{"student_id": "stu-1"}, {"student_id": "stu-2"}],
                }
            ]

        async def end_room(self, room_id, ended_by, reason):
            self.ended.append((room_id, ended_by, reason))

        async def notify_collab_disabled(self, skip_message_student_ids=None):
            self.skip_ids = skip_message_student_ids

    dummy = DummyHub()
    monkeypatch.setattr(admin_collab, "hub", dummy)

    db = FakeDb()

    result = asyncio.run(admin_collab.update_settings({"enabled": False}, database=db, _={}))

    assert result == {"ok": True, "terminated": 1}
    assert "enabled" not in db.system_config.updates[-1][1].get("$setOnInsert", {})
    assert dummy.invalidated is True
    assert dummy.ended == [("room-1", "admin", "disabled")]
    assert dummy.skip_ids == {"stu-1", "stu-2"}
