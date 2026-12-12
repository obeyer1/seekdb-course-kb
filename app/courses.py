from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field, StringConstraints
from pymysql.cursors import DictCursor

from app.auth import CurrentUser, Teacher, User
from app.db import Database, transaction
from app.material_access import material_visibility

router = APIRouter(prefix="/courses", tags=["课程"])

PageSize = Annotated[int, Query(ge=1, le=100)]
PageOffset = Annotated[int, Query(ge=0)]
SearchText = Annotated[str, Field(max_length=120)]


class CourseQuery(BaseModel):
    q: SearchText = ""
    seats: Literal["all", "open", "full"] = "all"
    limit: PageSize = 30
    offset: PageOffset = 0


CourseFilters = Annotated[CourseQuery, Query()]



class CourseInput(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=6000)] = ""
    capacity: int = Field(ge=1, le=10000, strict=True)


class Course(CourseInput):
    id: int
    teacher_id: int
    teacher_name: str
    enrolled_count: int
    is_enrolled: bool
    visible_material_count: int


class CourseStats(BaseModel):
    course_count: int
    enrollment_count: int
    material_count: int


class CourseOverview(BaseModel):
    items: list[Course]
    stats: CourseStats


def course_query(user: User) -> tuple[str, tuple]:
    student_id = user.id if user.role == "student" else None
    access = "viewer.student_id IS NOT NULL" if user.role == "student" else "c.teacher_id = %s"
    params = (user.id, student_id) if user.role == "student" else (user.id, user.id, student_id)
    return f"""
        SELECT c.id, c.title, c.description, c.capacity, c.teacher_id,
               t.display_name AS teacher_name,
               (SELECT COUNT(*) FROM enrollments e
                WHERE e.course_id = c.id AND e.active = TRUE) AS enrolled_count,
               (viewer.student_id IS NOT NULL) AS is_enrolled,
               (SELECT COUNT(*) FROM materials m
                WHERE m.course_id = c.id AND {access} AND {material_visibility(user)}
               ) AS visible_material_count
        FROM courses c JOIN users t ON t.id = c.teacher_id
        LEFT JOIN enrollments viewer
            ON viewer.course_id = c.id AND viewer.student_id = %s AND viewer.active = TRUE
    """, params


def course_details(cursor: DictCursor, course_id: int, user: User) -> dict:
    sql, params = course_query(user)
    cursor.execute(sql + " WHERE c.id = %s", (*params, course_id))
    course = cursor.fetchone()
    if course is None:
        raise HTTPException(status_code=404, detail="课程不存在")
    return course


def filtered_courses(user: User, filters: CourseQuery, selected_only: bool) -> tuple[str, tuple]:
    sql, base_params = course_query(user)
    clauses = []
    params = list(base_params)
    if user.role == "teacher":
        clauses.append("c.teacher_id = %s")
        params.append(user.id)
    if selected_only:
        clauses.append("viewer.student_id IS NOT NULL")
    if keyword := filters.q.strip():
        clauses.append("(LOCATE(%s, c.title) > 0 OR LOCATE(%s, t.display_name) > 0)")
        params.extend((keyword, keyword))
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    seat_clause = {"all": "TRUE", "open": "enrolled_count < capacity", "full": "enrolled_count >= capacity"}
    return f"WITH matching AS (SELECT * FROM ({sql}) AS courses_found WHERE {seat_clause[filters.seats]})", tuple(params)


def course_rows(db: Database, user: User, filters: CourseQuery, *, selected_only: bool = False):
    sql, params = filtered_courses(user, filters, selected_only)
    with db.cursor() as cursor:
        cursor.execute(
            sql + " SELECT * FROM matching ORDER BY id LIMIT %s OFFSET %s",
            (*params, filters.limit, filters.offset),
        )
        return cursor.fetchall()


def course_overview(db: Database, user: User, filters: CourseQuery, *, selected_only: bool = False):
    sql, params = filtered_courses(user, filters, selected_only)
    with db.cursor() as cursor:
        cursor.execute(
            sql + """,
                page_rows AS (SELECT * FROM matching ORDER BY id LIMIT %s OFFSET %s),
                summary AS (
                    SELECT COUNT(*) AS course_count,
                           COALESCE(SUM(enrolled_count), 0) AS enrollment_count,
                           COALESCE(SUM(visible_material_count), 0) AS material_count
                    FROM matching
                )
                SELECT summary.*, page_rows.*
                FROM summary LEFT JOIN page_rows ON TRUE
                ORDER BY page_rows.id
            """,
            (*params, filters.limit, filters.offset),
        )
        rows = cursor.fetchall()
    return CourseOverview(
        items=[Course.model_validate(row) for row in rows if row["id"] is not None],
        stats=CourseStats.model_validate(rows[0]),
    )


def lock_course(cursor: DictCursor, course_id: int) -> dict:
    # Capacity changes, deletion, enrollment, and withdrawal lock the same row first.
    cursor.execute("SELECT id, teacher_id, capacity FROM courses WHERE id = %s FOR UPDATE", (course_id,))
    course = cursor.fetchone()
    if course is None:
        raise HTTPException(status_code=404, detail="课程不存在")
    return course


def require_owner(course: dict, teacher: User) -> None:
    if course["teacher_id"] != teacher.id:
        raise HTTPException(status_code=403, detail="只能管理自己负责的课程")


def count_active_enrollments(cursor: DictCursor, course_id: int) -> int:
    cursor.execute(
        "SELECT COUNT(*) AS total FROM enrollments WHERE course_id = %s AND active = TRUE",
        (course_id,),
    )
    return cursor.fetchone()["total"]


@router.get("", response_model=list[Course])
def list_courses(db: Database, user: CurrentUser, filters: CourseFilters, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return course_rows(db, user, filters)


@router.get("/overview", response_model=CourseOverview)
def get_course_overview(db: Database, user: CurrentUser, filters: CourseFilters, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return course_overview(db, user, filters)


@router.get("/{course_id}", response_model=Course)
def get_course(course_id: int, db: Database, user: CurrentUser, response: Response):
    with db.cursor() as cursor:
        course = course_details(cursor, course_id, user)
    if user.role == "teacher":
        require_owner(course, user)
    response.headers["Cache-Control"] = "private, no-store"
    return course


@router.post("", response_model=Course, status_code=201)
def create_course(body: CourseInput, db: Database, teacher: Teacher):
    with transaction(db) as cursor:
        cursor.execute(
            "INSERT INTO courses (teacher_id, title, description, capacity) VALUES (%s, %s, %s, %s)",
            (teacher.id, body.title, body.description, body.capacity),
        )
        return course_details(cursor, cursor.lastrowid, teacher)


@router.put("/{course_id}", response_model=Course)
def update_course(course_id: int, body: CourseInput, db: Database, teacher: Teacher):
    with transaction(db) as cursor:
        course = lock_course(cursor, course_id)
        require_owner(course, teacher)
        if body.capacity < count_active_enrollments(cursor, course_id):
            raise HTTPException(status_code=409, detail="课程容量不能低于当前选课人数")
        cursor.execute(
            "UPDATE courses SET title = %s, description = %s, capacity = %s WHERE id = %s",
            (body.title, body.description, body.capacity, course_id),
        )
        return course_details(cursor, course_id, teacher)


@router.delete("/{course_id}", status_code=204)
def delete_course(course_id: int, db: Database, teacher: Teacher):
    with transaction(db) as cursor:
        course = lock_course(cursor, course_id)
        require_owner(course, teacher)
        cursor.execute(
            """SELECT EXISTS(SELECT 1 FROM enrollments WHERE course_id = %s)
                   OR EXISTS(SELECT 1 FROM materials WHERE course_id = %s) AS has_history""",
            (course_id, course_id),
        )
        if cursor.fetchone()["has_history"]:
            raise HTTPException(status_code=409, detail="课程已有选课记录或资料，无法删除")
        cursor.execute("DELETE FROM courses WHERE id = %s", (course_id,))
    return Response(status_code=204)
