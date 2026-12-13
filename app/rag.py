import json
from dataclasses import dataclass
from time import monotonic
from typing import Annotated

import pymysql
from fastapi import APIRouter, HTTPException, Response
from fastapi.concurrency import iterate_in_threadpool, run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, StringConstraints

from app.auth import Student, User
from app.db import Database, transaction
from app.deepseek import (
    INSUFFICIENT_ANSWER,
    ModelAnswer,
    generate_answer,
    stream_answer,
)
from app.document_text import CHUNK_LENGTH, CHUNK_STEP
from app.embeddings import embed_texts
from app.material_access import material_visibility, require_course_access
from app.materials import NO_CACHE
from app.qa_history import (
    STALE,
    Answer,
    SourceRef,
    current_sources,
    save_answer,
    source_document,
)
from app.retrieval import (
    CANDIDATES_PER_CHANNEL,
    keyword_expression,
    keyword_weights,
    select_sources,
)

router = APIRouter(prefix="/courses/{course_id}", tags=["课程问答"], max_body_size=8 * 1024)


class Question(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def eligible_materials(user: User) -> str:
    return f"m.course_id = %s AND {material_visibility(user)}"


def index_availability(db: Database, course_id: int, user: User) -> tuple[bool, str | None]:
    with transaction(db, snapshot=True) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"SELECT DISTINCT m.index_status FROM materials m WHERE {eligible_materials(user)}",
            (course_id, user.id),
        )
        statuses = {row["index_status"] for row in cursor.fetchall()}
    notes = []
    if statuses & {"pending", "indexing"}:
        notes.append("有资料正在建立索引，稍后可重新提问。")
    if "failed" in statuses:
        notes.append("有资料索引失败，上传者可在资料列表重试。")
    if "no_text" in statuses:
        notes.append("无法提取文字的资料不参与问答。")
    return "ready" in statuses, "".join(notes) or None


def search_chunks(db: Database, course_id: int, user: User, question: str) -> list[dict]:
    vector = embed_texts([question])[0]
    terms = keyword_weights(question)
    expression, keywords = keyword_expression(terms)
    with transaction(db, snapshot=True) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"""WITH scored AS (
                    SELECT m.id AS material_id, m.file_revision, m.title, m.file_name, m.visibility,
                           d.position, d.content, COSINE_DISTANCE(d.embedding, %s) AS distance,
                           {expression} AS matched
                    FROM document_chunks d JOIN materials m ON m.id = d.material_id
                    WHERE {eligible_materials(user)} AND m.index_status = 'ready'
                      AND m.indexed_revision = m.file_revision
                ), ranked AS (
                    SELECT scored.*,
                           ROW_NUMBER() OVER (PARTITION BY visibility ORDER BY distance, material_id, position) AS semantic_rank,
                           ROW_NUMBER() OVER (PARTITION BY visibility ORDER BY matched DESC, distance, material_id, position) AS keyword_rank
                    FROM scored
                )
                SELECT hit.*, prev.content AS previous_content, following_chunk.content AS next_content
                FROM ranked hit
                LEFT JOIN document_chunks prev ON prev.material_id = hit.material_id
                    AND prev.position = hit.position - 1
                LEFT JOIN document_chunks following_chunk ON following_chunk.material_id = hit.material_id
                    AND following_chunk.position = hit.position + 1
                WHERE hit.semantic_rank <= %s OR (hit.matched > 0 AND hit.keyword_rank <= %s)""",
            (vector, *keywords, course_id, user.id, CANDIDATES_PER_CHANNEL, CANDIDATES_PER_CHANNEL),
        )
        hits = cursor.fetchall()
    return select_sources(hits, sum(terms.values()))


def sentence_groups(sources: list[dict], documents: dict) -> list[list[tuple[SourceRef, str]]]:
    """Select whole sentences from each authorized context, preserving document coordinates."""
    groups = []
    seen = set()
    for source in sources:
        mid = source["material_id"]
        doc = documents[mid]
        center = source["position"] * CHUNK_STEP
        if doc.text[center:center + CHUNK_LENGTH].strip() != source["content"]:
            raise HTTPException(status_code=409, detail=STALE)
        left = source["context_start"] * CHUNK_STEP
        right = source["context_end"] * CHUNK_STEP + CHUNK_LENGTH
        group = []
        for start, end in doc.sentences.items():
            if start >= right:
                break
            if end <= left or (mid, start) in seen:
                continue
            seen.add((mid, start))
            ref = SourceRef(material_id=mid, file_revision=source["file_revision"], visibility=source["visibility"],
                            position=doc.chunk_at(start), context_start=doc.chunk_at(start),
                            context_end=doc.chunk_at(end - 1), sentence_start=start, sentence_end=end,
                            location=doc.location(source["file_name"], start, end))
            group.append((ref, doc.text[start:end]))
        if group:
            groups.append(group)
    return groups


@dataclass
class PreparedQuestion:
    course_id: int
    user: User
    question: str
    refs: list[SourceRef]
    groups: list[list[tuple[SourceRef, str]]]
    notice: str | None
    fallback: ModelAnswer | None

    @property
    def excerpts(self) -> list[list[str]]:
        return [[text for _, text in group] for group in self.groups]

    def check(self, db: Database) -> None:
        with db.cursor() as cursor:
            current_sources(cursor, self.course_id, self.user, self.refs)

    def finish(self, db: Database, generated: ModelAnswer) -> Answer:
        sentences = [sentence for group in self.groups for sentence in group]
        evidence = [sentences[n - 1] for n in generated.citations]
        return save_answer(db, self.course_id, self.user, self.question, generated.answer,
                           self.notice, self.refs, evidence)


def prepare(db: Database, course_id: int, user: User, question: str) -> PreparedQuestion:
    ready, notice = index_availability(db, course_id, user)
    sources = search_chunks(db, course_id, user, question) if ready else []
    refs = [SourceRef.model_validate(s) for s in sources]
    fallback, groups = None, []
    if sources:
        with db.cursor() as cursor:
            rows = current_sources(cursor, course_id, user, refs, documents=True)
        docs = {mid: source_document(row) for mid, row in rows.items()}
        groups = sentence_groups(sources, docs)
    if not groups:
        text = (notice if not ready else None) or INSUFFICIENT_ANSWER
        fallback = ModelAnswer(answer=text, citations=[])
    prepared = PreparedQuestion(course_id, user, question, refs, groups, notice if ready else None, fallback)
    if sources:
        # Recheck after parsing older attachments and before sending any evidence.
        prepared.check(db)
    return prepared


@router.post("/ask", response_model=Answer)
def ask(course_id: int, body: Question, db: Database, user: Student, response: Response):
    response.headers.update(NO_CACHE)
    prepared = prepare(db, course_id, user, body.question)
    generated = prepared.fallback or generate_answer(prepared.question, prepared.excerpts)
    return prepared.finish(db, generated)


def event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def answer_events(db: Database, prepared: PreparedQuestion):
    yield event("start", {"index_notice": prepared.notice})
    try:
        generated = prepared.fallback
        if generated is None:
            # Batch rapid tokens. Never keep a transaction open while waiting for the model or client.
            pending = ""
            next_send = 0
            parts = stream_answer(prepared.question, prepared.excerpts)
            try:
                async for part in iterate_in_threadpool(parts):
                    if isinstance(part, ModelAnswer):
                        generated = part
                    else:
                        pending += part
                        if monotonic() < next_send:
                            continue
                    if pending:
                        await run_in_threadpool(prepared.check, db)
                        yield event("delta", {"text": pending})
                        pending = ""
                        next_send = monotonic() + 0.08
            finally:
                parts.close()
        if generated is None:
            raise HTTPException(status_code=502, detail="回答中断，请重新提问")
        answer = await run_in_threadpool(prepared.finish, db, generated)
        yield event("done", answer.model_dump())
    except HTTPException as exc:
        yield event("error", {"status": exc.status_code, "detail": exc.detail})
    except pymysql.MySQLError:
        yield event("error", {"status": 503, "detail": "数据库暂时不可用，请重试"})


@router.post("/ask/stream", response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}}}})
def ask_stream(course_id: int, body: Question, db: Database, user: Student):
    prepared = prepare(db, course_id, user, body.question)
    return StreamingResponse(answer_events(db, prepared), media_type="text/event-stream",
                             headers={**NO_CACHE, "X-Accel-Buffering": "no"})
