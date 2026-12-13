from contextlib import asynccontextmanager
from pathlib import Path

import pymysql
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import auth, courses, enrollments, materials, rag
from app.db import Database
from app.indexing import indexing_worker


@asynccontextmanager
async def lifespan(_: FastAPI):
    auth.jwt_secret()
    with indexing_worker():
        yield


app = FastAPI(
    title="SeekDB 智能课程管理与学习知识库",
    version="0.3.0",
    lifespan=lifespan,
)
app.include_router(auth.router)
app.include_router(courses.router)
app.include_router(enrollments.router)
app.include_router(materials.router)
app.include_router(rag.router)

WEB_DIRECTORY = Path(__file__).resolve().with_name("web")
app.mount("/assets", StaticFiles(directory=WEB_DIRECTORY), name="assets")


@app.get("/", include_in_schema=False)
def workspace():
    return FileResponse(
        WEB_DIRECTORY / "index.html",
        headers={
            "Cache-Control": "no-cache",
            "Content-Security-Policy": (
                "default-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'"
            ),
        },
    )



@app.exception_handler(pymysql.OperationalError)
async def database_unavailable(_: Request, exc: pymysql.OperationalError):
    if exc.args[0] in {1205, 1213}:
        return JSONResponse(status_code=503, content={"detail": "数据库操作繁忙，请重试"})
    return JSONResponse(status_code=503, content={"detail": "数据库暂时不可用"})


@app.get("/health", tags=["运行状态"])
def health(db: Database):
    with db.cursor() as cursor:
        cursor.execute("SELECT 1 AS ok")
        if cursor.fetchone()["ok"] != 1:
            raise HTTPException(status_code=503, detail="数据库健康检查失败")
    return {"status": "ok", "database": "seekdb"}
