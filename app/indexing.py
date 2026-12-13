"""Durable attachment indexing, independent of student question requests."""
import logging
import secrets
from contextlib import contextmanager
from threading import Event, Thread

from app.db import connect, transaction
from app.document_text import Document, document_text
from app.embeddings import embed_texts
from app.material_access import active_enrollment

logger = logging.getLogger("uvicorn.error")
_wakeup = Event()
# A crashed process cannot keep a revision indefinitely. Only the current token may publish.
CLAIMABLE = """(index_status = 'pending' OR
    (index_status = 'indexing' AND index_started_at < CURRENT_TIMESTAMP - INTERVAL 10 MINUTE))"""
AUTHORIZED = """
    ((m.visibility = 'course' AND m.uploader_id = c.teacher_id AND u.role = 'teacher')
     OR (m.visibility = 'private' AND u.role = 'student' AND EXISTS (
         SELECT 1 FROM enrollments e
         WHERE e.course_id = m.course_id AND e.student_id = m.uploader_id AND e.active = TRUE
     )))"""
ATTACHMENTS = """FROM materials m JOIN courses c ON c.id = m.course_id
                 JOIN users u ON u.id = m.uploader_id"""


def notify_indexer() -> None:
    _wakeup.set()


def _release(cursor, material_id: int) -> None:
    """Return an inaccessible attachment to the queue while holding its row lock."""
    cursor.execute(
        """UPDATE materials SET index_status = 'pending', index_token = NULL,
                  index_started_at = NULL WHERE id = %s""", (material_id,),
    )


def _lock_uploader(cursor, job: dict) -> bool:
    # Order matches private material edits: enrollment, material, then chunks.
    return job["visibility"] == "course" or active_enrollment(
        cursor, job["course_id"], job["uploader_id"], lock=True,
    )


def claim_attachment() -> dict | None:
    with connect() as db, transaction(db) as cursor:
        cursor.execute(
            f"""SELECT m.id, m.course_id, m.uploader_id, m.visibility, m.file_revision {ATTACHMENTS}
                WHERE {CLAIMABLE} AND m.file_name IS NOT NULL AND m.file_data IS NOT NULL
                  AND {AUTHORIZED} ORDER BY m.id LIMIT 1"""
        )
        job = cursor.fetchone()
        if not job or not _lock_uploader(cursor, job):
            return None

        token = secrets.token_hex(16)
        cursor.execute(
            f"""UPDATE materials SET index_status = 'indexing', index_token = %s,
                       index_started_at = CURRENT_TIMESTAMP
                WHERE id = %s AND file_revision = %s AND {CLAIMABLE}""",
            (token, job["id"], job["file_revision"]),
        )
        if not cursor.rowcount:
            return None
        cursor.execute(
            f"SELECT m.file_name, m.file_data {ATTACHMENTS} WHERE m.id = %s AND {AUTHORIZED}",
            (job["id"],),
        )
        attachment = cursor.fetchone()
        if not attachment:
            _release(cursor, job["id"])
            return None
        return {**job, **attachment, "token": token}


def publish(job: dict, chunks: list[str], vectors: dict[str, str],
            indexed_document: str | None = None) -> None:
    with connect() as db, transaction(db) as cursor:
        allowed = _lock_uploader(cursor, job)
        cursor.execute(
            """SELECT id FROM materials
               WHERE id = %s AND file_revision = %s AND index_token = %s FOR UPDATE""",
            (job["id"], job["file_revision"], job["token"]),
        )
        if not cursor.fetchone():
            return
        cursor.execute(f"SELECT 1 {ATTACHMENTS} WHERE m.id = %s AND {AUTHORIZED}", (job["id"],))
        if not allowed or not cursor.fetchone():
            _release(cursor, job["id"])
            return
        cursor.execute("DELETE FROM document_chunks WHERE material_id = %s", (job["id"],))
        if chunks:
            cursor.executemany(
                "INSERT INTO document_chunks (material_id, position, content, embedding) VALUES (%s, %s, %s, %s)",
                [(job["id"], pos, text, vectors[text]) for pos, text in enumerate(chunks)],
            )
        cursor.execute(
            """UPDATE materials SET indexed_revision = file_revision, indexed_document = %s, index_status = %s,
                      index_token = NULL, index_started_at = NULL WHERE id = %s""",
            (indexed_document, "ready" if chunks else "no_text", job["id"]),
        )


def index_next() -> bool:
    job = claim_attachment()
    if not job:
        return False
    try:
        document = Document(*document_text(job["file_name"], job["file_data"]))
        chunks = document.chunks()
        unique = list(dict.fromkeys(chunks))
        vectors = dict(zip(unique, embed_texts(unique), strict=True)) if unique else {}
        publish(job, chunks, vectors, document.serialize() if chunks else None)
    except Exception as exc:
        # Never log attachment contents or model inputs.
        logger.warning("资料 %s 索引失败 (%s)", job["id"], type(exc).__name__)
        with connect() as db, db.cursor() as cursor:
            cursor.execute(
                """UPDATE materials SET index_status = 'failed', index_token = NULL,
                          index_started_at = NULL WHERE id = %s AND file_revision = %s AND index_token = %s""",
                (job["id"], job["file_revision"], job["token"]),
            )
    return True


def _run(stop: Event) -> None:
    while not stop.is_set():
        _wakeup.clear()
        try:
            if index_next():
                continue
        except Exception as exc:
            logger.warning("暂时无法读取索引队列 (%s)，请检查数据库及 init-db", type(exc).__name__)
        if not stop.is_set():
            _wakeup.wait(timeout=5)


@contextmanager
def indexing_worker():
    stop = Event()
    thread = Thread(target=_run, args=(stop,), name="course-indexer", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        notify_indexer()
        thread.join(timeout=3)
