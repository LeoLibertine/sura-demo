"""
Validación de imágenes para reportes de accidente vehicular.

Usa Claude Haiku 4.5 (multimodal) vía API REST de Anthropic.
Decide si la imagen recibida es:
- Un vehículo / daño automotriz → aceptar y categorizar
- Otra cosa (selfie, captura, gato, paisaje, etc.) → rechazar con motivo

TODO (futuro):
- Capa 2: análisis cuantitativo de daño (severidad estimada en pesos)
- Capa 3: vector search en MongoDB Atlas con embeddings de Voyage Multimodal
"""
import base64
import json
import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

ANTHROPIC_API = "https://api.anthropic.com/v1/messages"
# Sonnet 4.6 — mejor clasificación de partes/daños que Haiku para el demo.
# Si necesitas reducir costo en producción a alto volumen, regresa a haiku-4-5-20251001.
MODEL = "claude-sonnet-4-6"

VALIDATOR_PROMPT = (
    "Eres un validador de imágenes para reportes de accidente vehicular de una aseguradora.\n\n"
    "Analiza la imagen y devuelve EXCLUSIVAMENTE un JSON con esta estructura exacta:\n"
    "{\n"
    '  "is_vehicle": true | false,\n'
    '  "is_damage_photo": true | false,\n'
    '  "vehicle_part": "front" | "rear" | "left_side" | "right_side" | "interior" | "license_plate" | "general" | "unknown",\n'
    '  "vehicle_color": "color del auto en español, vacío si no se ve",\n'
    '  "vehicle_make_guess": "marca probable si se distingue (Nissan, Mazda, etc.), vacío si no",\n'
    '  "vehicle_model_guess": "modelo probable, vacío si no",\n'
    '  "license_plate_visible": true | false,\n'
    '  "license_plate_text": "placa exacta como se lee, ej: LEO-123-A. Vacío si no es legible",\n'
    '  "damage_visible": true | false,\n'
    '  "damage_zone": "zona específica del daño en español, ej: cajuela trasera, cofre, faro derecho",\n'
    '  "damage_type": "impact" | "scratch" | "dent" | "broken_glass" | "missing_part" | "other" | "",\n'
    '  "damage_severity": "minor" | "moderate" | "severe" | "",\n'
    '  "damage_description": "1-2 frases descriptivas del daño en español",\n'
    '  "rejection_reason": "qué muestra la imagen si NO es vehículo, vacío si is_vehicle=true",\n'
    '  "confidence": "high" | "medium" | "low"\n'
    "}\n\n"
    "Reglas:\n"
    "- is_vehicle=true SOLO si hay un vehículo automotor visible (auto, camioneta, SUV, moto, pickup).\n"
    "- Capturas de pantalla, selfies, fotos de personas, mascotas, comida, paisajes, "
    "documentos, memes → is_vehicle=false.\n"
    "- En rejection_reason, sé directo y específico sobre qué se ve.\n"
    "- vehicle_color: usa palabras simples (azul, blanco, gris, negro, rojo, plata).\n"
    "- license_plate_text: SOLO si puedes leer claramente las letras y números. Si está borrosa, vacío.\n"
    "- damage_zone: específico (ej: \"cajuela trasera\", \"defensa delantera lado izquierdo\", \"cofre\").\n"
    "- damage_severity: minor (rayón, raspón leve), moderate (abolladura visible), severe (deformación grande, partes rotas).\n"
    "- Devuelve SOLO el JSON. Nada de markdown, nada de ```json, nada de texto antes o después."
)


class ImageValidator:
    """Cliente de Claude Haiku para clasificación de imágenes vehiculares."""

    def __init__(self):
        self.api_key = settings.anthropic_api_key
        self._http = httpx.AsyncClient(timeout=30.0)

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def validate(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> dict:
        """
        Valida una imagen y devuelve dict con resultado.
        En caso de error de API, retorna {"ok": False, "error": "..."} sin levantar.
        """
        if not self.configured:
            return {"ok": False, "error": "anthropic_not_configured"}

        if not image_bytes:
            return {"ok": False, "error": "empty_image"}

        # Anthropic acepta image/jpeg, image/png, image/gif, image/webp
        if mime_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
            mime_type = "image/jpeg"

        b64 = base64.b64encode(image_bytes).decode("ascii")

        try:
            r = await self._http.post(
                ANTHROPIC_API,
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": MODEL,
                    "max_tokens": 500,
                    "messages": [{
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": mime_type,
                                    "data": b64,
                                },
                            },
                            {"type": "text", "text": VALIDATOR_PROMPT},
                        ],
                    }],
                },
            )
            r.raise_for_status()
            data = r.json()
            text = data["content"][0]["text"].strip()

            # El modelo a veces envuelve en ```json ... ```; limpiar
            if text.startswith("```"):
                stripped = text.strip("`")
                if stripped.startswith("json"):
                    stripped = stripped[4:]
                text = stripped.strip()

            parsed = json.loads(text)
            parsed["ok"] = True
            parsed["model"] = MODEL
            return parsed

        except httpx.HTTPStatusError as e:
            logger.error(
                "Anthropic vision API error %s: %s",
                e.response.status_code, e.response.text[:200],
            )
            return {"ok": False, "error": f"http_{e.response.status_code}"}
        except json.JSONDecodeError as e:
            logger.error("Vision model returned invalid JSON: %s | raw=%s", e, text[:200])
            return {"ok": False, "error": "invalid_json", "raw": text[:300]}
        except Exception as e:
            logger.error("Vision validation failed: %s", e, exc_info=True)
            return {"ok": False, "error": str(e)[:120]}
