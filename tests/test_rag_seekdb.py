"""Opt-in tests against a randomly named, short-lived SeekDB database. No online LLM."""
import json
import os
import secrets
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from app import indexing, manage
from app.auth import hash_password
from app.db import connect
from app.deepseek import INSUFFICIENT_ANSWER
from app.document_text import extract_chunks
from app.main import app

LESSON = Path(__file__).resolve().parents[1] / "examples" / "bcnf-lesson.md"


def cite_all(payload, key):
    sources = json.loads(payload["messages"][1]["content"])["sources"]
    return json.dumps({"answer": "测试", "citations": [s["id"] for s in sources]})


@unittest.skipUnless(os.getenv("COURSE_KB_TEST_SEEKDB") == "1", "需显式启用临时 SeekDB 测试")
class RagSeekDBTest(unittest.TestCase):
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
        password = secrets.token_hex(12)
        with cls.database() as db, db.cursor() as cursor:
            digest = hash_password(password)
            for username in ("teacher", "alice", "bob"):
                cursor.execute("INSERT INTO users (username, display_name, role, password_hash) VALUES (%s,%s,%s,%s)",
                               (username, username, "teacher" if username == "teacher" else "student", digest))
                login = cls.client.post("/auth/login", json={"username": username, "password": password})
                setattr(cls, username, {"Authorization": "Bearer " + login.json()["access_token"]})

    def setUp(self):
        self.chat = self.enterContext(patch("app.deepseek.chat_completion", side_effect=cite_all))
        with self.database() as db, db.cursor() as cursor:
            cursor.execute("DELETE FROM document_chunks")
            cursor.execute("DELETE FROM materials")
        course = self.client.post("/courses", headers=self.teacher, json={"title": "测试课", "capacity": 2})
        self.course = f"/courses/{course.json()['id']}"
        self.materials = self.course + "/materials"
        for headers in (self.alice, self.bob):
            self.assertEqual(self.client.post(self.course + "/enrollment", headers=headers).status_code, 200)

    def upload(self, title, text, headers=None):
        result = self.client.post(self.materials, headers=headers or self.teacher, data={"title": title},
                                  files={"file": (title + ".md", text.encode())})
        self.assertEqual(result.status_code, 201, result.text)
        self.assertEqual(result.json()["index_status"], "pending")
        return self.materials + "/" + str(result.json()["id"])

    def ask(self, question="什么是 BCNF？", headers=None):
        return self.client.post(self.course + "/ask", headers=headers or self.alice, json={"question": question})

    def status(self, headers=None):
        result = self.client.get(self.materials + "/overview", headers=headers or self.alice)
        return {row["title"]: row["index_status"] for row in result.json()["items"]}

    def drain(self):
        while indexing.index_next():
            pass

    def test_quality(self):
        dataset = json.loads(Path(__file__).with_name("rag_cases.json").read_text(encoding="utf-8"))
        self.upload("lesson", LESSON.read_text(encoding="utf-8"))
        for title, text in dataset["texts"].items():
            self.upload(title, text, self.alice if title in ("note", "memo") else self.teacher)
        self.upload("other", "BCNF 与 3NF 的区别，复习代号是远桥789，考试在5月6日。", self.bob)
        self.drain()
        self.assertEqual(set(self.status().values()), {"ready"})
        for case in dataset["cases"]:
            with self.subTest(question=case["question"]):
                self.chat.reset_mock()
                response = self.ask(case["question"])
                self.assertEqual(response.status_code, 200, response.text)
                answer = response.json()
                self.assertEqual({c["title"] for c in answer["citations"]}, set(case["expected"]))
                if case["expected"]:
                    self.chat.assert_called_once()
                    self.assertNotIn("远桥789", self.chat.call_args.args[0]["messages"][1]["content"])
                else:
                    self.chat.assert_not_called()
                    self.assertEqual(answer["answer"], INSUFFICIENT_ANSWER)
        self.assertEqual(self.ask("我的复习代号是什么？", self.bob).json()["citations"][0]["title"], "other")

    def test_repeated_lesson_and_joint_question(self):
        self.upload("课件", LESSON.read_text(encoding="utf-8") * 16)
        self.upload("笔记", "数据库课复习代号：青草432。", self.alice)
        self.upload("周末", "周末去植物园看樱花，带上相机。识别码：甲123", self.alice)
        self.drain()
        hits = self.ask("请结合课件和我的笔记，解释BCNF和3NF的差异，并告诉我复习代号。").json()["citations"]
        self.assertCountEqual([s["title"] for s in hits], ["课件", "笔记"])
        self.assertIn("青草432", "".join(s["excerpt"] for s in hits))
        self.assertEqual([s["title"] for s in self.ask().json()["citations"]], ["课件"])

    def test_worker_does_not_block_questions_or_duplicate_work(self):
        from fastapi.testclient import TestClient

        started, resume = Event(), Event()
        embed = indexing.embed_texts

        def delayed(texts):
            started.set()
            resume.wait(timeout=10)
            return embed(texts)

        with patch.object(indexing, "embed_texts", side_effect=delayed) as work, TestClient(app):
            self.upload("讲义", "BCNF 课件")
            self.assertTrue(started.wait(timeout=5))
            try:
                self.assertEqual(self.status(), {"讲义": "indexing"})
                self.assertFalse(indexing.index_next())
                with patch("app.rag.embed_texts") as query, ThreadPoolExecutor(2) as pool:
                    responses = list(pool.map(lambda h: self.ask(headers=h), [self.alice, self.bob]))
                    for result in responses:
                        self.assertIn("正在建立索引", result.json()["answer"])
                    query.assert_not_called()
                    self.chat.assert_not_called()
            finally:
                resume.set()
            deadline = time.monotonic() + 30
            while self.status()["讲义"] == "indexing" and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(self.status()["讲义"], "ready")
            work.assert_called_once()

    def test_failed_no_text_and_retry(self):
        path = self.upload("讲义", "BCNF 课件")
        self.upload("无正文", "  \n ")
        with self.assertLogs(indexing.logger, level="WARNING"), patch.object(indexing, "embed_texts", side_effect=RuntimeError):
            self.drain()
        self.assertEqual(self.status(), {"讲义": "failed", "无正文": "no_text"})
        self.assertEqual(self.client.post(path + "/reindex", headers=self.alice).status_code, 403)
        self.assertEqual(self.client.post(path + "/reindex", headers=self.teacher).status_code, 202)
        self.assertEqual(self.client.post(path + "/reindex", headers=self.teacher).status_code, 409)
        self.drain()
        self.assertEqual(self.status()["讲义"], "ready")
        self.assertIn("无法提取文字", self.ask().json()["index_notice"])

    def test_embed_duplicate_chunks_once_and_preserve_positions(self):
        content = "连续重复的段落。" * 120
        expected = extract_chunks("讲义.md", content.encode())
        self.assertLess(len(set(expected)), len(expected))
        self.upload("讲义", content)
        with patch.object(indexing, "embed_texts", wraps=indexing.embed_texts) as embed:
            self.drain()
            embed.assert_called_once_with(list(dict.fromkeys(expected)))
        with self.database() as db, db.cursor() as cursor:
            cursor.execute("SELECT position, content FROM document_chunks ORDER BY position")
            self.assertEqual([(r["position"], r["content"]) for r in cursor.fetchall()], list(enumerate(expected)))

    def test_lease_and_replacement(self):
        path = self.upload("讲义", "旧内容")
        stale = indexing.claim_attachment()
        with self.database() as db, db.cursor() as cursor:
            cursor.execute("UPDATE materials SET index_started_at = CURRENT_TIMESTAMP - INTERVAL 11 MINUTE")
        job = indexing.claim_attachment()
        self.assertNotEqual(stale["token"], job["token"])
        indexing.publish(stale, [], {})
        self.assertEqual(self.status()["讲义"], "indexing")
        self.client.put(path, headers=self.teacher, data={"title": "讲义"}, files={"file": ("v2.txt", "BCNF 新版")})
        indexing.publish(job, [], {})
        self.assertEqual(self.status()["讲义"], "pending")
        self.drain()
        self.assertEqual(self.ask().json()["citations"][0]["excerpt"], "BCNF 新版")

    def test_withdrawal_during_indexing_and_deletion(self):
        path = self.upload("笔记", "BCNF 复习要点", self.alice)
        job = indexing.claim_attachment()
        self.client.delete(self.course + "/enrollment", headers=self.alice)
        indexing.publish(job, [], {})
        self.assertFalse(indexing.index_next())
        self.assertEqual(self.ask().status_code, 403)
        self.client.post(self.course + "/enrollment", headers=self.alice)
        job = indexing.claim_attachment()
        self.assertEqual(self.client.delete(path, headers=self.alice).status_code, 204)
        indexing.publish(job, [], {})
        self.assertEqual(self.status(), {})
        self.assertEqual(self.ask().json()["citations"], [])
        self.chat.assert_not_called()

    def test_revalidate_after_generation(self):
        path = self.upload("讲义", "BCNF 复习要点")
        self.drain()

        def rename(payload, key):
            self.client.put(path, headers=self.teacher, data={"title": "新标题"})
            return cite_all(payload, key)

        self.chat.side_effect = rename
        self.assertEqual(self.ask().json()["citations"][0]["title"], "新标题")
        self.assertFalse(indexing.index_next())

        def change(payload, key):
            self.client.put(path, headers=self.teacher, data={"title": "新版"}, files={"file": ("v2.md", "BCNF 新版")})
            return cite_all(payload, key)

        self.chat.side_effect = change
        self.assertEqual(self.ask().status_code, 409)
        self.drain()

        def withdraw(payload, key):
            self.client.delete(self.course + "/enrollment", headers=self.alice)
            return cite_all(payload, key)

        self.chat.side_effect = withdraw
        self.assertEqual(self.ask().status_code, 403)
