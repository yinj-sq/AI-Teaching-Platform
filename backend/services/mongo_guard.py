"""短时 MongoDB 互斥：用于跨 worker 的登录与考勤状态变更，不依赖本地锁。"""
from contextlib import contextmanager
from datetime import timedelta
import logging
import time
import uuid

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from utils import utcnow

logger = logging.getLogger(__name__)


@contextmanager
def mongo_guard(database, key: str):
    owner = uuid.uuid4().hex
    deadline = time.monotonic() + 5
    locks = database["operation_locks"]
    while True:
        now = utcnow()
        try:
            row = locks.find_one_and_update(
                {"_id": key, "$or": [{"expires_at": {"$lte": now}}, {"owner": owner}]},
                {"$set": {"owner": owner, "expires_at": now + timedelta(minutes=2)}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            if row and row.get("owner") == owner:
                break
        except DuplicateKeyError:
            pass
        if time.monotonic() >= deadline:
            raise HTTPException(409, "操作正在处理中，请稍后重试")
        time.sleep(0.02)
    try:
        yield
    finally:
        try:
            locks.delete_one({"_id": key, "owner": owner})
        except Exception:
            logger.warning("操作锁释放失败，将自动过期", exc_info=True)
