"""
Cliente para Evolution API (puente WhatsApp no-WABA).

Evolution corre en docker-compose como `evolution-api` (interno) y expone:
- POST /chat/getBase64FromMediaMessage/{instance}  → descargar bytes de imagen
- POST /message/sendText/{instance}                → mandar texto al cliente

La instancia de WhatsApp se configura vía `EVOLUTION_INSTANCE` (default `sura-proto`).
El routing se resuelve en el handler del webhook según el contenido del mensaje
(folio SR-XXXX o teléfono coincidente con el policyholder).
"""
import base64
import logging
import re

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


class EvolutionService:
    """Cliente liviano para Evolution API."""

    def __init__(self):
        self.base_url = settings.evolution_api_url.rstrip("/")
        self.api_key = settings.evolution_api_key
        self.instance = settings.evolution_instance
        self._http = httpx.AsyncClient(timeout=30.0)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.instance)

    @staticmethod
    def _normalize_to_evolution(phone: str) -> str:
        """Evolution espera dígitos sin +, ej. '5215543686360' o '525580187008'."""
        digits = re.sub(r"\D", "", phone or "")
        return digits

    async def download_media(self, message_key: dict) -> tuple[bytes, str] | None:
        """
        Descarga los bytes de una imagen recibida.
        message_key debe tener: {id, remoteJid, fromMe}
        Devuelve (bytes, mime_type) o None si falla.
        """
        if not self.configured:
            logger.warning("Evolution no configurado, skipping download_media")
            return None

        try:
            # Evolution v2 admite varios shapes; el más confiable:
            r = await self._http.post(
                f"{self.base_url}/chat/getBase64FromMediaMessage/{self.instance}",
                headers={
                    "apikey": self.api_key,
                    "content-type": "application/json",
                },
                json={"message": {"key": message_key}, "convertToMp4": False},
            )
            r.raise_for_status()
            data = r.json()
            b64 = data.get("base64") or data.get("data")
            mime = data.get("mimetype") or data.get("mediaType") or "image/jpeg"
            if not b64:
                logger.warning(
                    "Evolution download_media: respuesta sin base64 (keys=%s)",
                    list(data.keys()),
                )
                return None
            return base64.b64decode(b64), mime
        except httpx.HTTPStatusError as e:
            logger.error(
                "Evolution download_media error %s: %s",
                e.response.status_code, e.response.text[:200],
            )
            return None
        except Exception as e:
            logger.error("Evolution download_media exception: %s", e, exc_info=True)
            return None

    async def send_text(self, recipient: str, text: str) -> bool:
        """
        Envía un mensaje de texto. `recipient` puede ser:
        - Un teléfono E.164 (con o sin +): "5215543686360" / "+5215543686360"
        - Un JID completo: "5215543686360@s.whatsapp.net"
        - Un LID (linked identity de iOS): "89498679570606@lid"

        Si trae '@' se pasa tal cual a Evolution; si no, se normaliza a dígitos.
        """
        if not self.configured:
            logger.warning("Evolution no configurado, skipping send_text")
            return False

        if not recipient:
            logger.warning("send_text: recipient vacío")
            return False

        target = recipient if "@" in recipient else self._normalize_to_evolution(recipient)
        if not target:
            return False

        try:
            r = await self._http.post(
                f"{self.base_url}/message/sendText/{self.instance}",
                headers={
                    "apikey": self.api_key,
                    "content-type": "application/json",
                },
                json={
                    "number": target,
                    "text": text,
                    "options": {"delay": 250, "presence": "composing"},
                },
            )
            r.raise_for_status()
            mask = target.split("@")[0]
            logger.info("Evolution sendText OK → %s", mask[:6] + "***")
            return True
        except httpx.HTTPStatusError as e:
            logger.error(
                "Evolution sendText error %s: %s",
                e.response.status_code, e.response.text[:200],
            )
            return False
        except Exception as e:
            logger.error("Evolution sendText exception: %s", e, exc_info=True)
            return False

    async def send_document(self, recipient: str, pdf_bytes: bytes,
                            filename: str, caption: str = "") -> bool:
        """Envía un documento PDF por WhatsApp (Evolution sendMedia, base64)."""
        import base64 as _b64

        if not self.configured:
            logger.warning("Evolution no configurado, skipping send_document")
            return False

        if not recipient:
            logger.warning("send_document: recipient vacío")
            return False

        target = recipient if "@" in recipient else self._normalize_to_evolution(recipient)
        if not target:
            return False

        try:
            r = await self._http.post(
                f"{self.base_url}/message/sendMedia/{self.instance}",
                headers={
                    "apikey": self.api_key,
                    "content-type": "application/json",
                },
                json={
                    "number": target,
                    "mediatype": "document",
                    "mimetype": "application/pdf",
                    "fileName": filename,
                    "media": _b64.b64encode(pdf_bytes).decode(),
                    "caption": caption,
                },
            )
            r.raise_for_status()
            mask = target.split("@")[0]
            logger.info("Evolution sendMedia OK → %s (%s)", mask[:6] + "***", filename)
            return True
        except httpx.HTTPStatusError as e:
            logger.error(
                "Evolution sendMedia error %s: %s",
                e.response.status_code, e.response.text[:200],
            )
            return False
        except Exception as e:
            logger.error("Evolution sendMedia exception: %s", e, exc_info=True)
            return False
