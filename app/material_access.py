from app.auth import User


def material_visibility(user: User) -> str:
    """Return the visibility clause for a query that aliases materials as m."""
    if user.role == "teacher":
        return "m.visibility = 'course' AND m.uploader_id = %s"
    return """
        ((m.visibility = 'course' AND m.uploader_id = (
            SELECT owner.teacher_id FROM courses owner WHERE owner.id = m.course_id
        )) OR (m.visibility = 'private' AND m.uploader_id = %s))
    """
