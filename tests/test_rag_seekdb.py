"""Opt-in tests against a randomly named, short-lived SeekDB database. No online LLM."""
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from app import indexing
from app.auth import hash_password
from app.deepseek import INSUFFICIENT_ANSWER
from app.document_text import extract_chunks
from app.main import app
from tests.seekdb_case import SeekDBTestCase

LESSON = Path(__file__).resolve().parents[1] / "examples" / "bcnf-lesson.md"


def cite_all(payload, key):
    sources = json.loads(payload["messages"][1]["content"])["sources"]
    # One sentence from each retrieved context keeps the retrieval benchmark independent of sentence count.
    return json.dumps({"answer": "测试" + "".join(f"[{s['sentences'][0]['id']}]" for s in sources)})


class RagSeekDBTest(SeekDBTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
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

    def stream(self, headers=None):
        response = self.client.post(self.course + "/ask/stream", headers=headers or self.alice,
                                    json={"question": "什么是 BCNF？"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("text/event-stream", response.headers["content-type"])
        self.assertIn("no-store", response.headers["cache-control"])
        return [(name.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
                for name, data in (block.split("\n") for block in response.text.strip().split("\n\n"))]

    def test_multiple_sentences_from_one_lesson_survive_history(self):
        lesson = LESSON.read_text(encoding="utf-8")
        path = self.upload("讲义", lesson)
        self.drain()

        def respond(payload, key):
            groups = json.loads(payload["messages"][1]["content"])["sources"]
            sentences = [s for g in groups for s in g["sentences"]]
            definition, split = [next(s["id"] for s in sentences if s["text"].startswith(prefix))
                                 for prefix in ("关系模式满足 BCNF", "可以把它拆成")]
            return json.dumps({"answer": f"定义[{definition}]拆表[{split}]再次引用定义[{definition}]"})

        self.chat.side_effect = respond
        result = self.ask("BCNF 的定义是什么？选课表应该如何拆表？").json()
        self.assertEqual(result["answer"], "定义[1]拆表[2]再次引用定义[1]")
        self.assertEqual([ref["number"] for ref in result["citations"]], [1, 2])
        detail = f"{self.course}/questions/{result['history_id']}"
        saved = self.client.get(detail, headers=self.alice).json()
        self.assertEqual(saved["citations"], result["citations"])
        self.assertEqual(saved["answer"], result["answer"])
        for ref, line in zip(saved["citations"], (5, 15), strict=True):
            params = {key: ref[key] for key in ("file_revision", "position", "sentence_start", "sentence_end")}
            preview = self.client.get(path + "/passage", headers=self.alice, params=params).json()
            expected = lesson.splitlines()[line - 1].split("。")[-2 if line == 5 else 0] + "。"
            self.assertEqual(preview["location"], f"第 {line} 行")
            self.assertEqual(preview["highlight"], expected)
            self.assertEqual(ref["excerpt"], expected)
            self.assertEqual(len(preview["before"]), ref["sentence_start"])
            params["sentence_end"] -= 1
            self.assertEqual(self.client.get(path + "/passage", headers=self.alice, params=params).status_code, 409)
            del params["sentence_end"]
            self.assertEqual(self.client.get(path + "/passage", headers=self.alice, params=params).status_code, 409)

    def test_legacy_index_and_history_upgrade(self):
        from app import manage

        text = "BCNF 是一种范式。它比 3NF 更严格。"
        path = self.upload("旧讲义", text)
        self.drain()
        result = self.ask().json()
        old = {key: result["citations"][0][key] for key in
               ("material_id", "file_revision", "visibility", "position", "context_start", "context_end")}
        with self.database() as db, db.cursor() as cursor:
            cursor.execute("UPDATE qa_history SET source_refs = %s WHERE id = %s",
                           (json.dumps([old]), result["history_id"]))
            cursor.execute("ALTER TABLE materials DROP COLUMN indexed_document")
        manage.init_db()
        manage.init_db()
        history = self.course + "/questions/"
        old_result = self.client.get(history + str(result["history_id"]), headers=self.alice).json()
        self.assertIsNone(old_result["citations"][0]["sentence_start"])
        self.assertEqual(old_result["citations"][0]["excerpt"], text)
        params = {"file_revision": 1, "position": 0}
        preview = self.client.get(path + "/passage", headers=self.alice, params=params).json()
        self.assertEqual(preview["highlight"], text)
        new = self.ask().json()
        item = self.client.get(history + str(new["history_id"]), headers=self.alice).json()
        self.assertEqual(item["citations"], new["citations"])
        params.update(sentence_start=0, sentence_end=len("BCNF 是一种范式。"))
        preview = self.client.get(path + "/passage", headers=self.alice, params=params).json()
        self.assertEqual(preview["highlight"], "BCNF 是一种范式。")
        self.assertEqual(preview["after"], "它比 3NF 更严格。")

    def test_stream_history_and_passage(self):
        from tests.test_stream import model_sse

        path = self.upload("私有笔记", "\n BCNF 是一种范式。", self.alice)
        self.drain()
        history = self.course + "/questions"
        data = model_sse(['{"answer":"一', '种范式。[1]","citations":[1]}'])
        with patch("app.deepseek.urlopen", return_value=data):
            events = self.stream()
        self.assertEqual([name for name, _ in events], ["start", "delta", "delta", "done"])
        result = events[-1][1]
        self.assertEqual(result["answer"], "一种范式。[1]")
        self.assertEqual("".join(d["text"] for name, d in events if name == "delta"), result["answer"])
        detail = f"{history}/{result['history_id']}"
        item = self.client.get(history, headers=self.alice).json()[0]
        self.assertEqual(item["question"], "什么是 BCNF？")
        self.assertEqual(set(item), {"id", "question", "created_at"})
        self.assertEqual(self.client.get(detail, headers=self.alice).json()["citations"], result["citations"])
        self.assertEqual(self.client.get(history, headers=self.bob).json(), [])
        self.assertEqual(self.client.get(history, headers=self.teacher).status_code, 403)
        self.assertEqual(self.client.get(history).status_code, 401)
        self.assertEqual(self.client.get(detail, headers=self.bob).status_code, 404)
        self.assertEqual(self.client.delete(detail, headers=self.bob).status_code, 404)
        source = result["citations"][0]
        url = f"{path}/passage?position={source['position']}&file_revision={source['file_revision']}"
        preview = self.client.get(url, headers=self.alice).json()
        self.assertEqual(preview["highlight"], "BCNF 是一种范式。")
        self.assertEqual(preview["location"], "第 2 行")
        self.assertEqual(self.client.get(url, headers=self.bob).status_code, 404)
        self.client.put(path, headers=self.alice, data={"title": "新标题"})
        self.assertEqual(self.client.get(detail, headers=self.alice).json()["citations"][0]["title"], "新标题")
        self.client.delete(self.course + "/enrollment", headers=self.alice)
        for route in (url, history, detail):
            self.assertEqual(self.client.get(route, headers=self.alice).status_code, 403)
        self.client.post(self.course + "/enrollment", headers=self.alice)
        self.client.put(path, headers=self.alice, data={"title": "替换"}, files={"file": ("v2.md", "BCNF 新版")})
        self.drain()
        for route in (url, detail):
            response = self.client.get(route, headers=self.alice)
            self.assertEqual(response.status_code, 409)
            self.assertNotIn("一种范式", response.text)
        self.assertEqual(self.client.delete(detail, headers=self.alice).status_code, 204)
        self.assertEqual(self.client.get(detail, headers=self.alice).status_code, 404)

    def test_history_paging_abstention_and_course_boundary(self):
        events = self.stream()
        self.assertEqual([e[0] for e in events], ["start", "done"])
        self.assertEqual(events[-1][1]["answer"], INSUFFICIENT_ANSWER)
        self.ask("第二条")
        history = self.course + "/questions"
        self.assertEqual(self.client.get(history + "?limit=1", headers=self.alice).json()[0]["question"], "第二条")
        older = self.client.get(history + "?limit=1&offset=1", headers=self.alice).json()
        self.assertEqual(older[0]["id"], events[-1][1]["history_id"])
        other = self.client.post("/courses", headers=self.teacher, json={"title": "其他", "capacity": 1}).json()
        url = f"/courses/{other['id']}"
        self.client.post(url + "/enrollment", headers=self.alice)
        detail = f"{url}/questions/{older[0]['id']}"
        self.assertEqual(self.client.get(detail, headers=self.alice).status_code, 404)
        self.assertEqual(self.client.delete(detail, headers=self.alice).status_code, 404)
        self.chat.assert_not_called()

    def test_stream_failures_never_save_incomplete_answer(self):
        path = self.upload("讲义", "BCNF 复习要点")
        self.drain()

        def revoke():
            yield '{"answer":"第一段'
            self.client.delete(self.course + "/enrollment", headers=self.alice)
            yield '不再可见[1]","citations":[1]}'

        def delete():
            self.client.delete(path, headers=self.teacher)
            yield '{"answer":"不再可见[1]","citations":[1]}'

        for pieces, expected in [(['{"answer":"错[2]","citations":[2]}'], 502), (revoke(), 403), (delete(), 409)]:
            with patch("app.deepseek.completion_deltas", return_value=iter(pieces)):
                events = self.stream()
            self.assertEqual(events[-1][0], "error")
            self.assertEqual(events[-1][1]["status"], expected)
            self.assertNotIn("不再可见", str(events))
            if expected == 403:
                self.client.post(self.course + "/enrollment", headers=self.alice)
            self.assertEqual(self.client.get(self.course + "/questions", headers=self.alice).json(), [])

    def test_course_lock_does_not_block_reads_indexing_or_other_material_writes(self):
        path = self.upload("讲义", "BCNF 课件")
        note = self.upload("笔记", "BCNF 个人笔记", self.alice)

        def exercise():
            self.drain()
            self.assertEqual(self.status(), {"讲义": "ready", "笔记": "ready"})
            self.assertEqual(self.client.get(path + "/download", headers=self.alice).status_code, 200)
            self.assertEqual(self.client.put(note, headers=self.alice, data={"title": "改名"}).status_code, 200)
            self.assertEqual(self.ask().status_code, 200)
            self.assertEqual(self.client.delete(self.course + "/enrollment", headers=self.bob).status_code, 200)

        with ThreadPoolExecutor(1) as pool, self.database() as db, db.cursor() as cursor:
            db.begin()
            cursor.execute("SELECT id FROM courses WHERE id = %s FOR UPDATE", (int(self.course.split("/")[-1]),))
            try:
                pool.submit(exercise).result(timeout=4)
            finally:
                db.rollback()

    def test_history_rechecks_even_uncited_materials(self):
        self.upload("讲义", "BCNF 定义")
        note = self.upload("笔记", "我的复习代号是青草432。", self.alice)
        self.drain()
        self.chat.side_effect = None
        self.chat.return_value = '{"answer":"已作答[1]","citations":[1]}'
        result = self.ask("解释 BCNF，告诉我复习代号。").json()
        self.assertEqual(len(json.loads(self.chat.call_args.args[0]["messages"][1]["content"])["sources"]), 2)
        url = f"{self.course}/questions/{result['history_id']}"
        self.assertEqual(self.client.get(url, headers=self.alice).status_code, 200)
        with self.database() as db, db.cursor() as cursor:
            cursor.execute("UPDATE materials SET visibility = 'course' WHERE id = %s", (note.split("/")[-1],))
        self.assertEqual(self.client.get(url, headers=self.alice).status_code, 409)

    def test_access_revoked_while_ranking(self):
        from app.rag import select_sources

        self.upload("讲义", "BCNF 定义")
        self.drain()

        def withdraw(hits, weight):
            self.client.delete(self.course + "/enrollment", headers=self.alice)
            return select_sources(hits, weight)

        with patch("app.rag.select_sources", side_effect=withdraw):
            self.assertEqual(self.ask().status_code, 403)
        self.chat.assert_not_called()

    def test_concurrent_enrollment_and_withdrawal(self):
        course = self.client.post("/courses", headers=self.teacher, json={"title": "并发", "capacity": 1}).json()
        url = f"/courses/{course['id']}"
        enrollment = url + "/enrollment"
        with ThreadPoolExecutor(2) as pool:
            for _ in range(3):
                students = (self.alice, self.bob)
                statuses = list(pool.map(lambda h: self.client.post(enrollment, headers=h).status_code, students))
                self.assertCountEqual(statuses, [200, 409])
                self.assertEqual(self.client.get(url, headers=self.teacher).json()["enrolled_count"], 1)
                winner = students[statuses.index(200)]
                results = pool.map(lambda h: self.client.delete(enrollment, headers=h).status_code, [winner, winner])
                self.assertCountEqual(results, [200, 409])
                self.assertEqual(self.client.get(url, headers=self.teacher).json()["enrolled_count"], 0)
