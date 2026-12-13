"""Student-scoped Q&A records. Keep source coordinates, never copies of excerpts."""
import json
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, TypeAdapter
from pymysql.cursors import DictCursor

from app.auth import Student, User
from app.courses import PageOffset, PageSize
from app.db import Database, transaction
from app.document_text import DOCUMENT_COLUMNS, Document, join_adjacent_chunks
from app.material_access import material_visibility, require_course_access
from app.materials import NO_CACHE

router = APIRouter(prefix="/courses/{course_id}/questions", tags=["问答历史"])
STALE = "引用资料已变化，请重新提问"


class SourceRef(BaseModel):
    material_id: int
    file_revision: int
    visibility: Literal["course", "private"]
    position: int
    context_start: int
    context_end: int
    # Absent on pre-0.6 history and on contexts retained only for access checks.
    sentence_start: int | None = None
    sentence_end: int | None = None
    location: str | None = None


refs_adapter = TypeAdapter(list[SourceRef])


class Citation(SourceRef):
    number: int
    title: str
    file_name: str
    excerpt: str


class Answer(BaseModel):
    history_id: int
    answer: str
    citations: list[Citation]
    index_notice: str | None = None


class HistoryItem(BaseModel):
    id: int
    question: str
    created_at: datetime


class HistoryDetail(Answer):
    question: str
    created_at: datetime


def current_sources(cursor: DictCursor, course_id: int, user: User, refs: list[SourceRef], *,
                    lock: bool = False, documents: bool = False) -> dict:
    """Check every passage sent to the model, including those it didn't cite."""
    if not refs:
        require_course_access(cursor, course_id, user, write=lock)
        return {}
    if lock:
        # Take the enrollment lock first, in the same order as material writes.
        require_course_access(cursor, course_id, user, write=True)
    ids = sorted({ref.material_id for ref in refs})
    extra = ", " + DOCUMENT_COLUMNS if documents else ""
    # One statement snapshot per stream batch. The outer join distinguishes withdrawal
    # (no row) from a set of sources that have all disappeared (NULL material).
    cursor.execute(
        f"""SELECT m.id, m.file_revision, m.title, m.file_name, m.visibility{extra}
            FROM enrollments e LEFT JOIN materials m
              ON m.course_id = e.course_id AND m.id IN %s AND {material_visibility(user)}
              AND m.index_status = 'ready' AND m.indexed_revision = m.file_revision
            WHERE e.student_id = %s AND e.course_id = %s AND e.active = TRUE
            ORDER BY m.id""" + (" LOCK IN SHARE MODE" if lock else ""),
        (ids, user.id, user.id, course_id),
    )
    current = {row["id"]: row for row in cursor.fetchall()}
    if not current:
        raise HTTPException(status_code=403, detail="选课后才能访问该课程的资料")
    for ref in refs:
        row = current.get(ref.material_id)
        if not row or row["file_revision"] != ref.file_revision or row["visibility"] != ref.visibility:
            raise HTTPException(status_code=409, detail=STALE)
    return current


def citation(number: int, ref: SourceRef, current: dict, excerpt: str) -> Citation:
    material = current[ref.material_id]
    return Citation(**ref.model_dump(), number=number, title=material["title"],
                    file_name=material["file_name"], excerpt=excerpt)


def source_document(row: dict) -> Document:
    try:
        return Document.from_row(row)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=STALE) from exc


def save_answer(db: Database, course_id: int, user: User, question: str, answer: str,
                notice: str | None, windows: list[SourceRef], evidence: list[tuple[SourceRef, str]]) -> Answer:
    # The first N coordinates correspond to the visible numbers 1..N. Keep every
    # retrieval window for future authorization, without storing the model input.
    refs = [ref for ref, _ in evidence] + windows
    with transaction(db) as cursor:
        current = current_sources(cursor, course_id, user, windows, lock=True)
        citations = [citation(n, ref, current, text) for n, (ref, text) in enumerate(evidence, 1)]
        cursor.execute(
            """INSERT INTO qa_history
               (student_id, course_id, question, answer, index_notice, source_refs, citation_numbers)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (user.id, course_id, question, answer, notice, refs_adapter.dump_json(refs, exclude_none=True).decode(),
             json.dumps([c.number for c in citations], separators=(",", ":"))),
        )
        return Answer(history_id=cursor.lastrowid, answer=answer, citations=citations, index_notice=notice)


@router.get("", response_model=list[HistoryItem])
def questions(course_id: int, db: Database, user: Student, response: Response,
              limit: PageSize = 20, offset: PageOffset = 0):
    response.headers.update(NO_CACHE)
    with transaction(db, snapshot=True) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            """SELECT id, question, created_at FROM qa_history WHERE student_id = %s AND course_id = %s
               ORDER BY id DESC LIMIT %s OFFSET %s""",
            (user.id, course_id, limit, offset),
        )
        return cursor.fetchall()


def restore_legacy_citations(cursor: DictCursor, current: dict, refs: list[SourceRef], numbers: list[int]) -> list[Citation]:
    if not numbers:
        return []
    ranges = [refs[n - 1] for n in numbers]
    where = " OR ".join("(material_id = %s AND position BETWEEN %s AND %s)" for _ in ranges)
    cursor.execute(
        "SELECT material_id, position, content FROM document_chunks WHERE " + where,
        tuple(value for ref in ranges for value in (ref.material_id, ref.context_start, ref.context_end)),
    )
    chunks = {(r["material_id"], r["position"]): r["content"] for r in cursor.fetchall()}
    citations = []
    for n, ref in zip(numbers, ranges):
        try:
            parts = [chunks[ref.material_id, i] for i in range(ref.context_start, ref.context_end + 1)]
        except KeyError as exc:
            raise HTTPException(status_code=409, detail=STALE) from exc
        citations.append(citation(n, ref, current, join_adjacent_chunks(parts)))
    return citations


@router.get("/{history_id}", response_model=HistoryDetail)
def question_detail(course_id: int, history_id: int, db: Database, user: Student, response: Response):
    response.headers.update(NO_CACHE)
    with transaction(db, snapshot=True) as cursor:
        cursor.execute(
            """SELECT question, answer, created_at, index_notice, source_refs, citation_numbers
               FROM qa_history WHERE student_id = %s AND course_id = %s AND id = %s""",
            (user.id, course_id, history_id),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="问答记录不存在")
        refs = refs_adapter.validate_json(row["source_refs"])
        numbers = json.loads(row["citation_numbers"])
        precise = any(refs[n - 1].sentence_start is not None for n in numbers)
        current = current_sources(cursor, course_id, user, refs, documents=precise)
        if not precise:
            citations = restore_legacy_citations(cursor, current, refs, numbers)
    if precise:
        citations = []
        docs = {mid: source_document(current[mid]) for mid in {refs[n - 1].material_id for n in numbers}}
        for n in numbers:
            ref = refs[n - 1]
            doc = docs[ref.material_id]
            if ref.sentence_start is None or ref.sentence_end is None or doc.sentences.get(ref.sentence_start) != ref.sentence_end:
                raise HTTPException(status_code=409, detail=STALE)
            citations.append(citation(n, ref, current, doc.text[ref.sentence_start:ref.sentence_end]))
    return HistoryDetail(history_id=history_id, question=row["question"], created_at=row["created_at"],
                         answer=row["answer"], index_notice=row["index_notice"], citations=citations)


@router.delete("/{history_id}", status_code=204)
def delete_question(course_id: int, history_id: int, db: Database, user: Student):
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user, write=True)
        cursor.execute(
            "DELETE FROM qa_history WHERE student_id = %s AND course_id = %s AND id = %s",
            (user.id, course_id, history_id),
        )
        if cursor.rowcount != 1:
            raise HTTPException(status_code=404, detail="问答记录不存在")
    return Response(status_code=204, headers=NO_CACHE)
