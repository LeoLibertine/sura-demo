import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.database import close_db, connect_db

# Configure logging
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper()),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # STARTUP
    logger.info("Starting %s", settings.app_name)
    await connect_db()
    yield
    # SHUTDOWN
    logger.info("Shutting down %s", settings.app_name)
    await close_db()
    logger.info("Shutdown complete")


app = FastAPI(
    title="SURA Siniestros — Vector Search Demo",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret)

# Static files
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Routers
from app.routers import frontend, sura_demo

app.include_router(sura_demo.router, prefix="/api/sura-demo", tags=["SURA Demo"])
app.include_router(frontend.router, tags=["Frontend"])
