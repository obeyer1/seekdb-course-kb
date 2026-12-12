import os
from contextlib import contextmanager
from typing import Annotated

import pymysql
from fastapi import Depends
from pymysql.connections import Connection
from pymysql.cursors import DictCursor

DATABASE_NAME = "course_kb"


def connect(database: str | None = DATABASE_NAME) -> Connection:
    return pymysql.connect(
        host=os.getenv("COURSE_KB_DB_HOST", "127.0.0.1"),
        port=int(os.getenv("COURSE_KB_DB_PORT", "2881")),
        user=os.getenv("COURSE_KB_DB_USER", "root"),
        password=os.getenv("COURSE_KB_DB_PASSWORD", ""),
        unix_socket=os.getenv("COURSE_KB_DB_SOCKET") or None,
        database=database,
        charset="utf8mb4",
        binary_prefix=True,
        autocommit=True,
        cursorclass=DictCursor,
        connect_timeout=5,
        read_timeout=10,
        write_timeout=10,
        init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
    )


def request_connection():
    with connect() as connection:
        yield connection


@contextmanager
def transaction(connection: Connection):
    connection.begin()
    try:
        with connection.cursor() as cursor:
            yield cursor
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


Database = Annotated[Connection, Depends(request_connection)]
