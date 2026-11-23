"""pytest 全局配置（V5.3 审查修复 P1）。

默认强制使用独立测试库：直接运行 `pytest` 时绝不写入生产库 ai_classroom。
- run_isolated_review.py 已注入随机 aitp_test_*，此处 setdefault 不覆盖它；
- 仅当未显式设置 DATABASE_NAME 时设置固定测试库 aitp_test_pytest，并在
  会话结束时删除该库（只删除本项目自动创建的名字，绝不动用户库）。
"""
import os

os.environ.setdefault("DATABASE_NAME", "aitp_test_pytest")

import pytest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _cleanup_default_test_db():
    yield
    if os.environ.get("DATABASE_NAME") != "aitp_test_pytest":
        return
    try:
        from pymongo import MongoClient
        from config import settings
        if settings.DATABASE_NAME == "aitp_test_pytest":
            MongoClient(settings.DATABASE_URL,
                        serverSelectionTimeoutMS=3000).drop_database(settings.DATABASE_NAME)
    except Exception:
        pass
