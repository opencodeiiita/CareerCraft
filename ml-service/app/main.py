from contextlib import asynccontextmanager
import logging
import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api import resume,health,cover_letter
from app.services.semantic_skill_matcher import preload_model

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    loaded = preload_model()
    if loaded:
        logger.info("Semantic similarity model preloaded on startup.")
    else:
        logger.warning(
            "Semantic similarity model unavailable; falling back to keyword-only scoring."
        )
    yield


app = FastAPI(title = "CareerCraft ML Service", lifespan=lifespan)

# Allow all origins for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/health", tags=["System"])
app.include_router(resume.router, prefix="/resume", tags=["Extraction"])
app.include_router(cover_letter.router, prefix="/cover-letter", tags=["Cover Letter"])

@app.get("/")
async def root():
    return {"message": "ML Service is running"}