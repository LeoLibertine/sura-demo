"""Test rápido del sura_search_service end-to-end."""
import asyncio
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.database import connect_db, close_db, get_atlas_db
from app.services.sura_search_service import (
    find_similar_claims_by_text,
    find_similar_photos_by_image_url,
    group_by_claim,
    detect_fraud,
    get_customer_360,
)


async def main():
    await connect_db()
    db = get_atlas_db()

    print("═══ TEST 1: hybrid text → image search ═══")
    hits = await find_similar_claims_by_text(
        "auto rojo con daño frontal en Bogotá hora pico", limit=5
    )
    print(f"  hits: {len(hits)}")
    for h in hits[:5]:
        snap = h.get("_snapshot", {}) or {}
        print(f"  {h['score']:.4f} | {h['claim_number']} | "
              f"{snap.get('vehicle_label', '?')} | {snap.get('city', '?')} | "
              f"{snap.get('incident_type', '?')}")

    print()
    print("═══ TEST 2: group by claim ═══")
    grouped = await group_by_claim(hits)
    print(f"  unique claims: {len(grouped)}")
    for g in grouped[:3]:
        print(f"  {g['max_score']:.4f} ({g['hit_count']} fotos) | "
              f"{g['claim_number']} | {g['policy_number']}")

    print()
    print("═══ TEST 3: photo URL search ═══")
    sample_photo = await db.sura_claim_photos.find_one(
        {"embedding": {"$ne": None}},
        {"image_url": 1, "claim_number": 1, "policy_number": 1},
    )
    print(f"  query foto: {sample_photo['image_url'][:60]}...")
    photo_hits = await find_similar_photos_by_image_url(
        sample_photo["image_url"],
        limit=5,
        exclude_claim_number=sample_photo["claim_number"],
    )
    print(f"  hits excluyendo el propio claim: {len(photo_hits)}")
    for h in photo_hits[:5]:
        print(f"  {h['score']:.4f} | {h['claim_number']} | {h.get('policy_number')}")

    print()
    print("═══ TEST 4: fraud detection (foto-match en distinta póliza) ═══")
    # Tomamos una foto real para usar como "foto en vivo" (simulamos vía URL)
    # Usamos download + base64 inline para que detect_fraud funcione
    import base64
    import httpx
    async with httpx.AsyncClient(timeout=15) as cli:
        r = await cli.get(sample_photo["image_url"])
        b64 = base64.b64encode(r.content).decode()
    print(f"  foto descargada: {len(b64)} chars b64")

    # Simulamos que el reporte actual es de póliza SR-CL-100099 (no existe en BD)
    # → cualquier match con threshold >= 0.92 será de OTRA póliza → 'high_risk'
    fraud = await detect_fraud(
        b64,
        current_policy_number="SR-CL-100099-FAKE",
        current_claim_number="SR-2026-9999",
        threshold=0.92,
    )
    print(f"  status: {fraud['status']}")
    print(f"  message: {fraud['message']}")
    if fraud.get("best_match"):
        bm = fraud["best_match"]
        print(f"  best match: {bm['claim_number']} | póliza {bm['policy_number']} | score {bm['score']:.4f}")

    print()
    print("═══ TEST 5: customer 360 ═══")
    c360 = await get_customer_360("SR-CL-100002")  # Carolina Vargas
    if c360:
        ins = c360["insured"]
        v = c360["vehicle"]
        s = c360["stats"]
        print(f"  {ins['full_name']} — {v['year']} {v['make']} {v['model']} {v['color']}")
        print(f"  cédula: {ins['cedula']} | tel: {ins['phone']}")
        print(f"  claims totales: {s['total_claims']}")
        print(f"  cerrados: {s['settled_claims']} | abiertos: {s['open_claims']}")
        if s.get("total_paid_cop"):
            print(f"  pagado histórico: COP ${s['total_paid_cop']:,.0f}")
        if s.get("avg_days_to_close"):
            print(f"  avg días para cerrar: {s['avg_days_to_close']:.1f}")
        print(f"  fotos totales: {s['total_photos']}")
        print(f"  documento Vista 360 generado en UNA SOLA agregación")

    await close_db()


if __name__ == "__main__":
    asyncio.run(main())
