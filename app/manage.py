import argparse
from getpass import getpass
from pathlib import Path
from time import monotonic, sleep

import pymysql
from pydantic import TypeAdapter, ValidationError

from app.auth import DisplayName, Username, hash_password
from app.db import DATABASE_NAME, connect

SCHEMA_FILE = Path(__file__).resolve().parents[1] / "sql" / "schema.sql"

# Add missing material columns when upgrading an existing database.
MATERIAL_FILE_COLUMNS = {
    "file_name": "VARCHAR(255)",
    "media_type": "VARCHAR(120)",
    "file_size": "INT",
    "file_data": "MEDIUMBLOB",
    "file_revision": "BIGINT NOT NULL DEFAULT 1",
    "indexed_revision": "BIGINT",
    "indexed_document": "MEDIUMTEXT",
    "index_status": "VARCHAR(16) NOT NULL DEFAULT 'pending'",
    "index_token": "CHAR(32)",
    "index_started_at": "DATETIME",
    "updated_at": "DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP",
}


def wait_for_seekdb():
    deadline = monotonic() + 30
    while True:
        try:
            return connect(None)
        except pymysql.OperationalError as exc:
            if exc.args[0] not in {2003, 2013}:
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            sleep(min(1, remaining))


def init_db() -> None:
    with wait_for_seekdb() as db, db.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{DATABASE_NAME}` CHARACTER SET utf8mb4")
    with connect() as db, db.cursor() as cursor:
        for statement in SCHEMA_FILE.read_text(encoding="utf-8").split(";"):
            if statement.strip():
                cursor.execute(statement)
        cursor.execute("SHOW COLUMNS FROM users LIKE 'auth_version'")
        if cursor.fetchone() is None:
            cursor.execute("ALTER TABLE users ADD COLUMN auth_version BIGINT NOT NULL DEFAULT 0")
        cursor.execute("SHOW COLUMNS FROM materials")
        existing_columns = {row["Field"] for row in cursor.fetchall()}
        additions = [
            f"ADD COLUMN {name} {definition}"
            for name, definition in MATERIAL_FILE_COLUMNS.items() if name not in existing_columns
        ]
        if additions:
            cursor.execute("ALTER TABLE materials " + ", ".join(additions))
        cursor.execute("SHOW INDEX FROM materials")
        if not any(row["Key_name"] == "idx_materials_index_queue" for row in cursor.fetchall()):
            cursor.execute("CREATE INDEX idx_materials_index_queue ON materials (index_status, index_started_at, id)")
        # Reuse previous indexes, including attachments already processed without extractable text.
        cursor.execute(
            """UPDATE materials m SET index_status = CASE
                   WHEN file_name IS NULL OR file_data IS NULL THEN 'no_text'
                   WHEN EXISTS (SELECT 1 FROM document_chunks d WHERE d.material_id = m.id) THEN 'ready'
                   ELSE 'no_text' END
               WHERE index_status = 'pending' AND
                   (file_name IS NULL OR file_data IS NULL OR indexed_revision = file_revision)"""
        )
    print(f"{DATABASE_NAME} 初始化完成，共六张业务表。")


def create_user(username: str, role: str, display_name: str) -> None:
    try:
        username = TypeAdapter(Username).validate_python(username)
    except ValidationError as exc:
        raise SystemExit("用户名须为 3–64 个小写字母、数字或 ._-") from exc
    try:
        display_name = TypeAdapter(DisplayName).validate_python(display_name)
    except ValidationError as exc:
        raise SystemExit("显示名称须为 1–80 个字符。") from exc
    password = getpass("密码（8–128 字符）: ")
    if not 8 <= len(password) <= 128:
        raise SystemExit("密码须为 8–128 个字符。")
    if password != getpass("确认密码: "):
        raise SystemExit("两次输入的密码不同。")
    try:
        with connect() as db, db.cursor() as cursor:
            cursor.execute(
                "INSERT INTO users (username, password_hash, display_name, role) VALUES (%s, %s, %s, %s)",
                (username, hash_password(password), display_name, role),
            )
    except pymysql.IntegrityError as exc:
        if exc.args[0] != 1062:
            raise
        raise SystemExit("用户名已存在。") from exc
    print(f"已创建账号 {username}（{role}）。")


def main() -> None:
    parser = argparse.ArgumentParser(description="课程系统管理工具")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="创建数据库和六张业务表")
    create = commands.add_parser("create-user", help="创建教师或学生账号")
    create.add_argument("username")
    create.add_argument("role", choices=["teacher", "student"])
    create.add_argument("display_name")
    args = parser.parse_args()

    try:
        if args.command == "init-db":
            init_db()
        else:
            create_user(args.username, args.role, args.display_name)
    except pymysql.OperationalError as exc:
        messages = {
            1045: "SeekDB 拒绝登录。请检查 COURSE_KB_DB_USER 和 COURSE_KB_DB_PASSWORD。",
            1049: "课程数据库不存在，请先运行 python -m app.manage init-db。",
            2003: "无法连接 SeekDB。请检查服务是否启动及 COURSE_KB_DB_HOST、COURSE_KB_DB_PORT。",
            2013: "SeekDB 连接中断。请确认数据库已就绪后重试。",
        }
        if exc.args[0] not in messages:
            raise
        raise SystemExit(messages[exc.args[0]]) from exc


if __name__ == "__main__":
    main()
