import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.database import atlas_available, get_atlas_db

logger = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


@router.get("/", response_class=HTMLResponse)
async def root(request: Request):
    """Redirige al dashboard de siniestros SURA."""
    return await sura_demo_dashboard(request)


@router.get("/sura-demo", response_class=HTMLResponse)
async def sura_demo_dashboard(request: Request):
    """Dashboard SURA Colombia — showcase MongoDB Atlas Vector Search."""
    assistant_id = ""
    if atlas_available():
        adb = get_atlas_db()
        biz = await adb.sura_businesses.find_one({"slug": "sura"})
        assistant_id = (biz or {}).get("vapi_assistant_id", "")
    return templates.TemplateResponse(
        "sura_demo.html",
        {
            "request": request,
            "vapi_public_key": settings.vapi_public_key,
            "vapi_assistant_id": assistant_id,
            "cache_bust": int(time.time() // 60),
        },
    )
