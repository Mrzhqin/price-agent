"""FastAPI 入口。启动：uvicorn app.main:app --reload"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import settings
from .routers.chat import router as chat_router

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

app = FastAPI(
    title="DSH · 比价 agent",
    description="最小形态 agent：web_search + web_fetch + 跨平台比价",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(chat_router)


@app.get("/health")
async def health() -> dict:
    """健康检查 + 当前运行模式，部署完先打这个确认服务活着。"""
    return {
        "status": "ok",
        "mode": "rule" if (settings.force_mock or not settings.llm_api_key) else "llm",
        "model": settings.llm_model if settings.llm_api_key else None,
    }


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
