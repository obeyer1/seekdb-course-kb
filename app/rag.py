from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, StringConstraints

from app.auth import Student, User
from app.db import Database, transaction
from app.deepseek import INSUFFICIENT_ANSWER, generate_answer
from app.document_text import extract_chunks, join_adjacent_chunks
from app.embeddings import embed_texts
from app.material_access import material_visibility
from app.materials import NO_CACHE, require_course_access

router = APIRouter(prefix="/courses/{course_id}", tags=["课程问答"], max_body_size=8 * 1024)
TOP_K = 6
RANKED_HIT_LIMIT = TOP_K * 3
NEEDS_INDEX = """m.file_name IS NOT NULL AND m.file_data IS NOT NULL AND
    (m.indexed_revision IS NULL OR m.indexed_revision <> m.file_revision)"""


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


def eligible_materials(user: User) -> str:
    return f"m.course_id = %s AND {material_visibility(user)}"


def pending_materials(db: Database, course_id: int, user: User) -> list[int]:
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"SELECT m.id FROM materials m WHERE {eligible_materials(user)} AND {NEEDS_INDEX} ORDER BY m.id",
            (course_id, user.id),
        )
        return [row["id"] for row in cursor.fetchall()]


def index_material(db: Database, course_id: int, material_id: int, user: User) -> None:
    pending = f"{eligible_materials(user)} AND m.id = %s AND {NEEDS_INDEX}"
    params = (course_id, user.id, material_id)
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(f"SELECT m.file_revision, m.file_name, m.file_data FROM materials m WHERE {pending}", params)
        attachment = cursor.fetchone()
    if attachment is None:
        return

    chunks = extract_chunks(attachment["file_name"], attachment["file_data"])
    vectors = embed_texts(chunks)
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(f"SELECT m.id FROM materials m WHERE {pending} AND m.file_revision = %s",
                       (*params, attachment["file_revision"]))
        if cursor.fetchone() is None:
            return

        cursor.execute("DELETE FROM document_chunks WHERE material_id = %s", (material_id,))
        if chunks:
            cursor.executemany(
                "INSERT INTO document_chunks (material_id, position, content, embedding) VALUES (%s, %s, %s, %s)",
                [
                    (material_id, position, chunk, vector)
                    for position, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True))
                ],
            )
        cursor.execute("UPDATE materials SET indexed_revision = file_revision WHERE id = %s", (material_id,))


def search_chunks(db: Database, course_id: int, user: User, question: str) -> list[dict]:
    vector = embed_texts([question])[0]
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"""WITH ranked_hits AS (
                    SELECT m.id AS material_id, m.file_revision, m.title, m.file_name, m.visibility,
                           d.position, d.content, COSINE_DISTANCE(d.embedding, %s) AS distance
                    FROM document_chunks d JOIN materials m ON m.id = d.material_id
                    WHERE {eligible_materials(user)} AND m.indexed_revision = m.file_revision
                    ORDER BY distance, m.id, d.position LIMIT %s
                )
                SELECT hit.*, previous_chunk.content AS previous_content, next_chunk.content AS next_content
                FROM ranked_hits hit
                LEFT JOIN document_chunks previous_chunk ON previous_chunk.material_id = hit.material_id
                    AND previous_chunk.position = hit.position - 1
                LEFT JOIN document_chunks next_chunk ON next_chunk.material_id = hit.material_id
                    AND next_chunk.position = hit.position + 1
                ORDER BY hit.distance, hit.material_id, hit.position""",
            (vector, course_id, user.id, RANKED_HIT_LIMIT),
        )
        hits = cursor.fetchall()

    sources = []
    covered = set()
    for hit in hits:
        material_id = hit["material_id"]
        position = hit["position"]
        if (material_id, position) in covered:
            continue
        previous, center, following = (hit.pop(key) for key in ("previous_content", "content", "next_content"))
        start = position - int(previous is not None)
        end = position + int(following is not None)
        covered.update((material_id, index) for index in range(start, end + 1))
        excerpt = join_adjacent_chunks([text for text in (previous, center, following) if text is not None])
        sources.append({**hit, "context_start": start, "context_end": end, "excerpt": excerpt})
        if len(sources) == TOP_K:
            break
    return sources


def validate_sources(db: Database, course_id: int, user: User, sources: list[dict]) -> None:
    revisions = {row["material_id"]: row["file_revision"] for row in sources}
    ids = ", ".join(["%s"] * len(revisions))
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"SELECT m.id, m.file_revision FROM materials m WHERE {eligible_materials(user)} AND m.id IN ({ids})",
            (course_id, user.id, *revisions),
        )
        current = {row["id"]: row["file_revision"] for row in cursor.fetchall()}
    if current != revisions:
        raise HTTPException(status_code=409, detail="引用资料已变化，请重新提问")


@router.post("/ask", response_model=Answer)
def ask(course_id: int, body: Question, db: Database, user: Student, response: Response):
    response.headers.update(NO_CACHE)
    for material_id in pending_materials(db, course_id, user):
        index_material(db, course_id, material_id, user)

    sources = search_chunks(db, course_id, user, body.question)
    if not sources:
        return Answer(answer=INSUFFICIENT_ANSWER, citations=[])

    generated = generate_answer(body.question, [row["excerpt"] for row in sources])
    validate_sources(db, course_id, user, sources)
    citations = [Citation(number=number, **sources[number - 1]) for number in generated.citations]
    return Answer(answer=generated.answer, citations=citations)
