"""FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import health, securities
from app.chatbot import router as chat_router
from app.core.config import get_settings
from app.core.db import close_engine, init_engine
from app.core.redis import close_client

settings = get_settings()
logging.basicConfig(level=settings.log_level,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    yield
    await close_engine()
    await close_client()


app = FastAPI(
    title="StockGPT API",
    version="2.0.0",
    description="Read-mostly API over a forecasting pipeline. "
                "Never trains a model; never calls a data vendor.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,   # explicit allowlist, never "*"
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if settings.is_prod:
        response.headers["Strict-Transport-Security"] = \
            "max-age=63072000; includeSubDomains; preload"
    return response


app.include_router(health.router)
app.include_router(securities.router)
app.include_router(chat_router.router)


@app.get("/")
async def root():
    return {"service": "stockgpt", "docs": "/docs", "health": "/api/health"}
