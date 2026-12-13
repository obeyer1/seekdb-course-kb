CREATE TABLE IF NOT EXISTS users (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    username VARCHAR(64) NOT NULL UNIQUE,
    password_hash VARCHAR(128) NOT NULL,
    auth_version BIGINT NOT NULL DEFAULT 0,
    display_name VARCHAR(80) NOT NULL,
    role VARCHAR(16) NOT NULL,
    CHECK (role IN ('teacher', 'student'))
);

CREATE TABLE IF NOT EXISTS courses (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    teacher_id BIGINT NOT NULL,
    title VARCHAR(120) NOT NULL,
    description TEXT NOT NULL,
    capacity INT NOT NULL,
    CHECK (capacity BETWEEN 1 AND 10000),
    FOREIGN KEY (teacher_id) REFERENCES users(id),
    INDEX idx_courses_teacher (teacher_id)
);

CREATE TABLE IF NOT EXISTS enrollments (
    student_id BIGINT NOT NULL,
    course_id BIGINT NOT NULL,
    active BOOLEAN NOT NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (student_id, course_id),
    FOREIGN KEY (student_id) REFERENCES users(id),
    FOREIGN KEY (course_id) REFERENCES courses(id),
    INDEX idx_enrollments_course_active (course_id, active, student_id)
);

CREATE TABLE IF NOT EXISTS materials (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    course_id BIGINT NOT NULL,
    uploader_id BIGINT NOT NULL,
    title VARCHAR(200) NOT NULL,
    visibility VARCHAR(16) NOT NULL,
    file_name VARCHAR(255),
    media_type VARCHAR(120),
    file_size INT,
    file_data MEDIUMBLOB,
    file_revision BIGINT NOT NULL DEFAULT 1,
    indexed_revision BIGINT,
    indexed_document MEDIUMTEXT,
    index_status VARCHAR(16) NOT NULL DEFAULT 'pending',
    index_token CHAR(32),
    index_started_at DATETIME,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (visibility IN ('course', 'private')),
    FOREIGN KEY (course_id) REFERENCES courses(id),
    FOREIGN KEY (uploader_id) REFERENCES users(id),
    INDEX idx_materials_course_visibility (course_id, visibility, uploader_id),
    INDEX idx_materials_index_queue (index_status, index_started_at, id)
);

CREATE TABLE IF NOT EXISTS document_chunks (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    material_id BIGINT NOT NULL,
    position INT NOT NULL,
    content TEXT NOT NULL,
    embedding VECTOR(384) NOT NULL,
    CHECK (position >= 0),
    UNIQUE (material_id, position),
    FOREIGN KEY (material_id) REFERENCES materials(id)
);

CREATE TABLE IF NOT EXISTS qa_history (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    student_id BIGINT NOT NULL,
    course_id BIGINT NOT NULL,
    question VARCHAR(500) NOT NULL,
    answer TEXT NOT NULL,
    index_notice VARCHAR(255),
    source_refs TEXT NOT NULL,
    citation_numbers VARCHAR(64) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id, course_id) REFERENCES enrollments(student_id, course_id),
    INDEX idx_qa_student_course (student_id, course_id, id)
);
