"""
Cliente Voyage AI Multimodal-3 para embeddings de imágenes + texto.

Voyage Multimodal-3 (Voyage es parte de MongoDB desde Oct 2024):
- 1024 dimensiones, cosine similarity
- Procesa imágenes (URL o base64) y texto en el mismo vector space
- Útil para vector search híbrido en MongoDB Atlas

Doc: https://docs.voyageai.com/reference/multimodal-embeddings-api
"""
import logging
from typing import Literal

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

VOYAGE_BASE = "https://api.voyageai.com/v1"
VOYAGE_TIMEOUT = 60.0


async def _post(payload: dict) -> dict:
    if not settings.voyage_api_key:
        raise RuntimeError("VOYAGE_API_KEY no configurada en .env")
    async with httpx.AsyncClient(timeout=VOYAGE_TIMEOUT) as client:
        r = await client.post(
            f"{VOYAGE_BASE}/multimodalembeddings",
            headers={
                "Authorization": f"Bearer {settings.voyage_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        if r.status_code != 200:
            logger.error("Voyage error %s: %s", r.status_code, r.text[:500])
            r.raise_for_status()
        return r.json()


async def embed_image_urls(
    urls: list[str],
    input_type: Literal["document", "query"] = "document",
) -> list[list[float]]:
    """Genera embeddings multimodales para una lista de URLs de imágenes.

    Voyage descarga la imagen, la convierte a embeddings 1024-dim. El orden
    devuelto se preserva (alineado con `urls`).
    """
    if not urls:
        return []
    payload = {
        "inputs": [
            {"content": [{"type": "image_url", "image_url": url}]}
            for url in urls
        ],
        "model": settings.voyage_multimodal_model,
        "input_type": input_type,
    }
    data = await _post(payload)
    # API devuelve "data" lista; cada item tiene "index" para preservar orden
    items = sorted(data["data"], key=lambda x: x["index"])
    return [item["embedding"] for item in items]


async def embed_image_base64(
    images_b64: list[str],
    mime_type: str = "image/jpeg",
    input_type: Literal["document", "query"] = "document",
) -> list[list[float]]:
    """Genera embeddings para imágenes en base64 (sin data: prefix).

    Útil cuando el usuario sube una foto en vivo durante la demo — la enviamos
    a Voyage sin tener que volver a subirla a un host público primero.
    """
    if not images_b64:
        return []
    payload = {
        "inputs": [
            {"content": [{"type": "image_base64",
                          "image_base64": f"data:{mime_type};base64,{b64}"}]}
            for b64 in images_b64
        ],
        "model": settings.voyage_multimodal_model,
        "input_type": input_type,
    }
    data = await _post(payload)
    items = sorted(data["data"], key=lambda x: x["index"])
    return [item["embedding"] for item in items]


async def embed_text(text: str, input_type: Literal["document", "query"] = "query") -> list[float]:
    """Genera embedding multimodal para texto puro (útil para búsqueda híbrida).

    Mismo espacio vectorial que las imágenes → habilita queries cruzadas
    ('busca claims donde el cliente describió daño frontal severo').
    """
    payload = {
        "inputs": [{"content": [{"type": "text", "text": text}]}],
        "model": settings.voyage_multimodal_model,
        "input_type": input_type,
    }
    data = await _post(payload)
    return data["data"][0]["embedding"]
