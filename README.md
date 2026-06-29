# SURA Siniestros — Demo de Vector Search

Demo de gestión de siniestros (FNOL) para SURA Colombia, con búsqueda de fotos
de daños por similitud usando **MongoDB Atlas Vector Search** y embeddings
multimodales de **Voyage AI**. Incluye un dashboard web y un asistente de voz (Vapi).

> Extraído del monolito `ingrid` como repositorio independiente.

## Arquitectura

- **FastAPI** — API + dashboard (`app/main.py`)
- **MongoDB Atlas** — colecciones `sura_*`, búsqueda vectorial sobre `sura_claim_photos`
- **Voyage AI** — embeddings multimodales (`voyage-multimodal-3`)
- **Twilio** — notificaciones SMS al asegurado
- **Vapi** — asistente de voz para levantar el siniestro

## Estructura

```
app/
  main.py                      # App FastAPI (solo siniestros)
  config.py                    # Settings (pydantic-settings)
  database.py                  # Conexión Mongo local + Atlas
  routers/
    sura_demo.py               # API del demo de siniestros
    frontend.py                # Dashboard web
  services/
    sura_service.py            # Lógica de siniestros (FNOL)
    sura_search_service.py     # Búsqueda vectorial de fotos
    voyage_service.py          # Embeddings Voyage AI
    sms_service.py             # Notificaciones Twilio
    image_validator.py         # ImageValidator (validación de imágenes)
  seed/seed_sura.py            # Datos de ejemplo
  templates/  static/          # Dashboard
scripts/                       # Setup Atlas, Vapi, embeddings, pruebas
```

## Puesta en marcha

1. Copia `.env.example` a `.env` y completa `MONGODB_ATLAS_URI` y `VOYAGE_API_KEY`.
2. Instala dependencias:
   ```bash
   python -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. Crea el índice vectorial en Atlas:
   ```bash
   python scripts/setup_sura_atlas_index.py
   ```
4. Carga datos de ejemplo:
   ```bash
   python -m app.seed.seed_sura
   ```
5. Arranca:
   ```bash
   uvicorn app.main:app --reload
   ```
   Dashboard en http://localhost:8000/sura-demo

### Con Docker

```bash
docker compose up --build
```

## Scripts

- `scripts/setup_sura_atlas_index.py` — crea el índice KNN de Atlas Search
- `scripts/embed_sura_photos.py` — genera embeddings de las fotos de daños
- `scripts/setup_vapi_sura.py` — configura el asistente de voz en Vapi
- `scripts/sync_sura_voice_config.py` — sincroniza la config de voz
- `scripts/test_sura_search.py` — prueba la búsqueda vectorial
