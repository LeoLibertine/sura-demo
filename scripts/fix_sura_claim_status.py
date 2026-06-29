"""
Quick-fix: avanza claims SURA con 4+ fotos a status 'evidence_complete'.

Resuelve el caso donde un claim recibió las 4 fotos ANTES del fix
auto-status, y por eso quedó atascado en 'whatsapp_pending'.

Idempotente: solo toca claims con
  status='whatsapp_pending' AND len(photos_received) >= 4

Uso:
    python scripts/fix_sura_claim_status.py            # solo lista
    python scripts/fix_sura_claim_status.py --apply    # ejecuta el update
"""
import argparse
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.database import connect_db, close_db, get_atlas_db


async def main(apply: bool) -> None:
    await connect_db()
    db = get_atlas_db()

    pending = await db.sura_claims.find(
        {"status": "whatsapp_pending"},
        {"claim_number": 1, "whatsapp.photos_received": 1, "policy_number": 1},
    ).to_list(length=200)

    targets = [
        c for c in pending
        if len((c.get("whatsapp") or {}).get("photos_received") or []) >= 4
    ]

    if not targets:
        print("Nada que migrar: 0 claims con status=whatsapp_pending y 4+ fotos")
        await close_db()
        return

    print(f"Encontré {len(targets)} claims listos para avanzar:")
    for c in targets:
        n = len((c.get("whatsapp") or {}).get("photos_received") or [])
        print(f"  - {c['claim_number']} (póliza {c.get('policy_number')}) — {n} fotos")

    if not apply:
        print("\nDRY RUN. Re-corre con --apply para ejecutar el update.")
        await close_db()
        return

    now = datetime.now(timezone.utc)
    for c in targets:
        n = len((c.get("whatsapp") or {}).get("photos_received") or [])
        r = await db.sura_claims.update_one(
            {"_id": c["_id"], "status": "whatsapp_pending"},  # guard
            {
                "$set": {"status": "evidence_complete", "updated_at": now},
                "$push": {"status_history": {
                    "status": "evidence_complete", "at": now,
                    "actor": "system",
                    "note": f"Backfill: {n} fotos válidas ya recibidas",
                }},
            },
        )
        if r.modified_count:
            await db.sura_claim_events.insert_one({
                "claim_id": c["_id"], "claim_number": c["claim_number"],
                "business_id": (await db.sura_claims.find_one(
                    {"_id": c["_id"]}, {"business_id": 1}))["business_id"],
                "event_type": "evidence_complete",
                "actor_type": "system", "actor_name": "Sistema (backfill)",
                "data": {
                    "from_status": "whatsapp_pending",
                    "to_status": "evidence_complete",
                    "photo_count": n,
                    "note": "Backfill manual de status",
                },
                "created_at": now,
            })
            print(f"  ✅ {c['claim_number']} → evidence_complete")
        else:
            print(f"  ⚠️  {c['claim_number']} no se actualizó (cambio de estado concurrente?)")

    await close_db()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true",
                        help="Ejecuta el update (sin esto solo lista)")
    args = parser.parse_args()
    asyncio.run(main(apply=args.apply))
