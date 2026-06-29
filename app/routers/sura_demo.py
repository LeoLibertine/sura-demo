"""
Router /api/sura-demo/* para el demo SURA Colombia (MongoDB Atlas).

Endpoints FNOL:
- /lookup-policyholder, /create-claim, /trigger-whatsapp-handoff
- /latest-claim, /claims, /claim/{n}, /evidence-link/{n}
- /events/{n}, /event
- /vapi-webhook (Vapi assistant SURA)
- /whatsapp-inbound (futuro)

Endpoints específicos MongoDB Atlas (showcase de la demo):
- /customer-360/{policy_number}
- /search/text     (hybrid text → image search)
- /search/photo    (vector search por foto subida)
- /fraud-check     (foto subida → match con otras pólizas)
"""
import base64
import json
import logging
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.services.sura_service import SuraService
from app.services.sura_search_service import (
    find_similar_claims_by_text,
    find_similar_photos_by_image_b64,
    group_by_claim,
    detect_fraud,
    get_customer_360,
    get_customer_360_debug,
)
from app.services.voyage_service import embed_image_base64

logger = logging.getLogger(__name__)
router = APIRouter()

# Folio SURA: SR-YYYY-NNNN
_SR_FOLIO_RE = re.compile(r"SR-\d{4}-\d{4}", re.IGNORECASE)


# ── helpers ───────────────────────────────────────────────────────────────────
def _serialize_bson(doc):
    """Convierte ObjectId y datetime para que FastAPI pueda hacer JSON."""
    from bson import ObjectId
    from datetime import datetime
    if isinstance(doc, dict):
        out = {}
        for k, v in doc.items():
            key = "id" if k == "_id" else k
            out[key] = _serialize_bson(v)
        return out
    if isinstance(doc, list):
        return [_serialize_bson(v) for v in doc]
    if isinstance(doc, ObjectId):
        return str(doc)
    if isinstance(doc, datetime):
        return doc.isoformat()
    return doc


# ── Pydantic models ───────────────────────────────────────────────────────────
class LookupRequest(BaseModel):
    name: str | None = None
    policy_number: str | None = None
    phone: str | None = None
    cedula: str | None = None


class ClaimDataInput(BaseModel):
    location: str = ""
    incident_type: str = "collision"
    has_injuries: bool = False
    third_party_present: bool = False
    vehicle_drivable: bool = True
    visible_damage: str = ""
    third_party_plate_available: bool = False


class CreateClaimRequest(BaseModel):
    policy_number: str
    claim_data: ClaimDataInput
    transcript: list = []
    fnol_call_id: str = ""


class TriggerHandoffRequest(BaseModel):
    claim_number: str
    phone: str


class AddEventRequest(BaseModel):
    claim_number: str
    event_type: str
    actor_type: str = "system"
    actor_name: str = "Sistema"
    payload: dict = {}


class TextSearchRequest(BaseModel):
    query: str
    limit: int = 10


class PhotoSearchRequest(BaseModel):
    image_base64: str
    mime_type: str = "image/jpeg"
    limit: int = 10
    exclude_claim_number: str | None = None


class FraudCheckRequest(BaseModel):
    image_base64: str
    mime_type: str = "image/jpeg"
    current_policy_number: str
    current_claim_number: str | None = None
    threshold: float = 0.92


# ── FNOL endpoints ────────────────────────────────────────────────────────────
@router.post("/lookup-policyholder")
async def lookup_policyholder(body: LookupRequest):
    if not any([body.policy_number, body.phone, body.name, body.cedula]):
        raise HTTPException(status_code=422,
                            detail="Provide at least one of: policy_number, phone, name, cedula")
    svc = SuraService()
    return await svc.lookup_policyholder(body.policy_number, body.phone, body.name, body.cedula)


@router.post("/create-claim")
async def create_claim(body: CreateClaimRequest):
    svc = SuraService()
    result = await svc.create_claim(
        policy_number=body.policy_number,
        claim_data=body.claim_data.model_dump(),
        transcript=body.transcript,
        fnol_call_id=body.fnol_call_id,
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Policyholder not found"))
    return result


@router.post("/trigger-whatsapp-handoff")
async def trigger_whatsapp_handoff(body: TriggerHandoffRequest):
    svc = SuraService()
    result = await svc.trigger_whatsapp_handoff(body.claim_number, body.phone)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Claim not found"))
    return result


@router.get("/latest-claim")
async def get_latest_claim():
    svc = SuraService()
    claim = await svc.get_latest_claim()
    if not claim:
        return {"found": False, "message": "No hay reportes de voz todavía"}
    return {"found": True, "claim": claim}


@router.get("/claims")
async def list_claims(limit: int = 20, include_synthetic: bool = False):
    svc = SuraService()
    claims = await svc.list_claims(limit=limit, include_synthetic=include_synthetic)
    return {"claims": claims, "count": len(claims)}


@router.get("/claim/{claim_number}")
async def get_claim(claim_number: str):
    svc = SuraService()
    claim = await svc.get_claim_by_number(claim_number)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    return {"found": True, "claim": claim}


@router.get("/evidence-link/{claim_number}")
async def get_evidence_link(claim_number: str):
    svc = SuraService()
    result = await svc.get_evidence_link(claim_number)
    if not result:
        raise HTTPException(status_code=404, detail="Claim not found")
    return result


@router.get("/events/{claim_number}")
async def get_events(claim_number: str):
    svc = SuraService()
    events = await svc.get_events(claim_number)
    return {"claim_number": claim_number, "events": events}


@router.get("/conversation/{claim_number}")
async def get_conversation(claim_number: str):
    """Vista de drill-down: voz + WhatsApp + fotos del siniestro."""
    svc = SuraService()
    return await svc.get_conversation(claim_number)


@router.post("/event")
async def add_event(body: AddEventRequest):
    svc = SuraService()
    result = await svc.add_event(
        claim_number=body.claim_number,
        event_type=body.event_type,
        actor_type=body.actor_type,
        actor_name=body.actor_name,
        payload=body.payload,
    )
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error", "Claim not found"))
    return result


# ── MongoDB Atlas showcase endpoints ──────────────────────────────────────────
@router.get("/customer-360/{policy_number}")
async def customer_360(policy_number: str):
    """Vista 360 del cliente en UN solo documento agregado.

    Showcase MongoDB: $lookup + $addFields combinan policyholder + claims +
    photos + stats calculadas — sin JOINs, sin múltiples queries.
    """
    doc = await get_customer_360(policy_number)
    if not doc:
        raise HTTPException(status_code=404, detail="Policyholder not found")
    return {"policy_number": policy_number, "data": _serialize_bson(doc)}


@router.get("/customer-360-debug/{policy_number}")
async def customer_360_debug(policy_number: str):
    """Variante 'showcase' del customer-360.

    Devuelve también: aggregation pipeline en texto, tamaño en bytes y conteos
    rápidos del documento. Útil para el panel "ver documento Mongo" del demo.
    """
    result = await get_customer_360_debug(policy_number)
    if not result:
        raise HTTPException(status_code=404, detail="Policyholder not found")
    return {
        "policy_number": policy_number,
        "document": _serialize_bson(result["document"]),
        "pipeline": result["pipeline"],
        "size_bytes": result["size_bytes"],
        "counts": result["counts"],
    }


@router.post("/search/text")
async def search_by_text(body: TextSearchRequest):
    """Hybrid search texto → imagen.

    Voyage Multimodal-3 produce embeddings en el MISMO espacio para texto e
    imagen. Una query 'auto azul daño frontal Bogotá' recupera fotos visualmente
    cercanas a esa descripción.
    """
    hits = await find_similar_claims_by_text(body.query, limit=body.limit)
    grouped = await group_by_claim(hits)
    return {
        "query": body.query,
        "results_count": len(hits),
        "claims_count": len(grouped),
        "photos": [_serialize_bson(h) for h in hits],
        "claims": [_serialize_bson(g) for g in grouped],
    }


@router.post("/search/photo")
async def search_by_photo(body: PhotoSearchRequest):
    """Vector search por foto. Subes una imagen → encuentra similares en BD."""
    hits = await find_similar_photos_by_image_b64(
        body.image_base64,
        mime_type=body.mime_type,
        limit=body.limit,
        exclude_claim_number=body.exclude_claim_number,
    )
    grouped = await group_by_claim(hits)
    return {
        "results_count": len(hits),
        "claims_count": len(grouped),
        "photos": [_serialize_bson(h) for h in hits],
        "claims": [_serialize_bson(g) for g in grouped],
    }


@router.post("/fraud-check")
async def fraud_check(body: FraudCheckRequest):
    """Detección de fraude: foto subida → match con OTRA póliza = high_risk."""
    result = await detect_fraud(
        body.image_base64,
        current_policy_number=body.current_policy_number,
        current_claim_number=body.current_claim_number,
        threshold=body.threshold,
    )
    return _serialize_bson(result)


# ── Vapi webhook ──────────────────────────────────────────────────────────────
async def _handle_sura_tool(function_name: str, args: dict, call_id: str, caller_phone: str = "") -> str:
    svc = SuraService()

    if function_name == "lookup_policyholder":
        result = await svc.lookup_policyholder(
            policy_number=args.get("policy_number") or None,
            phone=args.get("phone") or None,
            name=args.get("name") or None,
            cedula=args.get("cedula") or None,
            caller_phone=caller_phone or None,
        )
        if not result.get("found"):
            return json.dumps({"found": False, "message": result["message_for_agent"]}, ensure_ascii=False)
        if result.get("multiple_matches"):
            return json.dumps({
                "found": True, "multiple_matches": True,
                "options": result.get("options", []),
                "message": result["message_for_agent"],
            }, ensure_ascii=False)
        ph = result["policyholder"]
        v = ph["vehicle"]
        return json.dumps({
            "found": True,
            "identification_method": result.get("identification_method", "policy_number"),
            "needs_confirmation": result.get("needs_confirmation", False),
            "policy_number": ph["policy_number"],
            "name": ph["name"],
            "vehicle": f"{v.get('year')} {v.get('make')} {v.get('model')} {v.get('color', '')}".strip(),
            "plan": ph["policy"]["plan"],
            "policy_status": ph["policy"]["status"],
            "previous_claims": ph["previous_claims_count"],
            "message": result["message_for_agent"],
        }, ensure_ascii=False)

    if function_name == "create_claim":
        policy_number = (args.get("policy_number") or "").strip()
        if not policy_number:
            return json.dumps({"success": False,
                               "message": "Necesito el número de póliza para registrar el siniestro."},
                              ensure_ascii=False)
        location = (args.get("location") or "").strip()
        if not location:
            return json.dumps({"success": False,
                               "message": "Necesito la ubicación del accidente para continuar."},
                              ensure_ascii=False)
        claim_data = {
            "location": location,
            "incident_type": args.get("incident_type", "other"),
            "has_injuries": bool(args.get("has_injuries", False)),
            "third_party_present": bool(args.get("third_party_present", False)),
            "vehicle_drivable": bool(args.get("vehicle_drivable", True)),
            "visible_damage": args.get("visible_damage", ""),
            "third_party_plate_available": bool(args.get("third_party_plate_available", False)),
        }
        result = await svc.create_claim(
            policy_number=policy_number, claim_data=claim_data,
            transcript=[], fnol_call_id=call_id,
        )
        if not result.get("success"):
            return json.dumps({
                "success": False,
                "message": "No encontré la póliza con ese número. ¿Me puede confirmar el número de póliza?",
            }, ensure_ascii=False)
        adj = result.get("adjuster", {})
        return json.dumps({
            "success": True,
            "claim_number": result["claim_number"],
            "claim_number_spoken": result.get("claim_number_spoken", ""),
            "adjuster_name": adj.get("name", ""),
            "eta_minutes": adj.get("eta_minutes", 0),
            "message": result["message_for_agent"],
        }, ensure_ascii=False)

    if function_name in ("request_photos_handoff", "trigger_whatsapp_handoff"):
        claim_number = (args.get("claim_number") or "").strip()
        phone = (args.get("phone") or "").strip()
        if not claim_number:
            return json.dumps({"success": False,
                               "message": "Necesito el número de folio para enviar el mensaje."},
                              ensure_ascii=False)
        result = await svc.trigger_whatsapp_handoff(claim_number, phone)
        status = result.get("status", "")
        if status == "sent":
            message = (
                "Le acabo de enviar un mensaje a su teléfono con un enlace. "
                "Tóquelo para continuar por WhatsApp y enviar las fotos del vehículo."
            )
        elif status in ("failed", "sms_not_configured"):
            message = (
                "Su folio ya está registrado. En unos minutos recibirá un mensaje "
                "con instrucciones; si no llega, un perito le contactará."
            )
        else:
            message = "Su folio está registrado y procesándose."
        return json.dumps({"success": True, "message": message}, ensure_ascii=False)

    logger.warning("SURA webhook: función no reconocida '%s'", function_name)
    return json.dumps({"error": True, "message": "Esa acción no está disponible."},
                      ensure_ascii=False)


async def _save_sura_conversation(call_id: str, report: dict) -> None:
    """Persiste la conversación Vapi en sura_messages."""
    from datetime import datetime
    from app.database import get_atlas_db

    if not call_id:
        return
    db = get_atlas_db()
    biz = await db.sura_businesses.find_one({"slug": "sura"})
    bid = biz["_id"] if biz else None

    messages = []
    for msg in report.get("messages", []) or []:
        role = (msg.get("role") or "").lower()
        if role not in ("user", "assistant", "bot"):
            continue
        content = msg.get("message", "") or msg.get("content", "")
        if content:
            messages.append({
                "role": role, "content": content,
                "timestamp": msg.get("time") or msg.get("timestamp"),
            })

    await db.sura_voice_conversations.update_one(
        {"call_id": call_id},
        {"$set": {
            "call_id": call_id,
            "business_id": bid,
            "transcript": report.get("transcript", "") or "",
            "messages": messages,
            "summary": report.get("summary", "") or "",
            "recording_url": report.get("recordingUrl", "") or "",
            "duration_seconds": float(report.get("durationSeconds", 0) or 0),
            "ended_reason": report.get("endedReason", "") or "",
            "cost_usd": float(report.get("cost", 0) or 0),
            "created_at": datetime.utcnow(),
        }},
        upsert=True,
    )


@router.post("/vapi-webhook")
async def sura_vapi_webhook(request: Request):
    body = await request.json()
    message = body.get("message", {})
    msg_type = message.get("type", "")

    call_info = message.get("call", {})
    call_id = call_info.get("id", "")

    customer = call_info.get("customer", {}) or message.get("customer", {}) or {}
    caller_phone = (
        customer.get("number", "")
        or (call_info.get("phoneNumber") or {}).get("number", "")
        or (message.get("phoneNumber") or {}).get("number", "")
        or ""
    )

    logger.info("SURA vapi-webhook: type=%s call_id=%s caller_phone=%s",
                msg_type, call_id, bool(caller_phone))

    if msg_type == "end-of-call-report":
        try:
            await _save_sura_conversation(call_id, message)
        except Exception as e:
            logger.warning("save sura conversation failed: %s", e)
        return {"results": []}

    if msg_type != "tool-calls":
        return {"results": []}

    results = []
    for tool_call in message.get("toolCallList", []):
        tc_id = tool_call.get("id", "")
        fn = tool_call.get("function", {})
        name = fn.get("name", "")
        args = fn.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, ValueError):
                args = {}
        try:
            result_text = await _handle_sura_tool(name, args, call_id, caller_phone)
        except Exception as e:
            logger.error("SURA tool '%s' falló: %s", name, e, exc_info=True)
            result_text = json.dumps({
                "error": True,
                "message": "Hubo un problema procesando su solicitud. Por favor intente de nuevo.",
            }, ensure_ascii=False)
        results.append({"toolCallId": tc_id, "result": result_text})

    return {"results": results}


# ── WhatsApp inbound ──────────────────────────────────────────────────────────
async def handle_sura_whatsapp_body(body: dict) -> dict:
    """Procesa un body de Evolution API ya parseado.

    Función pública para que el dispatcher de WhatsApp pueda delegar aquí
    cuando detecta un folio SR-* sin tener que volver a parsear el request.
    """
    data = body.get("data") or {}
    key = data.get("key") or {}
    if key.get("fromMe"):
        return {"action": "ignored_outgoing"}

    msg_type = data.get("messageType", "")
    message = data.get("message") or {}
    sender_jid = key.get("remoteJid", "") or ""
    sender_phone = sender_jid.split("@")[0] if "@" in sender_jid else sender_jid
    push_name = data.get("pushName", "") or ""

    text = ""
    if msg_type == "conversation":
        text = message.get("conversation", "") or ""
    elif msg_type == "extendedTextMessage":
        text = (message.get("extendedTextMessage") or {}).get("text", "") or ""
    elif msg_type == "imageMessage":
        text = (message.get("imageMessage") or {}).get("caption", "") or ""

    svc = SuraService()

    # 1) Folio explícito
    match = _SR_FOLIO_RE.search(text)
    claim_number = match.group(0).upper() if match else None
    has_folio = bool(claim_number)

    # 2) Fallback por sender_jid
    if not claim_number and sender_jid:
        claim_number = await svc.find_claim_by_sender_jid(sender_jid)

    # 3) Fallback por teléfono (solo si no es LID)
    if not claim_number and sender_phone and "@lid" not in sender_jid:
        claim_number = await svc.find_claim_by_phone(sender_phone)

    if not claim_number:
        return {"action": "not_sura"}

    from app.services.evolution_service import EvolutionService
    evo = EvolutionService()
    reply_target = sender_jid if "@lid" in sender_jid else sender_phone

    # Si vino con folio: asociar y mandar welcome (primer mensaje del usuario tras el SMS)
    if has_folio:
        await svc.associate_sender(claim_number, sender_jid, push_name)
        if msg_type in ("conversation", "extendedTextMessage"):
            await svc.log_message(
                claim_number, "in", "whatsapp", "text", content=text,
            )
            welcome = await svc.build_welcome_message(claim_number)
            if welcome and evo.configured:
                sent = await evo.send_text(reply_target, welcome)
                if sent:
                    await svc.log_message(claim_number, "out", "whatsapp", "text", content=welcome)
            return {"action": "welcome_sent", "claim_number": claim_number}

    # ── Procesar imagen ──
    if msg_type == "imageMessage":
        if not evo.configured:
            return {"action": "evolution_not_configured", "claim_number": claim_number}

        media = await evo.download_media(key)
        if not media:
            return {"action": "media_download_failed", "claim_number": claim_number}
        image_bytes, mime = media

        # Validar + persistir con ImageValidator (Claude)
        result = await svc.process_inbound_photo(
            claim_number=claim_number,
            image_bytes=image_bytes,
            mime_type=mime,
            sender_phone=sender_phone,
        )
        image_url = result.get("image_url", "")

        # Log inbound image
        await svc.log_message(
            claim_number, "in", "whatsapp", "image",
            content=text or "", image_url=image_url,
        )

        # Si fue aceptada → embed con Voyage para vector search demo
        if result.get("action") == "accepted":
            try:
                b64 = base64.b64encode(image_bytes).decode()
                embs = await embed_image_base64([b64], mime_type=mime, input_type="document")
                embedding = embs[0] if embs else None
            except Exception as e:
                logger.warning("Voyage embedding falló para inbound photo: %s", e)
                embedding = None

            from datetime import datetime, timezone
            from app.database import get_atlas_db
            db = get_atlas_db()
            claim = await db.sura_claims.find_one({"claim_number": claim_number})
            if claim:
                await db.sura_claim_photos.insert_one({
                    "claim_id": claim["_id"],
                    "claim_number": claim_number,
                    "business_id": claim["business_id"],
                    "policy_number": claim["policy_number"],
                    "type": result.get("vehicle_part", "uploaded"),
                    "image_url": image_url,
                    "description": (result.get("validation") or {}).get("damage_description", "") or text or "Foto WhatsApp",
                    "source": "whatsapp_inbound",
                    "embedding": embedding,
                    "embedding_model": "voyage-multimodal-3" if embedding else None,
                    "embedding_at": datetime.now(timezone.utc) if embedding else None,
                    "received_at": datetime.now(timezone.utc),
                })

        # Reply al cliente (smart reply o rechazo)
        reply = result.get("reply_text")
        if reply and evo.configured:
            try:
                sent = await evo.send_text(reply_target, reply)
                if sent:
                    await svc.log_message(claim_number, "out", "whatsapp", "text", content=reply)
            except Exception:
                pass

        return {
            "action": result.get("action", "unknown"),
            "claim_number": claim_number,
            "image_url": image_url,
            "vehicle_part": result.get("vehicle_part"),
            "validation": result.get("validation"),
        }

    # Texto sin folio (post-bienvenida): log y acknowledge
    if msg_type in ("conversation", "extendedTextMessage") and text:
        await svc.log_message(claim_number, "in", "whatsapp", "text", content=text)

    return {"action": "acknowledged", "claim_number": claim_number}


@router.post("/whatsapp-inbound")
async def whatsapp_inbound(request: Request):
    """Endpoint REST: parsea y delega a handle_sura_whatsapp_body."""
    body = await request.json()
    return await handle_sura_whatsapp_body(body)
