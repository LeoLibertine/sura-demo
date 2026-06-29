"""
Service del demo SURA Colombia (Atlas).

Service compacto contra MongoDB Atlas (get_atlas_db()) con tono colombiano formal.

Incluye:
- Helpers de pronunciación de folios
- Estructura de status / events
- WhatsApp handoff (prefijo SURA en el mensaje)
"""
import logging
import re
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from bson import ObjectId
from pymongo import ReturnDocument

from app.config import settings
from app.database import get_atlas_db
from app.services.sms_service import SmsService, normalize_phone_mx
from app.services.image_validator import ImageValidator

logger = logging.getLogger(__name__)

_UPLOAD_DIR = Path(__file__).resolve().parent.parent / "static" / "uploads" / "sura"

# Etiquetas en español para clasificación de fotos
_PART_LABELS = {
    "front": "frente",
    "rear": "parte trasera",
    "left_side": "costado izquierdo",
    "right_side": "costado derecho",
    "interior": "interior",
    "license_plate": "placa",
    "general": "vehículo",
    "unknown": "vehículo",
}
_SEVERITY_LABELS = {"minor": "leve", "moderate": "moderado", "severe": "severo"}
_REQUIRED_PARTS = ["front", "rear", "right_side", "left_side"]
_TARGET_PHOTOS = 4  # umbral mínimo de fotos válidas para declarar evidencia completa


def _normalize_plate(p: str) -> str:
    return re.sub(r"[\s\-]", "", (p or "").upper())


def _build_smart_reply(
    claim: dict, validation: dict, new_count: int,
    already_received: list, this_part: str,
) -> str:
    """Mensaje conversacional con detalles del análisis IA + qué falta enviar."""
    claim_number = claim.get("claim_number", "")
    vehicle = claim.get("vehicle") or {}
    expected_color = (vehicle.get("color") or "").lower()
    expected_plate = vehicle.get("plate") or ""
    expected_make = vehicle.get("make") or ""
    expected_model = vehicle.get("model") or ""

    sentences = []
    detected_color = (validation.get("vehicle_color") or "").lower()

    # 1) Identificación del vehículo
    if expected_color and detected_color and detected_color != expected_color:
        sentences.append(
            f"⚠️ Recibí tu foto. Veo un auto {detected_color}, pero tu póliza "
            f"registra un {expected_color} {expected_make} {expected_model}".strip()
        )
    elif expected_make:
        veh_str = " ".join(filter(None, [
            expected_color or detected_color, expected_make, expected_model
        ])).strip()
        sentences.append(f"Recibí tu foto. Veo tu {veh_str}")
    else:
        part_label = _PART_LABELS.get(this_part, "vehículo")
        sentences.append(f"Recibí tu foto del {part_label}")

    # 2) Placa
    plate_text = (validation.get("license_plate_text") or "").strip()
    if plate_text:
        if expected_plate and _normalize_plate(plate_text) == _normalize_plate(expected_plate):
            sentences.append(f"placa {plate_text} ✅ coincide con tu póliza")
        else:
            sentences.append(f"placa visible: {plate_text}")

    # 3) Zona de daño (sin severidad: eso queda en el dashboard interno)
    damage_zone = validation.get("damage_zone") or ""
    if damage_zone:
        sentences.append(f"daño visible en {damage_zone}")

    # 4) Progreso: pedir explícitamente la siguiente foto
    total_count = len(already_received) + 1
    if total_count >= _TARGET_PHOTOS:
        next_action = (
            f"\n\n*Ya tengo las {total_count} fotos para tu reporte {claim_number}.* "
            "El perito revisará la evidencia y se comunicará contigo en breve. "
            "Gracias por tu cooperación."
        )
    else:
        received_types = {p.get("type") for p in already_received} | {this_part}
        missing = [p for p in _REQUIRED_PARTS if p not in received_types]
        if missing:
            next_label = _PART_LABELS.get(missing[0], "vehículo")
            next_action = (
                f"\n\nLlevo {total_count} de {_TARGET_PHOTOS} fotos. "
                f"Mándame ahora la *foto del {next_label}* del vehículo."
            )
        else:
            next_action = (
                f"\n\nLlevo {total_count} de {_TARGET_PHOTOS} fotos. "
                "Mándame una foto más desde otro ángulo del vehículo."
            )

    return ". ".join(sentences) + "." + next_action

_INCIDENT_LABELS = {
    "rear_end_collision": "Alcance trasero",
    "side_collision": "Colisión lateral",
    "front_collision": "Choque frontal",
    "fixed_object_collision": "Choque contra objeto fijo",
    "collision": "Colisión",
    "other": "Otro",
}

_ADJUSTER_MOCK = {
    "name": "Ana María Vargas",
    "phone": "+573015550199",
    "eta_minutes": 25,
    "live_location_url": "https://maps.google.com/maps?q=4.6097,-74.0817&z=16",
}

_PHOTOS_REQUESTED = [
    "Foto del frente",
    "Foto de la parte trasera",
    "Foto del costado derecho",
    "Foto del costado izquierdo",
]

_DIGIT_TO_WORD = {
    "0": "cero", "1": "uno", "2": "dos", "3": "tres", "4": "cuatro",
    "5": "cinco", "6": "seis", "7": "siete", "8": "ocho", "9": "nueve",
}
_LETTER_TO_WORD = {
    "A": "a", "B": "be", "C": "ce", "D": "de", "E": "e", "F": "efe",
    "G": "ge", "H": "hache", "I": "i", "J": "jota", "K": "ka", "L": "ele",
    "M": "eme", "N": "ene", "O": "o", "P": "pe", "Q": "cu", "R": "erre",
    "S": "ese", "T": "te", "U": "u", "V": "ve", "W": "doble u", "X": "equis",
    "Y": "i griega", "Z": "zeta",
}


def _spell_folio(folio: str) -> str:
    parts = []
    for ch in (folio or "").upper():
        if ch.isdigit():
            parts.append(_DIGIT_TO_WORD[ch])
        elif ch.isalpha():
            parts.append(_LETTER_TO_WORD.get(ch, ch.lower()))
        elif ch == "-":
            parts.append("guion")
    return ", ".join(parts)


def _serialize(value):
    if isinstance(value, dict):
        return {("id" if k == "_id" else k): _serialize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_serialize(v) for v in value]
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else digits


def _is_valid_phone(phone: str) -> bool:
    digits = re.sub(r"\D", "", phone or "")
    return len(digits) >= 10


def _first_name(full_name: str) -> str:
    return full_name.split()[0] if full_name else "asegurado"


def _tenure_months(start_date: datetime, now: datetime) -> int:
    if isinstance(start_date, datetime):
        sd = start_date if start_date.tzinfo else start_date.replace(tzinfo=timezone.utc)
        return max(0, (now - sd).days // 30)
    return 0


def _lookup_message(ph: dict, prev_claims: int) -> str:
    name = _first_name(ph["insured"]["full_name"])
    v = ph.get("vehicle", {})
    vehicle = f"{v.get('year', '')} {v.get('make', '')} {v.get('model', '')}".strip()
    plan = ph.get("coverage", {}).get("plan", "").replace("_", " ")
    if prev_claims == 0:
        note = "Es su primer reporte con SURA, así que lo procesaré con prioridad."
    elif prev_claims == 1:
        note = "Tiene un reporte previo con SURA."
    else:
        note = f"Tiene {prev_claims} reportes previos con SURA."
    return (
        f"Listo, {name}, ya lo tengo identificado. "
        f"Veo su {vehicle} con cobertura {plan} vigente. {note}"
    )


def _confirmation_message(ph: dict) -> str:
    full_name = ph["insured"]["full_name"]
    name = _first_name(full_name)
    v = ph.get("vehicle", {})
    vehicle = f"{v.get('year', '')} {v.get('make', '')} {v.get('model', '')}".strip()
    return (
        f"Veo que este número está registrado a nombre de {full_name}, "
        f"con un {vehicle}. ¿Es usted, {name}?"
    )


def _create_claim_message(full_name: str, claim_number: str, adjuster_name: str, eta: int) -> str:
    name = _first_name(full_name)
    spoken = _spell_folio(claim_number)
    return (
        f"Listo, {name}. Su folio es {claim_number} (pronunciado: {spoken}). "
        f"Le asigné a {adjuster_name}, llega en aproximadamente {eta} minutos. "
        "Le envío un mensaje a su teléfono con instrucciones para las fotos."
    )


# ── service ───────────────────────────────────────────────────────────────────
class SuraService:

    def __init__(self):
        self.db = get_atlas_db()
        self._http = httpx.AsyncClient(timeout=10.0)

    async def _sura_business(self) -> dict:
        biz = await self.db.sura_businesses.find_one({"slug": "sura"})
        if not biz:
            raise RuntimeError("Business 'sura' no encontrado en Atlas")
        return biz

    async def _next_claim_number(self, business_id: ObjectId) -> tuple[int, str]:
        counter_key = f"{business_id}_claims"
        doc = await self.db.sura_counters.find_one_and_update(
            {"_id": counter_key},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        seq = doc["seq"]
        year = datetime.now(timezone.utc).year
        return seq, f"SR-{year}-{seq:04d}"

    async def _find_all_by_phone(self, phone: str, business_id: ObjectId) -> list[dict]:
        norm = _normalize_phone(phone)
        if not norm:
            return []
        matches = []
        async for ph in self.db.sura_policyholders.find({"business_id": business_id}):
            stored = _normalize_phone(ph.get("insured", {}).get("phone", ""))
            if stored and stored == norm:
                matches.append(ph)
        return matches

    async def _build_single_match(self, ph: dict, method: str, needs_confirmation: bool) -> dict:
        now = datetime.now(timezone.utc)
        prev = await self.db.sura_claims.count_documents({"policyholder_id": ph["_id"]})
        coverage = ph.get("coverage", {})
        tenure = _tenure_months(coverage.get("start_date"), now)

        message = _confirmation_message(ph) if needs_confirmation else _lookup_message(ph, prev)

        return {
            "found": True,
            "identification_method": method,
            "needs_confirmation": needs_confirmation,
            "policyholder": {
                "policy_number": ph["policy_number"],
                "name": ph["insured"]["full_name"],
                "phone": ph["insured"]["phone"],
                "cedula": ph["insured"].get("cedula"),
                "vehicle": ph.get("vehicle", {}),
                "policy": {
                    "plan": coverage.get("plan"),
                    "deductible_pct": coverage.get("deductible_pct"),
                    "start_date": coverage.get("start_date").isoformat() if isinstance(coverage.get("start_date"), datetime) else None,
                    "end_date": coverage.get("end_date").isoformat() if isinstance(coverage.get("end_date"), datetime) else None,
                    "sum_insured_cop": coverage.get("sum_insured_cop"),
                    "status": ph.get("status"),
                },
                "tenure_months": tenure,
                "previous_claims_count": prev,
            },
            "message_for_agent": message,
        }

    @staticmethod
    def _no_match() -> dict:
        return {
            "found": False,
            "message_for_agent": (
                "No encontré su póliza con esos datos. "
                "¿Me podría dar su número de póliza o cédula?"
            ),
        }

    async def lookup_policyholder(
        self,
        policy_number: str | None,
        phone: str | None,
        name: str | None,
        cedula: str | None = None,
        caller_phone: str | None = None,
    ) -> dict:
        biz = await self._sura_business()
        bid = biz["_id"]

        if policy_number:
            ph = await self.db.sura_policyholders.find_one(
                {"business_id": bid, "policy_number": policy_number}
            )
            if not ph:
                return self._no_match()
            return await self._build_single_match(ph, "policy_number", needs_confirmation=False)

        if cedula:
            ph = await self.db.sura_policyholders.find_one(
                {"business_id": bid, "insured.cedula": cedula.strip()}
            )
            if ph:
                return await self._build_single_match(ph, "cedula", needs_confirmation=False)
            return self._no_match()

        if phone:
            matches = await self._find_all_by_phone(phone, bid)
            if len(matches) == 1:
                return await self._build_single_match(matches[0], "phone", needs_confirmation=True)
            if len(matches) > 1:
                return {
                    "found": True, "multiple_matches": True,
                    "identification_method": "phone",
                    "message_for_agent": "Veo varias pólizas para este número. ¿Cuál vehículo tuvo el accidente?",
                    "options": [
                        {"policy_number": m["policy_number"], "name": m["insured"]["full_name"]}
                        for m in matches
                    ],
                }
            if not name:
                return self._no_match()

        if name:
            pattern = re.compile(re.escape(name.strip()), re.IGNORECASE)
            ph = await self.db.sura_policyholders.find_one(
                {"business_id": bid, "insured.full_name": pattern}
            )
            if ph:
                return await self._build_single_match(ph, "name", needs_confirmation=False)
            return self._no_match()

        if caller_phone:
            matches = await self._find_all_by_phone(caller_phone, bid)
            if len(matches) == 1:
                return await self._build_single_match(matches[0], "caller_phone", needs_confirmation=True)
            if len(matches) > 1:
                return {
                    "found": True, "multiple_matches": True,
                    "identification_method": "caller_phone",
                    "message_for_agent": "Veo varias pólizas para este número. ¿Cuál vehículo tuvo el accidente?",
                    "options": [
                        {"policy_number": m["policy_number"], "name": m["insured"]["full_name"]}
                        for m in matches
                    ],
                }

        return self._no_match()

    async def create_claim(
        self,
        policy_number: str,
        claim_data: dict,
        transcript: list,
        fnol_call_id: str,
    ) -> dict:
        biz = await self._sura_business()
        bid = biz["_id"]

        ph = await self.db.sura_policyholders.find_one(
            {"business_id": bid, "policy_number": policy_number}
        )
        if not ph:
            return {"success": False, "error": "Policyholder not found", "policy_number": policy_number}

        seq, claim_number = await self._next_claim_number(bid)
        now = datetime.now(timezone.utc)

        adjuster = {**_ADJUSTER_MOCK, "assigned_at": now}

        accident = {
            "date": now,
            "location": claim_data.get("location", ""),
            "city": (claim_data.get("location", "").split(",")[-1].strip() or "Bogotá"),
            "description": claim_data.get("visible_damage", ""),
            "type": claim_data.get("incident_type", "collision"),
            "injuries_reported": claim_data.get("has_injuries", False),
            "third_parties_involved": claim_data.get("third_party_present", False),
            "vehicle_drivable": claim_data.get("vehicle_drivable", True),
            "third_party_plate_available": claim_data.get("third_party_plate_available", False),
        }

        claim_doc = {
            "claim_number": claim_number,
            "business_id": bid,
            "policyholder_id": ph["_id"],
            "policy_number": policy_number,
            "status": "whatsapp_pending",
            "priority": "urgent" if claim_data.get("has_injuries") else "normal",
            "source": "voice",
            "fnol_channel": "voice",
            "fnol_call_id": fnol_call_id or "",
            "fnol_captured_at": now,
            "accident": accident,
            "customer_snapshot": {
                "full_name": ph["insured"]["full_name"],
                "phone": ph["insured"]["phone"],
                "email": ph["insured"].get("email", ""),
                "cedula": ph["insured"].get("cedula", ""),
            },
            "vehicle": {**ph.get("vehicle", {})},
            "adjuster": adjuster,
            "whatsapp": {
                "handoff_sent": False,
                "photos_received": [],
            },
            "transcript": transcript or [],
            "status_history": [
                {"status": "whatsapp_pending", "at": now, "actor": "voice_agent",
                 "note": "Reporte inicial capturado por voz"}
            ],
            "created_at": now,
            "updated_at": now,
        }

        result = await self.db.sura_claims.insert_one(claim_doc)
        claim_id = result.inserted_id

        await self.db.sura_claim_events.insert_one({
            "claim_id": claim_id, "claim_number": claim_number, "business_id": bid,
            "event_type": "claim_created", "actor_type": "voice_agent", "actor_name": "SURA",
            "data": {"from_status": None, "to_status": "whatsapp_pending",
                     "note": f"Reporte creado. Folio {claim_number}."},
            "technical": {"provider": "vapi", "call_id": fnol_call_id or ""},
            "session_id": fnol_call_id or None,
            "created_at": now,
        })

        return {
            "success": True,
            "claim_number": claim_number,
            "claim_number_spoken": _spell_folio(claim_number),
            "claim_id": str(claim_id),
            "adjuster": {"name": adjuster["name"], "eta_minutes": adjuster["eta_minutes"]},
            "message_for_agent": _create_claim_message(
                ph["insured"]["full_name"], claim_number,
                adjuster["name"], adjuster["eta_minutes"]
            ),
        }

    def _build_evidence_payload(self, claim: dict) -> dict:
        c = claim.get("customer_snapshot") or {}
        v = claim.get("vehicle") or {}
        acc = claim.get("accident") or {}
        adj = claim.get("adjuster") or {}

        full_name = c.get("full_name", "—")
        policy = claim.get("policy_number", "—")
        vehicle_str = " ".join(filter(None, [
            str(v.get("year", "")) if v.get("year") else "",
            v.get("make", ""), v.get("model", ""), v.get("color", ""),
        ])).strip() or "—"
        location = acc.get("location", "—")
        incident_h = _INCIDENT_LABELS.get(acc.get("type"), acc.get("type") or "—")
        damage = acc.get("description", "—")
        claim_number = claim.get("claim_number", "—")

        prefilled = (
            f"Hola, soy {full_name}.\n\n"
            "Quiero continuar con mi reporte de siniestro SURA.\n\n"
            f"Folio: {claim_number}\n"
            f"Póliza: {policy}\n"
            f"Vehículo: {vehicle_str}\n"
            f"Ubicación: {location}\n"
            f"Tipo: {incident_h}\n"
            f"Daño: {damage}\n"
            f"Perito asignado: {adj.get('name', '—')}\n"
            f"ETA: {adj.get('eta_minutes', 0)} minutos\n\n"
            "Adjunto fotos del vehículo:\n"
            "1. Frente\n2. Parte trasera\n3. Costado derecho\n4. Costado izquierdo"
        )

        raw = settings.sura_whatsapp_number or ""
        digits = re.sub(r"\D", "", raw)
        wa_url = f"https://wa.me/{digits}?text={urllib.parse.quote(prefilled)}" if digits else ""

        return {
            "prefilled_text": prefilled,
            "whatsapp_url": wa_url,
            "configured": bool(digits),
        }

    @staticmethod
    def _build_sms_text(claim_number: str, wa_url: str) -> str:
        if wa_url:
            return (
                f"SURA: su folio {claim_number} fue registrado. "
                f"Continúe por WhatsApp para enviar las fotos: {wa_url}"
            )
        return f"SURA: su folio {claim_number} fue registrado. Un perito lo contactará en breve."

    async def trigger_whatsapp_handoff(self, claim_number: str, phone: str) -> dict:
        claim = await self.db.sura_claims.find_one({"claim_number": claim_number})
        if not claim:
            return {"success": False, "error": "Claim not found"}

        if not _is_valid_phone(phone):
            phone = (claim.get("customer_snapshot") or {}).get("phone", "") or phone

        ev = self._build_evidence_payload(claim)
        sms_text = self._build_sms_text(claim_number, ev["whatsapp_url"])
        normalized = normalize_phone_mx(phone) if _is_valid_phone(phone) else None

        twilio_ready = bool(
            settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_phone_number
        )

        sms_sent, sms_error = False, None
        if not normalized:
            status = "failed"; sms_error = "no_valid_phone"
        elif not twilio_ready:
            status = "sms_not_configured"
        else:
            try:
                sms_sent = await SmsService().send_sms(normalized, sms_text)
                status = "sent" if sms_sent else "failed"
                if not sms_sent:
                    sms_error = "twilio_returned_false"
            except Exception as e:
                status = "failed"; sms_error = str(e)[:200]

        now = datetime.now(timezone.utc)
        handoff = {
            "channel": "sms_to_whatsapp",
            "status": status,
            "sms_to": normalized,
            "sms_text": sms_text,
            "whatsapp_url": ev["whatsapp_url"],
            "prefilled_text": ev["prefilled_text"],
            "configured": ev["configured"],
            "sent_at": now if sms_sent else None,
            "error": sms_error,
            "updated_at": now,
        }
        await self.db.sura_claims.update_one(
            {"_id": claim["_id"]},
            {"$set": {
                "message_handoff": handoff,
                "whatsapp.handoff_requested": True,
                "whatsapp.handoff_requested_at": now,
                "whatsapp.photos_requested": _PHOTOS_REQUESTED,
                "whatsapp.last_message_at": now,
                "updated_at": now,
            }},
        )
        await self.db.sura_claim_events.insert_one({
            "claim_id": claim["_id"], "claim_number": claim_number,
            "business_id": claim["business_id"],
            "event_type": "whatsapp_handoff_requested", "actor_type": "system",
            "actor_name": "Sistema",
            "data": {"sms_status": status, "phone": normalized or "",
                     "photos_requested": _PHOTOS_REQUESTED},
            "created_at": now,
        })
        return {"success": True, "status": status, "sms_sent": sms_sent}

    async def _enrich_claim(self, claim: dict) -> dict:
        events = await self.db.sura_claim_events.find(
            {"claim_number": claim["claim_number"]}, sort=[("created_at", 1)],
        ).to_list(length=50)
        ph_doc = None
        if claim.get("policyholder_id"):
            ph_doc = await self.db.sura_policyholders.find_one({"_id": claim["policyholder_id"]})
        prev = 0
        if claim.get("policyholder_id"):
            prev = await self.db.sura_claims.count_documents({
                "policyholder_id": claim["policyholder_id"], "_id": {"$ne": claim["_id"]}
            })
        out = _serialize(claim)
        out["events"] = [_serialize(e) for e in events]
        out["policyholder"] = _serialize(ph_doc) if ph_doc else None
        out["previous_claims_count"] = prev
        return out

    async def get_latest_claim(self) -> dict | None:
        biz = await self._sura_business()
        claim = await self.db.sura_claims.find_one(
            {"business_id": biz["_id"], "source": "voice"},  # solo claims de voz, no synthetic_seed
            sort=[("created_at", -1)],
        )
        return await self._enrich_claim(claim) if claim else None

    async def get_claim_by_number(self, claim_number: str) -> dict | None:
        biz = await self._sura_business()
        claim = await self.db.sura_claims.find_one(
            {"business_id": biz["_id"], "claim_number": claim_number}
        )
        return await self._enrich_claim(claim) if claim else None

    async def list_claims(self, limit: int = 20, include_synthetic: bool = False) -> list[dict]:
        biz = await self._sura_business()
        filt = {"business_id": biz["_id"]}
        if not include_synthetic:
            filt["source"] = {"$ne": "synthetic_seed"}
        cursor = self.db.sura_claims.find(filt).sort("created_at", -1).limit(limit)
        claims = await cursor.to_list(length=limit)

        out = []
        for c in claims:
            wa = c.get("whatsapp", {}) or {}
            mh = c.get("message_handoff", {}) or {}
            v = c.get("vehicle", {}) or {}
            acc = c.get("accident", {}) or {}
            adj = c.get("adjuster", {}) or {}
            cs = c.get("customer_snapshot", {}) or {}

            mh_status = mh.get("status")
            if mh_status == "sent":
                handoff_status = "sent"
            elif mh_status == "failed":
                handoff_status = "failed"
            elif mh_status in ("ready", "sms_not_configured") or mh.get("configured") or wa.get("handoff_requested"):
                handoff_status = "ready"
            else:
                handoff_status = "pending"

            out.append({
                "claim_number": c["claim_number"],
                "status": c.get("status", ""),
                "created_at": c["created_at"].isoformat() if c.get("created_at") else None,
                "customer_name": cs.get("full_name", ""),
                "policy_number": c.get("policy_number", ""),
                "vehicle": " ".join(filter(None, [
                    str(v.get("year", "")) if v.get("year") else "",
                    v.get("make", ""), v.get("model", ""),
                ])).strip(),
                "incident_type": acc.get("type", ""),
                "location": acc.get("location", ""),
                "city": acc.get("city", ""),
                "injuries_reported": bool(acc.get("injuries_reported", False)),
                "third_parties_involved": bool(acc.get("third_parties_involved", False)),
                "adjuster_name": adj.get("name", ""),
                "eta_minutes": adj.get("eta_minutes", 0),
                "handoff_status": handoff_status,
                "photos_received": len(wa.get("photos_received", []) or []),
                "photos_total": _TARGET_PHOTOS,
                "source": c.get("source", ""),
            })
        return out

    async def get_evidence_link(self, claim_number: str) -> dict | None:
        biz = await self._sura_business()
        claim = await self.db.sura_claims.find_one(
            {"business_id": biz["_id"], "claim_number": claim_number}
        )
        if not claim:
            return None
        payload = self._build_evidence_payload(claim)
        return {
            "claim_number": claim_number,
            "whatsapp_url": payload["whatsapp_url"],
            "prefilled_text": payload["prefilled_text"],
            "configured": payload["configured"],
        }

    async def get_events(self, claim_number: str) -> list:
        events = await self.db.sura_claim_events.find(
            {"claim_number": claim_number}, sort=[("created_at", 1)],
        ).to_list(length=100)
        return [_serialize(e) for e in events]

    async def get_conversation(self, claim_number: str) -> dict:
        """Para la vista de drill-down: WhatsApp messages + voice transcript.

        Shape: { found, whatsapp[], voice[] }.
        """
        biz = await self._sura_business()
        claim = await self.db.sura_claims.find_one(
            {"business_id": biz["_id"], "claim_number": claim_number}
        )
        if not claim:
            return {"found": False, "whatsapp": [], "voice": []}

        # WhatsApp messages
        wa_docs = await self.db.sura_messages.find(
            {"claim_number": claim_number}, sort=[("created_at", 1)],
        ).to_list(length=500)
        whatsapp = [_serialize(m) for m in wa_docs]

        # Voice transcript desde sura_voice_conversations
        voice = []
        call_id = claim.get("fnol_call_id")
        if call_id:
            conv = await self.db.sura_voice_conversations.find_one({"call_id": call_id})
            if conv:
                voice = conv.get("messages", []) or []

        # Fotos recibidas para enriquecer la vista
        photos = await self.db.sura_claim_photos.find(
            {"claim_number": claim_number},
            {"embedding": 0},  # no traer el embedding gigante
        ).sort("received_at", 1).to_list(length=50)

        return {
            "found": True,
            "claim_number": claim_number,
            "whatsapp": whatsapp,
            "voice": voice,
            "photos": [_serialize(p) for p in photos],
        }

    async def add_event(self, claim_number: str, event_type: str,
                        actor_type: str, actor_name: str, payload: dict) -> dict:
        claim = await self.db.sura_claims.find_one({"claim_number": claim_number})
        if not claim:
            return {"success": False, "error": "Claim not found"}
        now = datetime.now(timezone.utc)
        await self.db.sura_claim_events.insert_one({
            "claim_id": claim["_id"], "claim_number": claim_number,
            "business_id": claim["business_id"],
            "event_type": event_type, "actor_type": actor_type, "actor_name": actor_name,
            "data": payload or {}, "created_at": now,
        })
        if event_type == "photo_received":
            entry = {
                "type": payload.get("photo_type", "unknown"),
                "description": payload.get("description", ""),
                "image_url": payload.get("image_url", ""),
                "received_at": now.isoformat(),
            }
            await self.db.sura_claims.update_one(
                {"_id": claim["_id"]},
                {"$push": {"whatsapp.photos_received": entry}, "$set": {"updated_at": now}},
            )
        else:
            await self.db.sura_claims.update_one(
                {"_id": claim["_id"]}, {"$set": {"updated_at": now}}
            )
        return {"success": True, "event_type": event_type, "claim_number": claim_number}

    # ── Inbound WhatsApp (foto recibida) ────────────────────────────────────
    async def find_claim_by_phone(self, phone: str) -> str | None:
        norm = _normalize_phone(phone)
        if not norm:
            return None
        biz = await self._sura_business()
        async for c in self.db.sura_claims.find(
            {"business_id": biz["_id"], "source": "voice"}
        ).sort("created_at", -1).limit(20):
            cs_phone = (c.get("customer_snapshot") or {}).get("phone", "")
            if _normalize_phone(cs_phone) == norm:
                return c["claim_number"]
        return None

    async def find_claim_by_sender_jid(self, sender_jid: str) -> str | None:
        if not sender_jid:
            return None
        biz = await self._sura_business()
        c = await self.db.sura_claims.find_one(
            {"business_id": biz["_id"], "whatsapp.sender_jid": sender_jid},
            sort=[("created_at", -1)],
        )
        return c["claim_number"] if c else None

    async def associate_sender(self, claim_number: str, sender_jid: str, push_name: str = "") -> None:
        if not sender_jid:
            return
        now = datetime.now(timezone.utc)
        await self.db.sura_claims.update_one(
            {"claim_number": claim_number},
            {"$set": {
                "whatsapp.sender_jid": sender_jid,
                "whatsapp.sender_push_name": push_name or "",
                "whatsapp.first_inbound_at": now,
                "updated_at": now,
            }},
        )

    async def build_welcome_message(self, claim_number: str) -> str:
        """Saludo automático tras el primer mensaje del asegurado con su folio."""
        claim = await self.db.sura_claims.find_one({"claim_number": claim_number})
        if not claim:
            return ""
        cs = claim.get("customer_snapshot") or {}
        adj = claim.get("adjuster") or {}
        first_name = ((cs.get("full_name") or "").split() or [""])[0]
        greet = f"¡Hola {first_name}!" if first_name else "¡Hola!"
        adj_name = adj.get("name", "el perito")
        eta = adj.get("eta_minutes", "")
        eta_line = (
            f"El perito {adj_name} está en camino, ETA {eta} minutos."
            if eta else f"El perito {adj_name} está en camino."
        )
        return (
            f"{greet} Recibí tu reporte *{claim_number}*.\n\n"
            "Antes que nada, ¿estás bien? ¿Necesitas atención médica o estás en un lugar seguro?\n\n"
            "Cuando estés listo, *mándame las fotos del vehículo*:\n"
            "1. Frente\n"
            "2. Parte trasera\n"
            "3. Costado derecho\n"
            "4. Costado izquierdo\n\n"
            f"{eta_line}"
        )

    async def process_inbound_photo(
        self,
        claim_number: str,
        image_bytes: bytes,
        mime_type: str,
        sender_phone: str,
    ) -> dict:
        """Valida foto con Claude vision, persiste si es del vehículo, rechaza si no.

        Returns: {action, reply_text, validation, vehicle_part?, image_url?}
        """
        claim = await self.db.sura_claims.find_one({"claim_number": claim_number})
        if not claim:
            return {"action": "claim_not_found", "reply_text": None, "validation": None}

        validator = ImageValidator()
        result = await validator.validate(image_bytes, mime_type)
        now = datetime.now(timezone.utc)

        # Error de API → log y aceptar foto sin clasificación
        if not result.get("ok"):
            logger.warning("SURA image validation error for %s: %s",
                           claim_number, result.get("error"))
            await self.db.sura_claim_events.insert_one({
                "claim_id": claim["_id"], "claim_number": claim_number,
                "business_id": claim["business_id"],
                "event_type": "photo_validation_error",
                "actor_type": "system", "actor_name": "Validador IA",
                "data": {"error": result.get("error"), "sender_phone": sender_phone},
                "technical": {"provider": "anthropic", "model": result.get("model")},
                "created_at": now,
            })
            return {"action": "validation_error", "reply_text": None, "validation": result}

        is_vehicle = bool(result.get("is_vehicle"))

        # No es un vehículo → rechazar
        if not is_vehicle:
            rejection_what = result.get("rejection_reason") or "no parece una foto del vehículo"
            reply_text = (
                f"Hola, recibí tu mensaje pero parece que la imagen {rejection_what}. "
                f"Para tu reporte {claim_number} necesito fotos claras del vehículo: "
                "frente, parte trasera y costados. ¿Me puedes mandar una foto del auto?"
            )
            await self.db.sura_claim_events.insert_one({
                "claim_id": claim["_id"], "claim_number": claim_number,
                "business_id": claim["business_id"],
                "event_type": "photo_rejected",
                "actor_type": "system", "actor_name": "Validador IA",
                "data": {
                    "rejection_reason": rejection_what,
                    "sender_phone": sender_phone,
                    "validation": {k: v for k, v in result.items() if k != "ok"},
                },
                "technical": {"provider": "anthropic", "model": result.get("model")},
                "created_at": now,
            })
            return {"action": "rejected", "reply_text": reply_text, "validation": result}

        # Es vehículo → guardar foto en disco
        vehicle_part = result.get("vehicle_part", "general") or "general"
        damage_desc = result.get("damage_description", "") or ""

        ext = "jpg"
        if "png" in mime_type: ext = "png"
        elif "webp" in mime_type: ext = "webp"
        elif "gif" in mime_type: ext = "gif"
        image_url = ""
        try:
            photo_id = uuid.uuid4().hex[:12]
            folder = _UPLOAD_DIR / claim_number
            folder.mkdir(parents=True, exist_ok=True)
            filename = f"{photo_id}.{ext}"
            (folder / filename).write_bytes(image_bytes)
            image_url = f"/static/uploads/sura/{claim_number}/{filename}"
        except Exception as e:
            logger.warning("SURA: no se pudo guardar imagen %s: %s", claim_number, e)

        photo_entry = {
            "type": vehicle_part,
            "description": damage_desc,
            "received_at": now.isoformat(),
            "source": "whatsapp_inbound",
            "image_url": image_url,
            "validation": {
                "vehicle_color": result.get("vehicle_color", ""),
                "license_plate_text": result.get("license_plate_text", ""),
                "license_plate_visible": result.get("license_plate_visible", False),
                "damage_zone": result.get("damage_zone", ""),
                "damage_type": result.get("damage_type", ""),
                "damage_severity": result.get("damage_severity", ""),
                "damage_visible": result.get("damage_visible", False),
                "is_damage_photo": result.get("is_damage_photo", False),
                "confidence": result.get("confidence", ""),
            },
        }

        await self.db.sura_claims.update_one(
            {"_id": claim["_id"]},
            {"$push": {"whatsapp.photos_received": photo_entry}, "$set": {"updated_at": now}},
        )

        await self.db.sura_claim_events.insert_one({
            "claim_id": claim["_id"], "claim_number": claim_number,
            "business_id": claim["business_id"],
            "event_type": "photo_received",
            "actor_type": "customer",
            "actor_name": (claim.get("customer_snapshot") or {}).get("full_name", "Asegurado"),
            "data": {
                "photo_type": vehicle_part,
                "description": damage_desc,
                "via": "whatsapp_inbound",
                "image_url": image_url,
                "validation": {k: v for k, v in result.items() if k != "ok"},
            },
            "technical": {"provider": "anthropic", "model": result.get("model")},
            "created_at": now,
        })

        photos_received = (claim.get("whatsapp", {}) or {}).get("photos_received", []) or []
        new_count = len(photos_received) + 1
        reply_text = _build_smart_reply(
            claim=claim, validation=result, new_count=new_count,
            already_received=photos_received, this_part=vehicle_part,
        )

        # Si llegamos al threshold y el status sigue en whatsapp_pending, avanzar
        # a 'evidence_complete'. Operación independiente: si falla, las fotos
        # quedan guardadas y solo el badge no se actualiza.
        if new_count >= _TARGET_PHOTOS and claim.get("status") == "whatsapp_pending":
            try:
                await self.db.sura_claims.update_one(
                    {"_id": claim["_id"]},
                    {
                        "$set": {"status": "evidence_complete", "updated_at": now},
                        "$push": {"status_history": {
                            "status": "evidence_complete", "at": now,
                            "actor": "system",
                            "note": f"{new_count} fotos válidas recibidas",
                        }},
                    },
                )
                await self.db.sura_claim_events.insert_one({
                    "claim_id": claim["_id"], "claim_number": claim_number,
                    "business_id": claim["business_id"],
                    "event_type": "evidence_complete",
                    "actor_type": "system", "actor_name": "Sistema",
                    "data": {
                        "from_status": "whatsapp_pending",
                        "to_status": "evidence_complete",
                        "photo_count": new_count,
                        "note": "Evidencia fotográfica completa",
                    },
                    "created_at": now,
                })
            except Exception as e:
                logger.warning("SURA: no se pudo avanzar status a evidence_complete %s: %s",
                               claim_number, e)

        return {
            "action": "accepted",
            "reply_text": reply_text,
            "validation": result,
            "vehicle_part": vehicle_part,
            "image_url": image_url,
        }

    async def log_message(self, claim_number: str, direction: str, channel: str,
                          msg_type: str, content: str = "", image_url: str = "") -> None:
        claim = await self.db.sura_claims.find_one({"claim_number": claim_number})
        if not claim:
            return
        now = datetime.now(timezone.utc)
        await self.db.sura_messages.insert_one({
            "claim_id": claim["_id"], "claim_number": claim_number,
            "business_id": claim["business_id"],
            "direction": direction, "channel": channel, "type": msg_type,
            "content": content, "image_url": image_url, "created_at": now,
        })
