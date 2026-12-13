from fastapi import HTTPException
from pymysql.cursors import DictCursor

from app.auth import User


def active_enrollment(cursor: DictCursor, course_id: int, student_id: int, *, lock: bool) -> bool:
    cursor.execute(
        "SELECT active FROM enrollments WHERE student_id = %s AND course_id = %s"
        + (" LOCK IN SHARE MODE" if lock else ""),
        (student_id, course_id),
    )
    row = cursor.fetchone()
    return bool(row and row["active"])


def require_course_access(cursor: DictCursor, course_id: int, user: User, *,
                          write: bool = False, creating: bool = False) -> None:
    # The teacher is immutable. Only the first upload can race deletion of an empty course.
    cursor.execute(
        "SELECT teacher_id FROM courses WHERE id = %s"
        + (" LOCK IN SHARE MODE" if creating and user.role == "teacher" else ""),
        (course_id,),
    )
    course = cursor.fetchone()
    if not course:
        raise HTTPException(status_code=404, detail="课程不存在")
    if user.role == "teacher":
        if course["teacher_id"] != user.id:
            raise HTTPException(status_code=403, detail="只能管理自己负责的课程")
    elif not active_enrollment(cursor, course_id, user.id, lock=write):
        raise HTTPException(status_code=403, detail="选课后才能访问该课程的资料")


def material_visibility(user: User) -> str:
    """Return the visibility clause for a query that aliases materials as m."""
    if user.role == "teacher":
        return "m.visibility = 'course' AND m.uploader_id = %s"
    return """
        ((m.visibility = 'course' AND m.uploader_id = (
            SELECT owner.teacher_id FROM courses owner WHERE owner.id = m.course_id
        )) OR (m.visibility = 'private' AND m.uploader_id = %s))
    """
