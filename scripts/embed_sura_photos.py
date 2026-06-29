#!/usr/bin/env python3
"""
Genera embeddings Voyage Multimodal-3 para todas las fotos SURA sin embedding.

Estrategia:
- Lee de sura_claim_photos las fotos con embedding=None.
- Deduplica por image_url (varias fotos comparten URL — eso es intencional para
  habilitar la demo de fraude por similitud, ver seed_sura.py).
- Procesa en batches pequeños (Voyage permite ~10 inputs/request).
- Reusa el embedding entre fotos que comparten URL → 1 llamada API por URL única.

Uso:
    python scripts/embed_sura_photos.py                 # solo pendientes
    python scripts/embed_sura_photos.py --force-all     # re-genera todos
    python scripts/embed_sura_photos.py --test-one      # 1 URL para validar formato
"""
import argparse
import asyncio
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.config import settings
from app.database import connect_db, close_db, get_atlas_db, atlas_available
from app.services.voyage_service import embed_image_urls

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("embed_sura_photos")

BATCH_SIZE = 8


async def run(force_all: bool = False, test_one: bool = False) -> None:
    await connect_db()
    if not atlas_available():
        log.error("Atlas no disponible — abort")
        return

    db = get_atlas_db()

    if test_one:
        # Toma 1 foto cualquiera, llama Voyage, imprime dimensión y primeros 5 valores
        one = await db.sura_claim_photos.find_one({})
        if not one:
            log.error("No hay fotos en sura_claim_photos")
            return
        log.info("Test con URL: %s", one["image_url"])
        embeddings = await embed_image_urls([one["image_url"]])
        emb = embeddings[0]
        log.info("Embedding dim=%d, first 5=%s", len(emb), emb[:5])
        return

    # Pendientes (o todas si --force-all)
    filt = {} if force_all else {"embedding": None}
    cursor = db.sura_claim_photos.find(filt, {"_id": 1, "image_url": 1})
    pending = await cursor.to_list(length=None)
    log.info("Fotos a procesar: %d", len(pending))
    if not pending:
        log.info("Nada que hacer")
        return

    # Deduplicar por URL
    unique_urls = sorted({p["image_url"] for p in pending})
    log.info("URLs únicas: %d (ratio %.2fx)", len(unique_urls), len(pending) / max(1, len(unique_urls)))

    url_to_embedding: dict[str, list[float]] = {}
    total_batches = (len(unique_urls) + BATCH_SIZE - 1) // BATCH_SIZE

    for i in range(0, len(unique_urls), BATCH_SIZE):
        batch = unique_urls[i:i + BATCH_SIZE]
        bnum = i // BATCH_SIZE + 1
        log.info("Batch %d/%d (%d URLs)", bnum, total_batches, len(batch))
        try:
            embs = await embed_image_urls(batch)
            for url, emb in zip(batch, embs):
                url_to_embedding[url] = emb
            log.info("  OK — dim=%d", len(embs[0]) if embs else 0)
        except Exception as e:
            log.error("  FALLO batch %d: %s", bnum, e)
            # No abortamos — intentamos los siguientes. Las fotos sin embedding
            # quedan marcadas embedding=None y se pueden reintentar.

    if not url_to_embedding:
        log.error("Ningún embedding generado")
        return

    # Persistir
    now = datetime.now(timezone.utc)
    updated = 0
    skipped = 0
    for p in pending:
        emb = url_to_embedding.get(p["image_url"])
        if emb is None:
            skipped += 1
            continue
        await db.sura_claim_photos.update_one(
            {"_id": p["_id"]},
            {"$set": {
                "embedding": emb,
                "embedding_model": settings.voyage_multimodal_model,
                "embedding_at": now,
            }}
        )
        updated += 1
    log.info("Persistidas %d fotos | skipped %d", updated, skipped)

    # Sanity checks
    log.info("")
    log.info("─── Sanity checks ───")
    sample = await db.sura_claim_photos.find_one({"embedding": {"$ne": None}})
    if sample:
        log.info("Dimensión real en BD: %d (esperado %d)",
                 len(sample["embedding"]), settings.voyage_embedding_dim)

    # Cosine similarity entre dos fotos con la misma URL debe ser 1.0
    dup_url = unique_urls[0]
    same_url = await db.sura_claim_photos.find(
        {"image_url": dup_url, "embedding": {"$ne": None}}, {"embedding": 1}
    ).to_list(length=2)
    if len(same_url) >= 2:
        import math
        a, b = same_url[0]["embedding"], same_url[1]["embedding"]
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        cos = dot / (na * nb) if na and nb else 0
        log.info("Cosine entre dos fotos con MISMA URL: %.6f (debe ser ≈1.0)", cos)

    # Cosine entre dos fotos con URLs distintas — debe ser < 1.0
    diff_url_a = await db.sura_claim_photos.find_one(
        {"image_url": unique_urls[0], "embedding": {"$ne": None}}, {"embedding": 1}
    )
    diff_url_b = await db.sura_claim_photos.find_one(
        {"image_url": unique_urls[-1], "embedding": {"$ne": None}}, {"embedding": 1}
    )
    if diff_url_a and diff_url_b:
        import math
        a, b = diff_url_a["embedding"], diff_url_b["embedding"]
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        cos = dot / (na * nb) if na and nb else 0
        log.info("Cosine entre dos URLs DISTINTAS: %.4f (debe ser < 1.0)", cos)

    await close_db()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--force-all", action="store_true", help="Re-genera todos los embeddings")
    parser.add_argument("--test-one", action="store_true", help="Solo 1 URL para validar formato")
    args = parser.parse_args()
    asyncio.run(run(force_all=args.force_all, test_one=args.test_one))
