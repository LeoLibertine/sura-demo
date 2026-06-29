#!/usr/bin/env python3
"""
Crea el Atlas Vector Search index sobre sura_claim_photos.embedding.

Antes del index:
- Backfill de policy_number en sura_claim_photos (denormalizamos desde claims
  para que el vector search pueda filtrar por póliza sin join).

Después del index:
- Polling hasta que el index quede READY (puede tardar 1-3 min).
- Query de prueba: toma una foto sembrada, busca sus 5 vecinos más cercanos.

Uso:
    python scripts/setup_sura_atlas_index.py
    python scripts/setup_sura_atlas_index.py --drop-existing
"""
import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.database import connect_db, close_db, get_atlas_db, atlas_available

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("setup_sura_atlas_index")

INDEX_NAME = "photo_vector_idx"
INDEX_DEFINITION = {
    "name": INDEX_NAME,
    "type": "vectorSearch",
    "definition": {
        "fields": [
            {
                "type": "vector",
                "path": "embedding",
                "numDimensions": 1024,
                "similarity": "cosine",
            },
            {"type": "filter", "path": "business_id"},
            {"type": "filter", "path": "policy_number"},
            {"type": "filter", "path": "claim_number"},
        ]
    },
}


async def backfill_policy_number(db) -> int:
    """Copia policy_number desde sura_claims a sura_claim_photos.

    Necesario porque queremos filtrar 'fotos de OTRAS pólizas' en el vector
    search → más eficiente tenerlo denormalizado que hacer join después.
    """
    log.info("Backfilling policy_number en sura_claim_photos...")
    updated = 0
    # Itera por claim_number único en photos
    claim_numbers = await db.sura_claim_photos.distinct("claim_number")
    for cn in claim_numbers:
        claim = await db.sura_claims.find_one(
            {"claim_number": cn},
            {"policy_number": 1, "customer_snapshot": 1, "accident": 1, "vehicle": 1}
        )
        if not claim:
            continue
        r = await db.sura_claim_photos.update_many(
            {"claim_number": cn},
            {"$set": {
                "policy_number": claim["policy_number"],
                # también denormalizamos campos útiles para mostrar resultados
                "_snapshot": {
                    "customer_name": claim.get("customer_snapshot", {}).get("full_name"),
                    "vehicle_label": (
                        f"{claim.get('vehicle', {}).get('year', '')} "
                        f"{claim.get('vehicle', {}).get('make', '')} "
                        f"{claim.get('vehicle', {}).get('model', '')}"
                    ).strip(),
                    "city": claim.get("accident", {}).get("city"),
                    "incident_type": claim.get("accident", {}).get("type"),
                    "accident_date": claim.get("accident", {}).get("date"),
                }
            }}
        )
        updated += r.modified_count
    log.info("Backfill: %d fotos actualizadas con policy_number + snapshot", updated)
    return updated


async def ensure_vector_index(db, drop_existing: bool = False) -> str:
    """Crea (o reemplaza) el vector search index. Devuelve 'created' | 'exists' | 'replaced'."""
    coll = db.sura_claim_photos

    # Listar índices existentes
    existing = []
    async for idx in coll.list_search_indexes():
        existing.append(idx)
    by_name = {idx["name"]: idx for idx in existing}

    if INDEX_NAME in by_name:
        existing_idx = by_name[INDEX_NAME]
        log.info("Index '%s' ya existe — status: %s", INDEX_NAME, existing_idx.get("status"))
        if drop_existing:
            log.info("Dropping index '%s' (--drop-existing)...", INDEX_NAME)
            await coll.drop_search_index(INDEX_NAME)
            # Esperar a que se elimine
            for _ in range(30):
                still = [i async for i in coll.list_search_indexes()
                         if i.get("name") == INDEX_NAME]
                if not still:
                    break
                await asyncio.sleep(2)
            log.info("Index eliminado, creando de nuevo...")
        else:
            return "exists"

    log.info("Creando vector search index '%s'...", INDEX_NAME)
    log.info("Definition: %s", INDEX_DEFINITION)
    await coll.create_search_index(INDEX_DEFINITION)
    log.info("Index creation enviado. Esperando que quede READY...")

    return "created"


async def wait_until_ready(db, timeout_sec: int = 300) -> bool:
    coll = db.sura_claim_photos
    start = time.time()
    last_status = None
    while time.time() - start < timeout_sec:
        async for idx in coll.list_search_indexes():
            if idx["name"] == INDEX_NAME:
                status = idx.get("status", "?")
                queryable = idx.get("queryable", False)
                if status != last_status:
                    log.info("  status=%s queryable=%s (t=%.0fs)",
                             status, queryable, time.time() - start)
                    last_status = status
                if queryable and status in ("READY", "STEADY"):
                    return True
                break
        await asyncio.sleep(5)
    return False


async def test_vector_search(db) -> None:
    """Toma una foto sembrada y busca sus 5 vecinos más cercanos."""
    sample = await db.sura_claim_photos.find_one(
        {"embedding": {"$ne": None}},
        {"embedding": 1, "image_url": 1, "claim_number": 1, "policy_number": 1}
    )
    if not sample:
        log.error("No hay fotos con embedding")
        return

    log.info("Query foto: %s (claim %s, póliza %s)",
             sample["image_url"][:60], sample["claim_number"], sample["policy_number"])

    pipeline = [
        {
            "$vectorSearch": {
                "index": INDEX_NAME,
                "path": "embedding",
                "queryVector": sample["embedding"],
                "numCandidates": 50,
                "limit": 5,
            }
        },
        {
            "$project": {
                "claim_number": 1,
                "policy_number": 1,
                "image_url": 1,
                "score": {"$meta": "vectorSearchScore"},
            }
        },
    ]
    log.info("Resultados top-5:")
    async for doc in db.sura_claim_photos.aggregate(pipeline):
        log.info("  %.4f | %s | póliza %s | %s",
                 doc["score"], doc["claim_number"], doc["policy_number"],
                 doc["image_url"][-50:])


async def main(drop_existing: bool) -> None:
    await connect_db()
    if not atlas_available():
        log.error("Atlas no disponible")
        return
    db = get_atlas_db()

    await backfill_policy_number(db)

    result = await ensure_vector_index(db, drop_existing=drop_existing)
    if result == "exists":
        log.info("Index ya existía — skip wait")
    else:
        ready = await wait_until_ready(db)
        if not ready:
            log.error("Timeout esperando index READY")
            return
        log.info("✅ Index READY")

    log.info("")
    log.info("─── Test vector search ───")
    try:
        await test_vector_search(db)
    except Exception as e:
        log.error("Vector search query falló: %s", e)

    await close_db()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--drop-existing", action="store_true",
                        help="Borra y recrea el index si ya existe")
    args = parser.parse_args()
    asyncio.run(main(drop_existing=args.drop_existing))
