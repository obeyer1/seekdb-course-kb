from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, StringConstraints

from app.auth import Student, User
from app.db import Database, transaction
from app.deepseek import INSUFFICIENT_ANSWER, generate_answer
from app.embeddings import embed_texts
from app.material_access import material_visibility
from app.materials import NO_CACHE, require_course_access
from app.retrieval import CANDIDATES_PER_CHANNEL, keyword_expression, keyword_weights, select_sources

router = APIRouter(prefix="/courses/{course_id}", tags=["课程问答"], max_body_size=8 * 1024)


class Question(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Citation(BaseModel):
    number: int
    material_id: int
    title: str
    file_name: str
    visibility: Literal["course", "private"]
    position: int
    context_start: int
    context_end: int
    excerpt: str


class Answer(BaseModel):
    answer: str
    citations: list[Citation]
    index_notice: str | None = None


def eligible_materials(user: User) -> str:
    return f"m.course_id = %s AND {material_visibility(user)}"


def index_availability(db: Database, course_id: int, user: User) -> tuple[bool, str | None]:
    with transaction(db) as cursor:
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
    with transaction(db) as cursor:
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


def validate_sources(db: Database, course_id: int, user: User, sources: list[dict]) -> None:
    revisions = {row["material_id"]: row["file_revision"] for row in sources}
    ids = ", ".join(["%s"] * len(revisions))
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"SELECT m.id, m.file_revision, m.title FROM materials m WHERE {eligible_materials(user)} AND m.id IN ({ids})",
            (course_id, user.id, *revisions),
        )
        current = {row["id"]: row for row in cursor.fetchall()}
    if {key: row["file_revision"] for key, row in current.items()} != revisions:
        raise HTTPException(status_code=409, detail="引用资料已变化，请重新提问")
    for source in sources:
        source["title"] = current[source["material_id"]]["title"]


@router.post("/ask", response_model=Answer)
def ask(course_id: int, body: Question, db: Database, user: Student, response: Response):
    response.headers.update(NO_CACHE)
    ready, notice = index_availability(db, course_id, user)
    if not ready:
        return Answer(answer=notice or INSUFFICIENT_ANSWER, citations=[])
    sources = search_chunks(db, course_id, user, body.question)
    if not sources:
        return Answer(answer=INSUFFICIENT_ANSWER, citations=[], index_notice=notice)

    generated = generate_answer(body.question, [row["excerpt"] for row in sources])
    validate_sources(db, course_id, user, sources)
    citations = [Citation(number=number, **sources[number - 1]) for number in generated.citations]
    return Answer(answer=generated.answer, citations=citations, index_notice=notice)
