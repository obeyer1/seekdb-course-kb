"""Use a separate database for each opt-in integration test class."""
import os
import secrets
import unittest
from unittest.mock import patch

from app import manage
from app.db import connect
from app.main import app


@unittest.skipUnless(os.getenv("COURSE_KB_TEST_SEEKDB") == "1", "需显式启用临时 SeekDB 测试")
class SeekDBTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        name = "course_kb_test_" + secrets.token_hex(8)
        with connect(None) as db, db.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")

        def cleanup():
            with connect(None) as db, db.cursor() as cursor:
                cursor.execute(f"DROP DATABASE `{name}`")

        cls.addClassCleanup(cleanup)
        cls.database = staticmethod(lambda: connect(name))
        for module in ("app.db", "app.indexing", "app.manage"):
            cls.enterClassContext(patch(f"{module}.connect", lambda database=name: connect(database)))
        cls.enterClassContext(patch.object(manage, "DATABASE_NAME", name))
        cls.enterClassContext(patch.dict(os.environ, COURSE_KB_JWT_SECRET=secrets.token_hex(32),
                                        DEEPSEEK_API_KEY="test-only"))
        manage.init_db()
        # Without a lifespan context the queue can be advanced one job at a time.
        cls.client = TestClient(app)
        cls.addClassCleanup(cls.client.close)
