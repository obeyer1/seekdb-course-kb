from datetime import datetime
from io import BytesIO
from pathlib import PurePath
from typing import Annotated, Literal
from unicodedata import category, normalize
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel
from pymysql.cursors import DictCursor

from app.auth import CurrentUser
from app.courses import PageOffset, PageSize, SearchText
from app.db import Database, transaction
from app.document_text import DOCUMENT_COLUMNS, MAX_TEXT_LENGTH, Document
from app.indexing import notify_indexer
from app.material_access import material_visibility, require_course_access

MAX_FILE_SIZE = 5 * 1024 * 1024
FORMATS = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".txt": "text/plain",
    ".md": "text/markdown",
}
OFFICE_DOCUMENTS = {".docx": "word/document.xml", ".pptx": "ppt/presentation.xml"}
MATERIAL_COLUMNS = "id, course_id, uploader_id, title, visibility, file_name, file_size, updated_at, index_status"
NO_CACHE = {"Cache-Control": "private, no-store"}

router = APIRouter(
    prefix="/courses/{course_id}/materials",
    tags=["课程资料"],
    max_body_size=MAX_FILE_SIZE + 64 * 1024,
    form_limits={"max_files": 1, "max_fields": 1, "max_part_size": 4096},
)
Title = Annotated[str, Form(min_length=1, max_length=200)]


class Material(BaseModel):
    id: int
    course_id: int
    title: str
    visibility: Literal["course", "private"]
    file_name: str | None
    file_size: int | None
    index_status: Literal["pending", "indexing", "ready", "no_text", "failed"]
    updated_at: datetime
    can_manage: bool


def valid_file(extension: str, data: bytes) -> bool:
    if extension == ".pdf":
        return data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:]
    if extension in OFFICE_DOCUMENTS:
        try:
            with ZipFile(BytesIO(data)) as archive:
                archive.getinfo("[Content_Types].xml")
                archive.getinfo(OFFICE_DOCUMENTS[extension])
        except (BadZipFile, KeyError, UnicodeError, ValueError):
            return False
        return True
    try:
        return "\x00" not in data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False


def read_file(upload: UploadFile) -> tuple[str, str, int, bytes]:
    name = normalize("NFC", (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1])
    if not name or len(name) > 255 or any(category(char).startswith("C") for char in name):
        raise HTTPException(status_code=422, detail="文件名无效或过长")
    extension = PurePath(name).suffix.lower()
    if extension not in FORMATS:
        raise HTTPException(status_code=415, detail="只支持 PDF、DOCX、PPTX、TXT 和 Markdown")
    try:
        data = upload.file.read(MAX_FILE_SIZE + 1)
    except OSError as exc:
        raise HTTPException(status_code=400, detail="读取上传文件失败，请重试") from exc
    if not data:
        raise HTTPException(status_code=422, detail="文件不能为空")
    if len(data) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="文件不能超过 5 MiB")
    if not valid_file(extension, data):
        raise HTTPException(status_code=415, detail="文件内容与所选格式不符，文本文件需采用 UTF-8 编码")
    return name, FORMATS[extension], len(data), data


def clean_title(title: str) -> str:
    title = title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="请输入资料标题")
    return title


def visible_material(
    cursor: DictCursor, course_id: int, material_id: int, user: CurrentUser, *, download: bool = False, lock: bool = False,
) -> dict:
    condition = material_visibility(user)
    columns = "file_name, media_type, file_data" if download else MATERIAL_COLUMNS
    cursor.execute(
        f"SELECT {columns} FROM materials m WHERE m.course_id = %s AND m.id = %s AND {condition}"
        + (" FOR UPDATE" if lock else ""),
        (course_id, material_id, user.id),
    )
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="资料不存在")
    return row


def can_manage(row: dict, user: CurrentUser) -> bool:
    expected_visibility = "course" if user.role == "teacher" else "private"
    return row["visibility"] == expected_visibility and row["uploader_id"] == user.id


def material_response(row: dict, user: CurrentUser) -> Material:
    return Material(**row, can_manage=can_manage(row, user))


def require_manage(row: dict, user: CurrentUser) -> None:
    if not can_manage(row, user):
        raise HTTPException(status_code=403, detail="你没有权限修改或删除这份资料")


class MaterialQuery(BaseModel):
    q: SearchText = ""
    visibility: Literal["all", "course", "private"] = "all"
    limit: PageSize = 30
    offset: PageOffset = 0


MaterialFilters = Annotated[MaterialQuery, Query()]


class MaterialStats(BaseModel):
    material_count: int
    public_count: int
    private_count: int


class MaterialOverview(BaseModel):
    items: list[Material]
    stats: MaterialStats


def material_results(
    course_id: int, db: Database, user: CurrentUser, filters: MaterialQuery, *, include_stats: bool = False,
):
    clauses = ["m.course_id = %s", material_visibility(user)]
    params = [course_id, user.id]
    if keyword := filters.q.strip():
        clauses.append("(LOCATE(%s, m.title) > 0 OR LOCATE(%s, m.file_name) > 0)")
        params.extend((keyword, keyword))
    if filters.visibility != "all":
        clauses.append("m.visibility = %s")
        params.append(filters.visibility)
    matching = " FROM materials m WHERE " + " AND ".join(clauses)
    with transaction(db, snapshot=True) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"SELECT {MATERIAL_COLUMNS}{matching} ORDER BY m.id DESC LIMIT %s OFFSET %s",
            (*params, filters.limit, filters.offset),
        )
        items = [material_response(row, user) for row in cursor.fetchall()]
        if not include_stats:
            return items
        cursor.execute(
            """SELECT COUNT(*) AS material_count,
                      COUNT(CASE WHEN m.visibility = 'course' THEN 1 END) AS public_count,
                      COUNT(CASE WHEN m.visibility = 'private' THEN 1 END) AS private_count"""
            + matching,
            tuple(params),
        )
        return MaterialOverview(items=items, stats=MaterialStats.model_validate(cursor.fetchone()))


@router.get("", response_model=list[Material])
def list_materials(
    course_id: int, db: Database, user: CurrentUser, response: Response, filters: MaterialFilters,
):
    response.headers.update(NO_CACHE)
    return material_results(course_id, db, user, filters)


@router.get("/overview", response_model=MaterialOverview)
def material_overview(
    course_id: int, db: Database, user: CurrentUser, response: Response, filters: MaterialFilters,
):
    response.headers.update(NO_CACHE)
    return material_results(course_id, db, user, filters, include_stats=True)


@router.post("", status_code=201, response_model=Material)
def create_material(course_id: int, db: Database, user: CurrentUser, title: Title, file: UploadFile):
    title = clean_title(title)
    upload = read_file(file)
    visibility = "course" if user.role == "teacher" else "private"
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user, write=True, creating=True)
        cursor.execute(
            """INSERT INTO materials
                (course_id, uploader_id, title, visibility, file_name, media_type, file_size, file_data)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (course_id, user.id, title, visibility, *upload),
        )
        row = visible_material(cursor, course_id, cursor.lastrowid, user)
    notify_indexer()
    return material_response(row, user)


@router.put("/{material_id}", response_model=Material)
def update_material(
    course_id: int, material_id: int, db: Database, user: CurrentUser,
    title: Title, file: Annotated[UploadFile | None, File()] = None,
):
    title = clean_title(title)
    upload = read_file(file) if file is not None else None
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user, write=True)
        require_manage(visible_material(cursor, course_id, material_id, user, lock=True), user)
        if upload is None:
            cursor.execute(
                "UPDATE materials SET title = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (title, material_id),
            )
        else:
            cursor.execute("DELETE FROM document_chunks WHERE material_id = %s", (material_id,))
            cursor.execute(
                """UPDATE materials SET title = %s, file_name = %s, media_type = %s,
                    file_size = %s, file_data = %s,
                    file_revision = file_revision + 1, indexed_revision = NULL, indexed_document = NULL,
                    index_status = 'pending', index_token = NULL, index_started_at = NULL,
                    updated_at = CURRENT_TIMESTAMP WHERE id = %s""",
                (title, *upload, material_id),
            )
        row = visible_material(cursor, course_id, material_id, user)
    if upload is not None:
        notify_indexer()
    return material_response(row, user)


@router.post("/{material_id}/reindex", response_model=Material, status_code=202)
def retry_index(course_id: int, material_id: int, db: Database, user: CurrentUser):
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user, write=True)
        row = visible_material(cursor, course_id, material_id, user, lock=True)
        require_manage(row, user)
        if row["index_status"] != "failed":
            raise HTTPException(status_code=409, detail="仅索引失败的资料可以重试")
        cursor.execute("UPDATE materials SET index_status = 'pending', indexed_revision = NULL WHERE id = %s",
                       (material_id,))
        row = visible_material(cursor, course_id, material_id, user)
    notify_indexer()
    return material_response(row, user)


@router.delete("/{material_id}", status_code=204)
def delete_material(course_id: int, material_id: int, db: Database, user: CurrentUser):
    with transaction(db) as cursor:
        require_course_access(cursor, course_id, user, write=True)
        require_manage(visible_material(cursor, course_id, material_id, user, lock=True), user)
        cursor.execute("DELETE FROM document_chunks WHERE material_id = %s", (material_id,))
        cursor.execute("DELETE FROM materials WHERE id = %s", (material_id,))
    return Response(status_code=204)


@router.get("/{material_id}/download", response_class=Response)
def download_material(course_id: int, material_id: int, db: Database, user: CurrentUser):
    with transaction(db, snapshot=True) as cursor:
        require_course_access(cursor, course_id, user)
        row = visible_material(cursor, course_id, material_id, user, download=True)
    if not row["file_name"] or row["file_data"] is None:
        raise HTTPException(status_code=404, detail="此资料尚无附件")
    return Response(
        row["file_data"],
        media_type=row["media_type"],
        headers={
            **NO_CACHE,
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(row['file_name'], safe='')}",
        },
    )


class Passage(BaseModel):
    location: str
    before: str
    highlight: str
    after: str


@router.get("/{material_id}/passage", response_model=Passage)
def passage(course_id: int, material_id: int, db: Database, user: CurrentUser, response: Response,
            file_revision: Annotated[int, Query(ge=1)], position: Annotated[int, Query(ge=0)],
            sentence_start: Annotated[int | None, Query(ge=0, lt=MAX_TEXT_LENGTH)] = None,
            sentence_end: Annotated[int | None, Query(gt=0, le=MAX_TEXT_LENGTH)] = None):
    response.headers.update(NO_CACHE)
    with transaction(db, snapshot=True) as cursor:
        require_course_access(cursor, course_id, user)
        cursor.execute(
            f"""SELECT m.file_name, {DOCUMENT_COLUMNS}, m.file_revision, m.indexed_revision, m.index_status, d.content
                FROM materials m LEFT JOIN document_chunks d ON d.material_id = m.id AND d.position = %s
                WHERE m.course_id = %s AND m.id = %s AND {material_visibility(user)}""",
            (position, course_id, material_id, user.id),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="资料不存在")
        if (row["file_revision"] != file_revision or row["indexed_revision"] != file_revision
                or row["index_status"] != "ready"):
            raise HTTPException(status_code=409, detail="引用资料已变化，请重新提问")
        if not row["content"]:
            raise HTTPException(status_code=404, detail="引用片段不存在")

    try:
        return Document.from_row(row).passage(row["file_name"], position, row["content"],
                                               sentence_start, sentence_end)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="无法定位这段原文，请下载附件查看") from exc
