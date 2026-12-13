from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.auth import Student
from app.courses import (
    Course,
    CourseFilters,
    CourseOverview,
    count_active_enrollments,
    course_overview,
    course_rows,
    lock_course,
)
from app.db import Database, transaction

router = APIRouter(tags=["选退课"])


class EnrollmentState(BaseModel):
    course_id: int
    student_id: int
    active: bool


@router.get("/me/courses", response_model=list[Course])
def my_courses(db: Database, student: Student, filters: CourseFilters, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return course_rows(db, student, filters, selected_only=True)


@router.get("/me/courses/overview", response_model=CourseOverview)
def my_course_overview(db: Database, student: Student, filters: CourseFilters, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return course_overview(db, student, filters, selected_only=True)


@router.post("/courses/{course_id}/enrollment", response_model=EnrollmentState)
def enroll(course_id: int, db: Database, student: Student):
    with transaction(db) as cursor:
        course = lock_course(cursor, course_id)
        key = (student.id, course_id)
        cursor.execute("SELECT active FROM enrollments WHERE student_id = %s AND course_id = %s", key)
        previous = cursor.fetchone()
        if previous and previous["active"]:
            raise HTTPException(status_code=409, detail="你已选过该课程")
        if count_active_enrollments(cursor, course_id) >= course["capacity"]:
            raise HTTPException(status_code=409, detail="课程已满")
        if previous is None:
            cursor.execute(
                "INSERT INTO enrollments (student_id, course_id, active) VALUES (%s, %s, TRUE)",
                key,
            )
        else:
            cursor.execute(
                """UPDATE enrollments SET active = TRUE, updated_at = CURRENT_TIMESTAMP
                   WHERE student_id = %s AND course_id = %s""",
                key,
            )
    return EnrollmentState(course_id=course_id, student_id=student.id, active=True)


@router.delete("/courses/{course_id}/enrollment", response_model=EnrollmentState)
def withdraw(course_id: int, db: Database, student: Student):
    # Releasing a seat cannot exceed capacity. Only serialize on this student's row.
    with db.cursor() as cursor:
        cursor.execute(
            """UPDATE enrollments SET active = FALSE, updated_at = CURRENT_TIMESTAMP
               WHERE student_id = %s AND course_id = %s AND active = TRUE""",
            (student.id, course_id),
        )
        if cursor.rowcount != 1:
            cursor.execute("SELECT 1 FROM courses WHERE id = %s", (course_id,))
            if not cursor.fetchone():
                raise HTTPException(status_code=404, detail="课程不存在")
            raise HTTPException(status_code=409, detail="你当前未选该课程")
    return EnrollmentState(course_id=course_id, student_id=student.id, active=False)
