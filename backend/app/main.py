import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.github import router as github_router
from app.api.intelligence import router as intelligence_router
from app.api.repositories import router as repository_router

app = FastAPI(
    title="BugScope AI",
    description="AI-assisted historical bug investigation system",
    version="0.1.0"
)

cors_origins_env = os.getenv("BUGSCOPE_CORS_ORIGINS")
cors_origins = [
    origin.strip()
    for origin in (
        cors_origins_env or "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if origin.strip()
]
cors_origin_regex = (
    None
    if cors_origins_env
    else r"^https?://(localhost|127\.0\.0\.1|\[::1\]|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)(:\d+)?$"
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=cors_origin_regex,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)

app.include_router(repository_router)
app.include_router(github_router)
app.include_router(intelligence_router)

@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "service": "BugScope AI"
    }
