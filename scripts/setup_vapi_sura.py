#!/usr/bin/env python3
"""
Setup de Vapi para el assistant SURA Colombia (demo MongoDB Atlas).

Características:
- Lee business 'sura' desde MongoDB Atlas (no Mongo local).
- Webhook apunta a /api/sura-demo/vapi-webhook (router se construye en Bloque 5).
- First message: "Hola, soy tu asistente virtual de SURA, ¿en qué te puedo ayudar?"
- Voz ElevenLabs configurable (variable VAPI_SURA_VOICE_ID).
- Asignación opcional a un phone number Twilio (variable VAPI_SURA_PHONE_NUMBER).

Uso:
    python scripts/setup_vapi_sura.py --dry-run
    python scripts/setup_vapi_sura.py
    python scripts/setup_vapi_sura.py --assign-phone   # también enlaza el número Twilio configurado
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

load_dotenv()

VAPI_BASE = "https://api.vapi.ai"
TUNNEL_URL_FILE = PROJECT_DIR / "cloudflared_url.txt"
BUSINESS_SLUG = "sura"

VAPI_API_KEY = os.getenv("VAPI_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
MONGODB_ATLAS_URI = os.getenv("MONGODB_ATLAS_URI", "")
MONGODB_ATLAS_DB = os.getenv("MONGODB_ATLAS_DB", "sura")

# Voz ElevenLabs para SURA. Configurable vía env.
SURA_VOICE_ID = os.getenv("VAPI_SURA_VOICE_ID", "")

# Phone number SURA en Twilio (asignado por Vapi)
SURA_PHONE_NUMBER = os.getenv("VAPI_SURA_PHONE_NUMBER", "")

# Phone number SURA en Twilio (asignado por Vapi)
INCIDENT_TYPES = [
    "rear_end_collision",
    "side_collision",
    "front_collision",
    "fixed_object_collision",
    "other",
]


# ── System prompt builder ─────────────────────────────────────────────────────
# El tono y la estructura del prompt vienen de business.voice_config.
def build_sura_system_prompt(business: dict) -> str:
    name = business.get("name", "SURA")
    vc = business.get("voice_config", {})
    personality = vc.get("personality", "").replace("{business_name}", name)
    extra = vc.get("system_prompt_extra", "")

    language_rules = (
        "## IDIOMA — MUY IMPORTANTE\n"
        "- SIEMPRE habla en español. NUNCA uses palabras en inglés.\n"
        "- Los números SIEMPRE en español: 'dos mil veintiséis', nunca '2026'.\n"
        "- Usa 'reporte' o 'folio', NUNCA 'pedido' ni 'orden'.\n"
        "- Tono: profesional, empático y calmado en todo momento."
    )

    capabilities = (
        "## Tus herramientas\n"
        "Dispones de tres acciones:\n"
        "1. lookup_policyholder — identifica al asegurado. "
        "Úsala después de confirmar que no hay una emergencia médica inmediata. "
        "PRIMERO llámala SIN argumentos para intentar identificar por el teléfono de la llamada. "
        "Si no hay coincidencia o hay varias pólizas, llámala de nuevo con el dato que el asegurado te dicte "
        "(policy_number, phone, name o cedula).\n"
        "2. create_claim — registra el reporte de accidente. "
        "Úsala SOLO después de confirmar todos los datos con el asegurado.\n"
        "3. request_photos_handoff — envía instrucciones por mensaje al teléfono "
        "registrado del asegurado para que comparta fotografías. "
        "Úsala DESPUÉS de crear el reporte exitosamente."
    )

    sections = []
    if personality:
        sections.append(f"## Tu personalidad\n{personality}")
    sections.append(language_rules)
    sections.append(capabilities)
    if extra:
        sections.append(f"## Instrucciones de flujo\n{extra}")

    return "\n\n".join(sections)


# ── Tool definitions ──────────────────────────────────────────────────────────
def get_sura_tool_definitions(webhook_url: str) -> list[dict]:
    server = {"url": webhook_url}

    return [
        {
            "type": "function",
            "function": {
                "name": "lookup_policyholder",
                "description": (
                    "Identifica al asegurado. PRIMER USO: llámela SIN argumentos para "
                    "identificar por el teléfono entrante. "
                    "USOS SIGUIENTES: llámela con policy_number, phone, name o cedula dictados por el asegurado."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "policy_number": {
                            "type": "string",
                            "description": "Número de póliza (ej. SR-CL-100001). Opcional.",
                        },
                        "phone": {
                            "type": "string",
                            "description": "Teléfono con código de país (ej. +5731...). Opcional.",
                        },
                        "name": {
                            "type": "string",
                            "description": "Nombre completo del asegurado. Opcional.",
                        },
                        "cedula": {
                            "type": "string",
                            "description": "Cédula de ciudadanía del asegurado. Opcional.",
                        },
                    },
                },
            },
            "messages": [
                {"type": "request-start", "content": "Permítame verificar su póliza..."},
                {"type": "request-failed", "content": "No pude verificar la póliza en este momento. Continuemos."},
            ],
            "server": server,
        },
        {
            "type": "function",
            "function": {
                "name": "create_claim",
                "description": (
                    "Registra el reporte de siniestro del asegurado. "
                    "Use SOLO después de verificar la póliza y confirmar todos los datos. "
                    "SIEMPRE confirme los datos en voz alta antes de llamar esta herramienta."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "policy_number": {
                            "type": "string",
                            "description": "Número de póliza del asegurado.",
                        },
                        "location": {
                            "type": "string",
                            "description": "Ubicación del accidente (calle, barrio, ciudad).",
                        },
                        "incident_type": {
                            "type": "string",
                            "enum": INCIDENT_TYPES,
                            "description": (
                                "Tipo de accidente: "
                                "rear_end_collision (alcance trasero), "
                                "side_collision (colisión lateral), "
                                "front_collision (choque frontal), "
                                "fixed_object_collision (contra objeto fijo), "
                                "other (otro)."
                            ),
                        },
                        "has_injuries": {
                            "type": "boolean",
                            "description": "true si hay personas lesionadas.",
                        },
                        "third_party_present": {
                            "type": "boolean",
                            "description": "true si hay terceros involucrados.",
                        },
                        "vehicle_drivable": {
                            "type": "boolean",
                            "description": "true si el vehículo del asegurado puede conducirse.",
                        },
                        "visible_damage": {
                            "type": "string",
                            "description": "Descripción breve del daño visible.",
                        },
                        "third_party_plate_available": {
                            "type": "boolean",
                            "description": "true si el asegurado tiene la placa del tercero.",
                        },
                    },
                    "required": ["policy_number", "location", "incident_type"],
                },
            },
            "messages": [
                {"type": "request-start", "content": "Registrando su reporte de siniestro..."},
                {"type": "request-failed", "content": "Hubo un problema al registrar. Un asesor le contactará."},
            ],
            "server": server,
        },
        {
            "type": "function",
            "function": {
                "name": "request_photos_handoff",
                "description": (
                    "Envía instrucciones por mensaje al teléfono registrado del asegurado para "
                    "que comparta fotografías del siniestro. Use DESPUÉS de crear el reporte y "
                    "SIEMPRE antes de terminar la llamada."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "claim_number": {
                            "type": "string",
                            "description": "Número de folio del reporte (ej. SR-2026-0031).",
                        },
                        "phone": {
                            "type": "string",
                            "description": "Opcional. Si no lo incluye, se usa el teléfono registrado.",
                        },
                    },
                    "required": ["claim_number"],
                },
            },
            "messages": [
                {"type": "request-start", "content": "Enviando instrucciones por mensaje..."},
                {"type": "request-failed", "content": "No pude enviar el mensaje, pero su folio ya quedó registrado."},
            ],
            "server": server,
        },
    ]


# ── Assistant definition ──────────────────────────────────────────────────────
def get_sura_assistant_definition(system_prompt: str, tool_ids: list[str], webhook_url: str) -> dict:
    return {
        "name": "SURA - Asistente Virtual",
        "firstMessage": (
            "Hola, soy tu asistente virtual de SURA. "
            "Antes que nada, ¿estás bien? ¿Hay alguien lastimado?"
        ),
        "firstMessageMode": "assistant-speaks-first",
        "model": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-20250514",
            "temperature": 0.6,
            "maxTokens": 500,
            "messages": [{"role": "system", "content": system_prompt}],
            "toolIds": tool_ids,
        },
        "voice": {
            "provider": "11labs",
            "voiceId": SURA_VOICE_ID,
            "model": "eleven_multilingual_v2",
            "language": "es",
        },
        "transcriber": {
            "provider": "deepgram",
            "model": "nova-2",
            "language": "es",
        },
        "maxDurationSeconds": 600,
        "silenceTimeoutSeconds": 25,
        "backgroundSound": "off",
        "endCallPhrases": [
            "gracias por su llamada",
            "hasta luego",
            "que tenga buen día",
            "que tenga buen dia",
        ],
        "endCallFunctionEnabled": True,
        "serverUrl": webhook_url,
    }


# ── Phone assignment ──────────────────────────────────────────────────────────
async def assign_to_phone(client: httpx.AsyncClient, assistant_id: str) -> None:
    """Asigna el assistant SURA al phone number Twilio en Vapi."""
    print(f"\n📞 Buscando phone number {SURA_PHONE_NUMBER} en Vapi...")
    r = await client.get("/phone-number")
    if r.status_code != 200:
        print(f"   ⚠️  No se pudo listar phone numbers ({r.status_code})")
        return

    target = next((p for p in r.json() if p.get("number") == SURA_PHONE_NUMBER), None)
    if not target:
        print(f"   ⚠️  Phone number {SURA_PHONE_NUMBER} no está registrado en Vapi")
        print(f"   Regístralo primero (Vapi dashboard) y vuelve a correr con --assign-phone")
        return

    phone_id = target["id"]
    current = target.get("assistantId")
    if current == assistant_id:
        print(f"   ✓ {SURA_PHONE_NUMBER} ya apuntaba al assistant correcto")
        return

    pr = await client.patch(
        f"/phone-number/{phone_id}",
        json={"assistantId": assistant_id},
    )
    if pr.status_code in (200, 201):
        print(f"   ✅ {SURA_PHONE_NUMBER} → assistant SURA ({assistant_id})")
    else:
        print(f"   ❌ Error asignando phone: {pr.status_code} {pr.text}")


# ── Main ──────────────────────────────────────────────────────────────────────
async def main():
    parser = argparse.ArgumentParser(description="Setup Vapi assistant SURA Colombia")
    parser.add_argument("--dry-run", action="store_true",
                        help="Solo imprime el payload sin llamar Vapi API")
    parser.add_argument("--assign-phone", action="store_true",
                        help="Asigna el assistant creado al Twilio")
    args = parser.parse_args()

    dry_run = args.dry_run

    if not dry_run:
        if not VAPI_API_KEY:
            print("❌ VAPI_API_KEY no configurada en .env")
            sys.exit(1)
        if not MONGODB_ATLAS_URI:
            print("❌ MONGODB_ATLAS_URI no configurada en .env")
            sys.exit(1)

    print(f"{'[DRY-RUN] ' if dry_run else ''}🌐 Verificando túnel...")
    if not TUNNEL_URL_FILE.exists():
        print(f"   ❌ No se encontró {TUNNEL_URL_FILE}")
        sys.exit(1)

    tunnel_url = TUNNEL_URL_FILE.read_text().strip()
    webhook_url = f"{tunnel_url}/api/sura-demo/vapi-webhook"
    print(f"   Túnel: {tunnel_url}")
    print(f"   Webhook SURA: {webhook_url}")

    # ── Leer negocio de Atlas ─────────────────────────────────────────────────
    print(f"\n{'[DRY-RUN] ' if dry_run else ''}📦 Leyendo business '{BUSINESS_SLUG}' de Atlas...")
    mongo_client = AsyncIOMotorClient(MONGODB_ATLAS_URI)
    db = mongo_client[MONGODB_ATLAS_DB]

    business = await db.sura_businesses.find_one({"slug": BUSINESS_SLUG})
    if not business:
        print(f"   ❌ No se encontró business con slug '{BUSINESS_SLUG}' en Atlas")
        print("   Ejecuta primero el seed_sura desde dentro del container")
        mongo_client.close()
        sys.exit(1)
    print(f"   ✅ Encontrado: {business['name']}")

    # ── System prompt ─────────────────────────────────────────────────────────
    system_prompt = build_sura_system_prompt(business)
    print(f"\n{'[DRY-RUN] ' if dry_run else ''}📝 System prompt ({len(system_prompt)} chars)")

    # ── Tool definitions ──────────────────────────────────────────────────────
    tool_defs = get_sura_tool_definitions(webhook_url)
    print(f"   Tools FNOL: {[t['function']['name'] for t in tool_defs]}")
    print(f"   Voice ID: {SURA_VOICE_ID}")

    assistant_def = get_sura_assistant_definition(
        system_prompt=system_prompt,
        tool_ids=["{{tool_id_1}}", "{{tool_id_2}}", "{{tool_id_3}}"],
        webhook_url=webhook_url,
    )

    if dry_run:
        print("\n" + "=" * 60)
        print("DRY-RUN — Payloads que se enviarían a Vapi API")
        print("=" * 60)
        for i, td in enumerate(tool_defs, 1):
            print(f"\n## Tool {i}: {td['function']['name']}")
            print(json.dumps(td, indent=2, ensure_ascii=False))
        print("\n## Assistant")
        safe_def = {**assistant_def}
        safe_def["model"] = {
            **assistant_def["model"],
            "messages": [{"role": "system", "content": f"[{len(system_prompt)} chars — omitido]"}],
        }
        print(json.dumps(safe_def, indent=2, ensure_ascii=False))
        print(f"\n✅ Dry-run completo. Voice ID activa: {SURA_VOICE_ID}")
        mongo_client.close()
        return

    print("\n⚠️  MODO REAL — Se crearán objetos en Vapi API")

    headers = {
        "Authorization": f"Bearer {VAPI_API_KEY}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(base_url=VAPI_BASE, headers=headers, timeout=30) as client:

        # Health del tunnel
        try:
            r = await httpx.AsyncClient(timeout=8).get(f"{tunnel_url}/api/health")
            print(f"   {'✅' if r.status_code == 200 else '⚠️'} Tunnel health: {r.status_code}")
        except Exception as e:
            print(f"   ⚠️  Tunnel health check failed: {e} (continuando)")

        # Limpiar tools SURA anteriores
        sura_tool_names = {"lookup_policyholder", "create_claim", "request_photos_handoff"}
        print("\n🔧 Limpiando tools SURA anteriores...")
        # OJO: identificamos los tools por server.url para no colisionar con otros assistants
        r = await client.get("/tool")
        if r.status_code == 200:
            for tool in r.json():
                fname = tool.get("function", {}).get("name", "")
                surl = (tool.get("server") or {}).get("url", "")
                if fname in sura_tool_names and "sura-demo" in surl:
                    dr = await client.delete(f"/tool/{tool['id']}")
                    if dr.status_code in (200, 204):
                        print(f"   Eliminada tool '{fname}' ({tool['id']})")

        # Crear las 3 tools SURA
        print("\n🔧 Creando tools FNOL SURA...")
        tool_ids = []
        for tool_def in tool_defs:
            fname = tool_def["function"]["name"]
            r = await client.post("/tool", json=tool_def)
            if r.status_code not in (200, 201):
                print(f"   ❌ Error creando tool '{fname}': {r.status_code} {r.text}")
                mongo_client.close()
                sys.exit(1)
            tid = r.json()["id"]
            tool_ids.append(tid)
            print(f"   ✅ {fname} → {tid}")

        # Limpiar assistant SURA anterior
        print("\n🤖 Limpiando assistant SURA anterior...")
        r = await client.get("/assistant")
        if r.status_code == 200:
            for asst in r.json():
                if asst.get("name") == "SURA - Asistente Virtual":
                    dr = await client.delete(f"/assistant/{asst['id']}")
                    if dr.status_code in (200, 204):
                        print(f"   Eliminado assistant '{asst['name']}' ({asst['id']})")

        # Crear assistant
        print("\n🤖 Creando assistant SURA - Asistente Virtual...")
        final_def = get_sura_assistant_definition(system_prompt, tool_ids, webhook_url)
        r = await client.post("/assistant", json=final_def)
        if r.status_code not in (200, 201):
            if "claude-sonnet-4" in final_def["model"]["model"]:
                print(f"   ⚠️  Falló con {final_def['model']['model']}, intentando claude-3-5-sonnet-20241022...")
                final_def["model"]["model"] = "claude-3-5-sonnet-20241022"
                r = await client.post("/assistant", json=final_def)
            if r.status_code not in (200, 201):
                print(f"   ❌ Error creando assistant: {r.status_code} {r.text}")
                mongo_client.close()
                sys.exit(1)

        assistant_id = r.json()["id"]
        print(f"   ✅ Assistant creado: {assistant_id}")

        # Guardar assistant_id en Atlas
        await db.sura_businesses.update_one(
            {"slug": BUSINESS_SLUG},
            {"$set": {"vapi_assistant_id": assistant_id, "updated_at": datetime.now(timezone.utc)}},
        )
        print(f"   ✅ vapi_assistant_id guardado en business '{BUSINESS_SLUG}'")

        # Asignar al phone number (opcional)
        if args.assign_phone:
            await assign_to_phone(client, assistant_id)

        # Guardar config local
        config = {
            "assistant_name": "SURA - Asistente Virtual",
            "business_slug": BUSINESS_SLUG,
            "assistant_id": assistant_id,
            "tools": {
                name: {"id": tid, "name": name}
                for name, tid in zip([t["function"]["name"] for t in tool_defs], tool_ids)
            },
            "webhook_url": webhook_url,
            "tunnel_url": tunnel_url,
            "voice_id": SURA_VOICE_ID,
            "phone_number": SURA_PHONE_NUMBER,
            "dashboard_url": f"https://dashboard.vapi.ai/assistants/{assistant_id}",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        config_file = PROJECT_DIR / f"vapi_config_{BUSINESS_SLUG}.json"
        config_file.write_text(json.dumps(config, indent=2))
        print(f"\n💾 Configuración guardada en {config_file.name}")

        print("\n" + "=" * 50)
        print("SETUP SURA COMPLETO")
        print("=" * 50)
        print(f"\n   Assistant: {assistant_id}")
        print(f"   Phone:     {SURA_PHONE_NUMBER} ({'asignado' if args.assign_phone else 'NO asignado — usa --assign-phone'})")
        print(f"   Dashboard: {config['dashboard_url']}")
        print(f"   Webhook:   {webhook_url}")
        print("=" * 50)

    mongo_client.close()


if __name__ == "__main__":
    asyncio.run(main())
