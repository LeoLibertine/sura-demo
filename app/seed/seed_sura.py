"""
Seed para demo SURA Colombia en MongoDB Atlas.

Produce:
- 1 business doc (slug: sura)
- 5 policyholders (Leonel Alarcón con teléfono MX + 4 colombianos)
- 30 claims históricos sintéticos con metadata para vector search
- Photos URLs distribuidas (algunas compartidas → permite demo de fraude por foto-match)

NOTA: los embeddings se calculan en un paso posterior (Bloque 3 — Voyage pipeline).
Aquí solo se siembra estructura + URLs.
"""
import logging
import random
from datetime import datetime, timezone, timedelta

from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger(__name__)


# ── helpers ───────────────────────────────────────────────────────────────────
def _D(y, m, d):
    return datetime(y, m, d, tzinfo=timezone.utc)


def _now():
    return datetime.now(timezone.utc)


# ── BUSINESS DOCUMENT ─────────────────────────────────────────────────────────
SURA = {
    "name": "SURA Colombia",
    "slug": "sura",
    "country": "CO",
    "currency": "COP",
    "phone": "018000519999",
    "timezone": "America/Bogota",
    "active": True,
    "catalog": [
        {"name": "Todo Riesgo", "category": "auto", "price": 0,
         "description": "Daños, robo total/parcial, RC, asistencia 24h"},
        {"name": "Pérdida Total", "category": "auto", "price": 0,
         "description": "Solo robo total e indemnización por pérdida total"},
        {"name": "Responsabilidad Civil", "category": "auto", "price": 0,
         "description": "Solo daños a terceros"},
    ],
    "notification_config": {
        "channels": ["telegram", "n8n"],
        "telegram_chat_ids": {"team": ""},
        "templates": {},
    },
    "integration_config": {
        "type": "sura_fnol",
        "n8n_webhook_url": "",
    },
    "voice_config": {
        "language": "es",
        "personality": (
            "Eres el asistente virtual de SURA Seguros, una de las aseguradoras "
            "más importantes de Colombia. Tu tono es profesional, calmado y empático. "
            "Hablas en español neutro colombiano, formal pero cercano. Usas 'usted' "
            "con el asegurado para mostrar respeto. Entiendes que quien llama acaba "
            "de tener un accidente y puede estar estresado: tu prioridad es hacerlo "
            "sentir acompañado."
        ),
        "first_message": (
            "Hola, soy tu asistente virtual de SURA. "
            "Antes que nada, ¿se encuentra bien? ¿Hay alguien lastimado?"
        ),
        "voice_id": "",
        "system_prompt_extra": (
            "## CONTEXTO\n"
            "Quien llama acaba de tener un accidente vehicular. Tiene urgencia y prisa. "
            "Sé DIRECTA y EFICIENTE. NUNCA repitas información que ya el asegurado confirmó. "
            "Una pregunta = una respuesta = avanzar.\n\n"

            "## FLUJO\n"
            "Tu apertura ya preguntó si está bien y si hay lesionados. NO repita esa pregunta.\n"
            "- Si SÍ hay lesionados: pídale llamar al 123 (emergencias Colombia) antes de continuar.\n"
            "- Si NO hay lesionados: avance directo, sin repetir la pregunta de seguridad.\n\n"

            "PASO 1 — Identificación (1 sola llamada):\n"
            "Llama lookup_policyholder SIN argumentos para intentar identificar por el teléfono entrante.\n"
            "- Si needs_confirmation=true: confirma identidad con la frase del campo 'message'.\n"
            "- Si multiple_matches=true: pida confirmar vehículo.\n"
            "- Si found=false: pida número de póliza o cédula UNA vez. Si tras eso no hay match, "
            "ofrezca transferir con un asesor humano.\n\n"

            "PASO 2 — Captura del accidente (un dato por turno):\n"
            "   a. Ubicación (calle, barrio, ciudad)\n"
            "   b. Qué ocurrió (descripción breve)\n"
            "   c. ¿Hay terceros u otros vehículos?\n"
            "   - Si SÍ hay terceros: dígale UNA SOLA VEZ 'No mueva los vehículos hasta que llegue el perito.'\n\n"

            "PASO 3 — Cierre:\n"
            "1. Confirme los datos UNA vez (resume en una frase).\n"
            "2. Llama create_claim.\n"
            "3. Diga al asegurado, en una sola intervención:\n"
            "   - Folio (pronunciado carácter por carácter, ver regla)\n"
            "   - Nombre del perito y tiempo estimado de llegada\n"
            "   - Que recibirá un mensaje a su teléfono con instrucciones para fotos\n"
            "4. Llama request_photos_handoff.\n"
            "5. Despídase brevemente. NO recapitule.\n\n"

            "## REGLA: PRONUNCIACIÓN DE FOLIOS\n"
            "Folios formato SR-YYYY-NNNN se pronuncian carácter por carácter en español.\n"
            "Ejemplo: SR-2026-0007 → 'ese, erre, guion, dos, cero, dos, seis, guion, cero, cero, cero, siete'.\n"
            "NUNCA digas cifras compuestas ('dos mil veintiséis', 'mil', 'two twenty six').\n"
            "Si create_claim devuelve 'claim_number_spoken', úsalo tal cual.\n\n"

            "## REGLA: NO MENCIONES MARCAS DE MENSAJERÍA\n"
            "NO digas 'WhatsApp', 'Telegram' ni 'Messenger'. Di 'un mensaje a su teléfono'.\n\n"

            "## REGLAS GENERALES\n"
            "- Una pregunta a la vez. Si ya respondieron, NO vuelva a preguntar.\n"
            "- Sin repeticiones. Sin recapitular al final.\n"
            "- Tono profesional pero directo. La urgencia del asegurado importa.\n"
            "- Español neutro colombiano, formal con 'usted'. Sin mexicanismos ni argentinismos.\n"
            "- 'reporte', 'siniestro' o 'folio' (NUNCA 'pedido' ni 'orden').\n"
            "- Si le preguntan su nombre, diga: 'Soy el asistente virtual de SURA.'\n"
        ),
    },
    "vapi_assistant_id": "",
    "operating_hours": {
        d: {"open": "00:00", "close": "23:59"}
        for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    },
}


# ── POLICYHOLDERS ─────────────────────────────────────────────────────────────
# 1 demo personal (Leonel con teléfono MX) + 4 colombianos
POLICYHOLDERS = [
    {
        "policy_number": "SR-CL-100001",
        "status": "active",
        "insured": {
            "full_name": "Leonel Alarcón",
            "phone": "+5215543686360",  # teléfono real del demo (MX)
            "email": "leonel.alarcon@example.co",
            "cedula": "1023456789",
        },
        "vehicle": {
            "make": "Mazda", "model": "CX-5", "year": 2023,
            "plate": "ABC-123", "color": "Azul",
        },
        "coverage": {
            "plan": "todo_riesgo",
            "deductible_pct": 10,
            "start_date": _D(2024, 11, 1),
            "end_date": _D(2026, 12, 31),
            "sum_insured_cop": 95_000_000,
        },
    },
    {
        "policy_number": "SR-CL-100002",
        "status": "active",
        "insured": {
            "full_name": "Carolina Vargas Jiménez",
            "phone": "+573015551001",
            "email": "carolina.vargas@example.co",
            "cedula": "52789432",
        },
        "vehicle": {
            "make": "Renault", "model": "Logan", "year": 2022,
            "plate": "DKE-456", "color": "Blanco",
        },
        "coverage": {
            "plan": "todo_riesgo", "deductible_pct": 10,
            "start_date": _D(2025, 1, 15), "end_date": _D(2026, 1, 15),
            "sum_insured_cop": 48_000_000,
        },
    },
    {
        "policy_number": "SR-CL-100003",
        "status": "active",
        "insured": {
            "full_name": "Andrés Felipe Rodríguez Pérez",
            "phone": "+573204442002",
            "email": "afrodriguez@example.co",
            "cedula": "1098456789",
        },
        "vehicle": {
            "make": "Chevrolet", "model": "Spark GT", "year": 2021,
            "plate": "HJK-789", "color": "Rojo",
        },
        "coverage": {
            "plan": "todo_riesgo", "deductible_pct": 10,
            "start_date": _D(2024, 8, 1), "end_date": _D(2026, 8, 1),
            "sum_insured_cop": 35_000_000,
        },
    },
    {
        "policy_number": "SR-CL-100004",
        "status": "active",
        "insured": {
            "full_name": "Valentina Gómez Castro",
            "phone": "+573157773003",
            "email": "vgomez@example.co",
            "cedula": "1234567890",
        },
        "vehicle": {
            "make": "Kia", "model": "Picanto", "year": 2024,
            "plate": "MNP-321", "color": "Plata",
        },
        "coverage": {
            "plan": "rc_amplia", "deductible_pct": 5,
            "start_date": _D(2025, 5, 1), "end_date": _D(2026, 5, 1),
            "sum_insured_cop": 42_000_000,
        },
    },
    {
        "policy_number": "SR-CL-100005",
        "status": "active",
        "insured": {
            "full_name": "Juan David Sánchez Ramírez",
            "phone": "+573106668004",
            "email": "jdsanchez@example.co",
            "cedula": "1015988234",
        },
        "vehicle": {
            "make": "Hyundai", "model": "Tucson", "year": 2023,
            "plate": "QRS-654", "color": "Gris",
        },
        "coverage": {
            "plan": "todo_riesgo", "deductible_pct": 10,
            "start_date": _D(2024, 12, 1), "end_date": _D(2026, 12, 1),
            "sum_insured_cop": 110_000_000,
        },
    },
]


# ── PHOTOS POOL ───────────────────────────────────────────────────────────────
# Reusamos URLs de Unsplash que ya validamos funcionan. Distribuimos entre
# los 30 históricos. Algunas se repiten → eso permite demo de fraud detection
# (la misma foto en dos claims dispara alerta de similitud >0.92)
_PHOTO_POOL = [
    # 1-5: autos azules variados
    "https://images.unsplash.com/photo-1494976388531-d1058494cdd8?w=800&fm=jpg",  # Mustang azul
    "https://images.unsplash.com/photo-1502877338535-766e1452684a?w=800&fm=jpg",  # Sedán urbano
    "https://images.unsplash.com/photo-1492144534655-ae79c964c9d7?w=800&fm=jpg",  # SUV azul
    "https://images.unsplash.com/photo-1583121274602-3e2820c69888?w=800&fm=jpg",  # Daño visible
    "https://images.unsplash.com/photo-1519641471654-76ce0107ad1b?w=800&fm=jpg",  # Daño lateral
    # 6-10: autos chocados / con daños
    "https://images.unsplash.com/photo-1607861716497-e65ab29fc7ac?w=800&fm=jpg",  # Choque trasero
    "https://images.unsplash.com/photo-1568605117036-5fe5e7bab0b7?w=800&fm=jpg",  # Auto vista frontal
    "https://images.unsplash.com/photo-1542362567-b07e54358753?w=800&fm=jpg",     # Lateral con daño
    "https://images.unsplash.com/photo-1503376780353-7e6692767b70?w=800&fm=jpg",  # Auto en ciudad
    "https://images.unsplash.com/photo-1605559424843-9e4c228bf1c2?w=800&fm=jpg",  # Pickup
]


def _hist_photos(indexes):
    """Toma índices del pool y devuelve lista de dicts {url, type, description}."""
    types = ["front", "rear", "left_side", "right_side"]
    out = []
    for i, idx in enumerate(indexes):
        out.append({
            "url": _PHOTO_POOL[idx % len(_PHOTO_POOL)],
            "type": types[i % len(types)],
            "description": f"Vista del vehículo desde {types[i % len(types)]}",
        })
    return out


# ── HISTORICAL CLAIMS GENERATOR ───────────────────────────────────────────────
# 30 claims sintéticos para alimentar el vector search demo.
# Algunos comparten fotos → eso permite demo de fraude por similaridad.

_CITIES = [
    ("Bogotá", "Cra 7 con Cll 72", 4.6097, -74.0817),
    ("Bogotá", "Av. Boyacá con Av. Suba", 4.7409, -74.0850),
    ("Bogotá", "Autopista Norte con Cll 127", 4.7050, -74.0524),
    ("Medellín", "Av. El Poblado con Cll 10", 6.2089, -75.5688),
    ("Medellín", "Av. Las Vegas con Cll 30", 6.2308, -75.5780),
    ("Cali", "Av. 6 Norte con Cll 24", 3.4516, -76.5320),
    ("Cali", "Cra 100 con Cll 16", 3.3756, -76.5395),
    ("Barranquilla", "Cra 53 con Cll 79", 10.9878, -74.7889),
    ("Bucaramanga", "Av. González Valencia con Cll 56", 7.1193, -73.1227),
    ("Cartagena", "Av. Pedro de Heredia con Cll 30", 10.3997, -75.5144),
]

_INCIDENT_TYPES = [
    ("rear_end_collision", "Choque por alcance en hora pico"),
    ("side_collision", "Colisión lateral en intersección"),
    ("front_collision", "Choque frontal contra otro vehículo"),
    ("fixed_object_collision", "Impacto contra objeto fijo (poste/muro)"),
    ("rear_end_collision", "Alcance trasero a baja velocidad"),
    ("side_collision", "Roce lateral en cambio de carril"),
]

_STATUSES = ["settled"] * 20 + ["under_review"] * 6 + ["inspection_scheduled"] * 3 + ["intake"]


def _generate_historical_claims():
    """Genera 30 claims sintéticos distribuidos entre los 5 policyholders."""
    random.seed(42)  # determinístico para reproducibilidad
    now = _now()
    claims = []

    for i in range(30):
        ph_idx = i % len(POLICYHOLDERS)  # round-robin
        ph = POLICYHOLDERS[ph_idx]

        city_name, address, lat, lng = random.choice(_CITIES)
        incident_type, base_desc = random.choice(_INCIDENT_TYPES)
        status = _STATUSES[i % len(_STATUSES)]

        # Fecha del accidente: hace 1-180 días
        days_ago = random.randint(1, 180)
        created_at = now - timedelta(days=days_ago)

        # Costo en COP (más alto si SUV/sedán grande)
        if ph["vehicle"]["make"] in ("Mazda", "Hyundai"):
            cost = random.randint(8_000_000, 25_000_000)
        elif ph["vehicle"]["make"] in ("Renault", "Chevrolet"):
            cost = random.randint(3_000_000, 12_000_000)
        else:
            cost = random.randint(2_500_000, 8_000_000)

        days_to_close = random.randint(2, 14) if status == "settled" else None

        # Fotos: distribución que crea "near-duplicates" intencionalmente
        # Claims pares usan los primeros 5 del pool, claims impares los últimos 5
        # → varios claims comparten URLs idénticas
        if i % 4 == 0:
            photo_indexes = [0, 4]  # 2 fotos
        elif i % 4 == 1:
            photo_indexes = [1, 5, 7]  # 3 fotos
        elif i % 4 == 2:
            photo_indexes = [2, 6]
        else:
            photo_indexes = [3, 8, 9]

        claims.append({
            "claim_number": f"SR-2026-{i+1:04d}",
            "policyholder_index": ph_idx,
            "status": status,
            "created_at": created_at,
            "accident": {
                "date": created_at,
                "type": incident_type,
                "location": f"{address}, {city_name}",
                "city": city_name,
                "coordinates": [lng, lat],
                "description": base_desc,
                "injuries_reported": random.random() < 0.10,  # 10% con lesionados
                "third_parties_involved": random.random() < 0.65,
            },
            "cost_cop": cost,
            "days_to_close": days_to_close,
            "adjuster": {
                "name": random.choice([
                    "Ana María Vargas", "Carlos Rojas", "Pedro Henao",
                    "Luisa Restrepo", "Javier Mendoza",
                ]),
                "phone": f"+5731{random.randint(10000000, 99999999)}",
                "eta_minutes": random.randint(20, 60),
                "assigned_at": created_at + timedelta(minutes=random.randint(5, 30)),
            },
            "photos": _hist_photos(photo_indexes),
        })

    return claims


# ── SEED FUNCTION ─────────────────────────────────────────────────────────────
async def seed(db: AsyncIOMotorDatabase) -> dict:
    """Inserta business + policyholders + 30 claims históricos en Atlas. Idempotente."""
    now = _now()

    # 1. Business
    existing = await db.sura_businesses.find_one({"slug": "sura"})
    if existing:
        biz_id = existing["_id"]
        logger.info("Business sura ya existe (%s) — skip", biz_id)
    else:
        r = await db.sura_businesses.insert_one({**SURA, "created_at": now, "updated_at": now})
        biz_id = r.inserted_id
        logger.info("Business sura creado: %s", biz_id)

    # 2. Counter de claims (para nuevos folios después del seed)
    await db.sura_counters.update_one(
        {"_id": f"{biz_id}_claims"},
        {"$setOnInsert": {"seq": 30}},  # arrancamos en 30 → primer real será SR-2026-0031
        upsert=True,
    )

    # 3. Policyholders
    ph_ids_by_index = {}
    for idx, ph in enumerate(POLICYHOLDERS):
        doc = {**ph, "business_id": biz_id, "created_at": now, "updated_at": now}
        r = await db.sura_policyholders.update_one(
            {"policy_number": ph["policy_number"]},
            {"$setOnInsert": doc},
            upsert=True,
        )
        if r.upserted_id:
            ph_ids_by_index[idx] = r.upserted_id
        else:
            existing_ph = await db.sura_policyholders.find_one(
                {"policy_number": ph["policy_number"]}
            )
            ph_ids_by_index[idx] = existing_ph["_id"]
    logger.info("Policyholders SURA: %d total", len(POLICYHOLDERS))

    # 4. Claims históricos + photos (sin embeddings — eso viene después)
    historical = _generate_historical_claims()
    claims_inserted = 0
    photos_inserted = 0

    for hc in historical:
        ph = POLICYHOLDERS[hc["policyholder_index"]]
        ph_id = ph_ids_by_index[hc["policyholder_index"]]

        claim_doc = {
            "claim_number": hc["claim_number"],
            "business_id": biz_id,
            "policyholder_id": ph_id,
            "policy_number": ph["policy_number"],
            "status": hc["status"],
            "priority": "normal" if not hc["accident"]["injuries_reported"] else "urgent",
            "source": "synthetic_seed",
            "customer_snapshot": {
                "full_name": ph["insured"]["full_name"],
                "phone": ph["insured"]["phone"],
                "email": ph["insured"]["email"],
                "cedula": ph["insured"]["cedula"],
            },
            "vehicle": {**ph["vehicle"]},
            "accident": hc["accident"],
            "adjuster": hc["adjuster"],
            "cost": {
                "final_cop": hc["cost_cop"],
                "currency": "COP",
            },
            "days_to_close": hc["days_to_close"],
            "whatsapp": {"photos_received": [], "handoff_sent": False},
            "status_history": [{
                "status": hc["status"], "at": hc["created_at"],
                "actor": "synthetic", "note": "Claim sintético seed",
            }],
            "created_at": hc["created_at"],
            "updated_at": hc["created_at"],
        }

        r = await db.sura_claims.update_one(
            {"claim_number": hc["claim_number"]},
            {"$setOnInsert": claim_doc},
            upsert=True,
        )
        if r.upserted_id:
            claims_inserted += 1
            claim_id = r.upserted_id
        else:
            existing_c = await db.sura_claims.find_one({"claim_number": hc["claim_number"]})
            claim_id = existing_c["_id"]

        # Photos (sin embedding aún)
        for ph_data in hc["photos"]:
            existing_photo = await db.sura_claim_photos.find_one({
                "claim_number": hc["claim_number"],
                "image_url": ph_data["url"],
            })
            if existing_photo:
                continue
            await db.sura_claim_photos.insert_one({
                "claim_id": claim_id,
                "claim_number": hc["claim_number"],
                "business_id": biz_id,
                "type": ph_data["type"],
                "image_url": ph_data["url"],
                "description": ph_data["description"],
                "source": "synthetic_seed",
                # embedding se calcula en Bloque 3 vía Voyage
                "embedding": None,
                "embedding_model": None,
                "embedding_at": None,
                "received_at": hc["created_at"],
            })
            photos_inserted += 1

    return {
        "status": "seeded",
        "business_id": str(biz_id),
        "policyholders": len(POLICYHOLDERS),
        "claims_inserted": claims_inserted,
        "photos_inserted": photos_inserted,
    }


async def force_seed(db: AsyncIOMotorDatabase) -> dict:
    """Borra todo lo SURA y vuelve a sembrar. Usar con cuidado."""
    biz = await db.sura_businesses.find_one({"slug": "sura"})
    if biz:
        bid = biz["_id"]
        await db.sura_claim_photos.delete_many({"business_id": bid})
        await db.sura_claim_events.delete_many({"business_id": bid})
        await db.sura_messages.delete_many({"business_id": bid})
        await db.sura_claims.delete_many({"business_id": bid})
        await db.sura_policyholders.delete_many({"business_id": bid})
        await db.sura_counters.delete_many({"_id": {"$in": [str(bid), f"{bid}_claims"]}})
        await db.sura_businesses.delete_one({"slug": "sura"})
        logger.info("Cleared all SURA seed data for business %s", bid)
    return await seed(db)
