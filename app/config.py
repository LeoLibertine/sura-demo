from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # MongoDB local (metadatos generales; los siniestros viven en Atlas)
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_db_name: str = "sura"

    # MongoDB Atlas — siniestros SURA + Vector Search
    mongodb_atlas_uri: str = ""
    mongodb_atlas_db: str = "sura"

    # Voyage AI — embeddings multimodales (parte de MongoDB desde Oct 2024)
    voyage_api_key: str = ""
    voyage_multimodal_model: str = "voyage-multimodal-3"
    voyage_embedding_dim: int = 1024

    # Twilio (notificaciones SMS al asegurado)
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_phone_number: str = ""

    # SURA WhatsApp — número destino para wa.me (E.164 sin +)
    sura_whatsapp_number: str = ""

    # Evolution API (puente WhatsApp para inbound de fotos / replies)
    evolution_api_url: str = "http://evolution-api:8080"
    evolution_api_key: str = ""
    evolution_instance: str = "sura-proto"

    # Vapi (asistente de voz)
    vapi_api_key: str = ""
    vapi_public_key: str = ""
    vapi_assistant_id: str = ""

    # Anthropic (usado por el validador de imágenes y scripts de Vapi setup)
    anthropic_api_key: str = ""

    # App
    app_name: str = "SURA Siniestros"
    debug: bool = False
    log_level: str = "INFO"
    public_base_url: str = ""
    session_secret: str = "cambiar-en-prod"

    model_config = {"env_file": ".env"}


settings = Settings()
