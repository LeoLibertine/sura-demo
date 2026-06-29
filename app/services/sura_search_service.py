"""
Servicio de búsqueda vectorial sobre sura_claim_photos.

Tres operaciones principales:
1. find_similar_photos — top-k por similaridad coseno.
2. find_similar_claims — agrupa el resultado anterior por claim_number.
3. detect_fraud — score >= threshold + póliza distinta → flag.

Diseño:
- El índice 'photo_vector_idx' permite filtros por business_id, policy_number,
  claim_number — los usamos para excluir el propio claim al buscar fraude.
- La búsqueda por TEXTO usa el mismo espacio vectorial multimodal: embed_text
  produce un vector que vive junto a las imágenes, así que un texto como
  "auto rojo con daño frontal" recupera fotos relevantes.
"""
import logging
from typing import Any, Literal, Optional

from app.config import settings
from app.database import get_atlas_db
from app.services.voyage_service import (
    embed_image_base64,
    embed_image_urls,
    embed_text,
)

logger = logging.getLogger(__name__)

INDEX_NAME = "photo_vector_idx"
DEFAULT_NUM_CANDIDATES = 100
DEFAULT_LIMIT = 10
FRAUD_THRESHOLD = 0.92  # similaridad coseno mínima para flag de fraude


# ── Low-level vector search ───────────────────────────────────────────────────
async def _vector_search(
    query_vector: list[float],
    *,
    limit: int = DEFAULT_LIMIT,
    num_candidates: int = DEFAULT_NUM_CANDIDATES,
    exclude_claim_number: Optional[str] = None,
    exclude_policy_number: Optional[str] = None,
    only_policy_number: Optional[str] = None,
    business_id: Optional[Any] = None,
) -> list[dict]:
    """Ejecuta el pipeline $vectorSearch y devuelve docs con score."""
    db = get_atlas_db()

    # filter es un compound query MongoDB con operators
    filter_clauses = []
    if business_id is not None:
        filter_clauses.append({"business_id": {"$eq": business_id}})
    if only_policy_number:
        filter_clauses.append({"policy_number": {"$eq": only_policy_number}})
    elif exclude_policy_number:
        filter_clauses.append({"policy_number": {"$ne": exclude_policy_number}})
    if exclude_claim_number:
        filter_clauses.append({"claim_number": {"$ne": exclude_claim_number}})

    vs_stage: dict[str, Any] = {
        "index": INDEX_NAME,
        "path": "embedding",
        "queryVector": query_vector,
        "numCandidates": num_candidates,
        "limit": limit,
    }
    if filter_clauses:
        # Atlas vectorSearch usa "filter" con sintaxis MongoDB
        vs_stage["filter"] = (
            {"$and": filter_clauses} if len(filter_clauses) > 1 else filter_clauses[0]
        )

    pipeline = [
        {"$vectorSearch": vs_stage},
        {
            "$project": {
                "claim_number": 1,
                "policy_number": 1,
                "business_id": 1,
                "image_url": 1,
                "type": 1,
                "description": 1,
                "_snapshot": 1,
                "received_at": 1,
                "score": {"$meta": "vectorSearchScore"},
            }
        },
    ]
    docs = []
    async for d in db.sura_claim_photos.aggregate(pipeline):
        docs.append(d)
    return docs


# ── High-level API ────────────────────────────────────────────────────────────
async def find_similar_photos_by_image_url(
    image_url: str,
    *,
    limit: int = DEFAULT_LIMIT,
    exclude_claim_number: Optional[str] = None,
) -> list[dict]:
    """Genera embedding de una URL y busca top-k fotos similares en Atlas."""
    embs = await embed_image_urls([image_url], input_type="query")
    if not embs:
        return []
    return await _vector_search(
        embs[0],
        limit=limit,
        exclude_claim_number=exclude_claim_number,
    )


async def find_similar_photos_by_image_b64(
    image_b64: str,
    *,
    mime_type: str = "image/jpeg",
    limit: int = DEFAULT_LIMIT,
    exclude_claim_number: Optional[str] = None,
) -> list[dict]:
    """Igual que find_similar_photos_by_image_url pero a partir de base64 (foto en vivo)."""
    embs = await embed_image_base64([image_b64], mime_type=mime_type, input_type="query")
    if not embs:
        return []
    return await _vector_search(
        embs[0],
        limit=limit,
        exclude_claim_number=exclude_claim_number,
    )


async def find_similar_claims_by_text(
    query_text: str,
    *,
    limit: int = DEFAULT_LIMIT,
) -> list[dict]:
    """Búsqueda híbrida texto↔imagen.

    El embedding Voyage Multimodal-3 vive en el mismo espacio que las fotos,
    así que un query como 'auto azul golpeado por detrás' devuelve las fotos
    visualmente cercanas a esa descripción.
    """
    emb = await embed_text(query_text, input_type="query")
    return await _vector_search(emb, limit=limit)


async def group_by_claim(photo_hits: list[dict]) -> list[dict]:
    """Agrupa hits de fotos por claim_number, conservando el mejor score.

    Devuelve lista ordenada de dicts:
    {
        claim_number, policy_number, max_score, hit_count,
        photo_urls: [..top 3..], snapshot: {...}
    }
    """
    by_claim: dict[str, dict] = {}
    for p in photo_hits:
        cn = p.get("claim_number")
        if not cn:
            continue
        slot = by_claim.setdefault(cn, {
            "claim_number": cn,
            "policy_number": p.get("policy_number"),
            "snapshot": p.get("_snapshot"),
            "max_score": 0.0,
            "hit_count": 0,
            "photo_urls": [],
            "best_photo": None,
        })
        slot["hit_count"] += 1
        if p.get("score", 0) > slot["max_score"]:
            slot["max_score"] = p["score"]
            slot["best_photo"] = p.get("image_url")
        if len(slot["photo_urls"]) < 3:
            slot["photo_urls"].append(p.get("image_url"))

    return sorted(by_claim.values(), key=lambda x: x["max_score"], reverse=True)


# ── Fraud detection ───────────────────────────────────────────────────────────
async def detect_fraud(
    image_b64: str,
    *,
    current_policy_number: str,
    current_claim_number: Optional[str] = None,
    threshold: float = FRAUD_THRESHOLD,
    limit: int = 5,
) -> dict:
    """Detecta si la foto subida coincide con fotos de OTRAS pólizas.

    Heurística:
    - Si existe alguna foto en otra póliza con cosine >= threshold → flag 'high_risk'
    - Si hay coincidencia en MISMA póliza pero distinto claim → flag 'duplicate_claim'
    - Sin coincidencia fuerte → 'clean'

    Devuelve un dict con: status, top_matches, threshold_used, recomendación.
    """
    # 1) Embedding de la foto en vivo
    embs = await embed_image_base64([image_b64], input_type="query")
    if not embs:
        return {"status": "error", "reason": "embedding_failed"}
    query_emb = embs[0]

    # 2) Top-k en TODA la collection (sin excluir nada — queremos ver el panorama)
    candidates = await _vector_search(
        query_emb,
        limit=limit,
        num_candidates=200,
    )

    # 3) Clasificación
    other_policy_hit = next(
        (c for c in candidates
         if c["score"] >= threshold and c.get("policy_number") != current_policy_number),
        None,
    )
    same_policy_other_claim = next(
        (c for c in candidates
         if c["score"] >= threshold
         and c.get("policy_number") == current_policy_number
         and c.get("claim_number") != current_claim_number),
        None,
    )

    if other_policy_hit:
        status = "high_risk"
        message = (
            f"⚠️ Foto coincide ({other_policy_hit['score']:.2%}) con un reporte "
            f"de OTRA póliza ({other_policy_hit['policy_number']}, "
            f"folio {other_policy_hit['claim_number']}). Requiere revisión del perito."
        )
    elif same_policy_other_claim:
        status = "duplicate_claim"
        message = (
            f"Foto coincide ({same_policy_other_claim['score']:.2%}) con otro "
            f"folio de esta misma póliza ({same_policy_other_claim['claim_number']}). "
            f"Posible reapertura o duplicación."
        )
    else:
        status = "clean"
        message = (
            f"Sin coincidencias significativas (mejor score: "
            f"{candidates[0]['score']:.2%} si hay resultados)."
        )

    return {
        "status": status,
        "message": message,
        "threshold_used": threshold,
        "top_matches": [
            {
                "claim_number": c["claim_number"],
                "policy_number": c.get("policy_number"),
                "score": c["score"],
                "image_url": c.get("image_url"),
                "snapshot": c.get("_snapshot"),
            }
            for c in candidates
        ],
        "best_match": {
            "claim_number": candidates[0]["claim_number"] if candidates else None,
            "policy_number": candidates[0].get("policy_number") if candidates else None,
            "score": candidates[0]["score"] if candidates else None,
        } if candidates else None,
    }


# ── Customer 360 (single document Vista 360) ──────────────────────────────────
async def get_customer_360(policy_number: str) -> Optional[dict]:
    """Vista 360 del cliente en UNA agregación — el showcase MongoDB.

    Combina policyholder + claims históricos + photos + métricas, todo en un
    único documento. En SQL tradicional necesitarías 4-5 JOINs; aquí es nativo.
    """
    db = get_atlas_db()

    pipeline = [
        {"$match": {"policy_number": policy_number}},
        {
            "$lookup": {
                "from": "sura_claims",
                "localField": "policy_number",
                "foreignField": "policy_number",
                "as": "claims",
            }
        },
        {
            "$lookup": {
                "from": "sura_claim_photos",
                "localField": "policy_number",
                "foreignField": "policy_number",
                "as": "photos",
                "pipeline": [{"$project": {"embedding": 0}}],  # no traer el embedding gigante
            }
        },
        {
            "$addFields": {
                "stats": {
                    "total_claims": {"$size": "$claims"},
                    "settled_claims": {
                        "$size": {
                            "$filter": {
                                "input": "$claims",
                                "cond": {"$eq": ["$$this.status", "settled"]},
                            }
                        }
                    },
                    "open_claims": {
                        "$size": {
                            "$filter": {
                                "input": "$claims",
                                "cond": {"$ne": ["$$this.status", "settled"]},
                            }
                        }
                    },
                    "total_paid_cop": {
                        "$sum": {
                            "$map": {
                                "input": {
                                    "$filter": {
                                        "input": "$claims",
                                        "cond": {"$eq": ["$$this.status", "settled"]},
                                    }
                                },
                                "as": "c",
                                "in": "$$c.cost.final_cop",
                            }
                        }
                    },
                    "avg_days_to_close": {
                        "$avg": {
                            "$map": {
                                "input": {
                                    "$filter": {
                                        "input": "$claims",
                                        "cond": {"$ne": ["$$this.days_to_close", None]},
                                    }
                                },
                                "as": "c",
                                "in": "$$c.days_to_close",
                            }
                        }
                    },
                    "total_photos": {"$size": "$photos"},
                }
            }
        },
        {"$limit": 1},
    ]

    async for doc in db.sura_policyholders.aggregate(pipeline):
        return doc
    return None


# ── Customer 360 debug: documento + pipeline en texto + stats de tamaño ──────
CUSTOMER_360_PIPELINE_PRETTY = """// app/services/sura_search_service.py · get_customer_360()
db.sura_policyholders.aggregate([

  // 1. Filtrar al cliente
  { $match: { policy_number: "{POLICY}" } },

  // 2. Embeber TODOS sus claims en un array (lookup left-join)
  { $lookup: {
      from: "sura_claims",
      localField: "policy_number",
      foreignField: "policy_number",
      as: "claims"
  } },

  // 3. Embeber TODAS sus fotos (sin el embedding 1024-dim, que pesa)
  { $lookup: {
      from: "sura_claim_photos",
      localField: "policy_number",
      foreignField: "policy_number",
      as: "photos",
      pipeline: [{ $project: { embedding: 0 } }]
  } },

  // 4. Calcular stats embebidos: agregaciones sobre los arrays anteriores
  { $addFields: {
      stats: {
        total_claims:       { $size: "$claims" },
        settled_claims:     { $size: { $filter: { input: "$claims",
                                                  cond: { $eq: ["$$this.status", "settled"] } } } },
        open_claims:        { $size: { $filter: { input: "$claims",
                                                  cond: { $ne: ["$$this.status", "settled"] } } } },
        total_paid_cop:     { $sum: { $map: { input: { $filter: { input: "$claims",
                                              cond: { $eq: ["$$this.status", "settled"] } } },
                                              as: "c", in: "$$c.cost.final_cop" } } },
        avg_days_to_close:  { $avg: { $map: { input: "$claims",
                                              as: "c", in: "$$c.days_to_close" } } },
        total_photos:       { $size: "$photos" }
      }
  } },

  { $limit: 1 }
])"""


async def get_customer_360_debug(policy_number: str) -> Optional[dict]:
    """Como get_customer_360 pero adicionalmente devuelve el pipeline en texto,
    el tamaño en bytes y conteos rápidos. Útil para el panel de "documento Mongo"."""
    doc = await get_customer_360(policy_number)
    if not doc:
        return None

    import json as _json
    # Tamaño aproximado del documento serializado (BSON real puede diferir un poco)
    try:
        size_bytes = len(_json.dumps(doc, default=str).encode("utf-8"))
    except Exception:
        size_bytes = 0

    claims = doc.get("claims") or []
    photos = doc.get("photos") or []

    return {
        "document": doc,
        "pipeline": CUSTOMER_360_PIPELINE_PRETTY.replace("{POLICY}", policy_number),
        "size_bytes": size_bytes,
        "counts": {
            "top_level_fields": len(doc.keys()),
            "embedded_claims": len(claims),
            "embedded_photos": len(photos),
            "lookups": 2,
            "queries_against_db": 1,
        },
    }
