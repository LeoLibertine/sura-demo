import logging

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from app.config import settings

logger = logging.getLogger(__name__)

_client: AsyncIOMotorClient | None = None
_database: AsyncIOMotorDatabase | None = None

# Cluster Atlas separado para SURA (demo MongoDB Vector Search).
# SURA vive en Atlas; Mongo local guarda metadatos generales.
_atlas_client: AsyncIOMotorClient | None = None
_atlas_database: AsyncIOMotorDatabase | None = None


async def connect_db() -> None:
    """Connect to local MongoDB + (opcional) MongoDB Atlas, y crea índices."""
    global _client, _database, _atlas_client, _atlas_database

    logger.info("Connecting to local MongoDB at %s", settings.mongodb_uri)
    _client = AsyncIOMotorClient(settings.mongodb_uri)
    _database = _client[settings.mongodb_db_name]
    await _client.admin.command("ping")
    logger.info("Connected to local MongoDB database: %s", settings.mongodb_db_name)

    # Atlas opcional — solo si está configurado
    if settings.mongodb_atlas_uri:
        try:
            _atlas_client = AsyncIOMotorClient(settings.mongodb_atlas_uri)
            _atlas_database = _atlas_client[settings.mongodb_atlas_db]
            await _atlas_client.admin.command("ping")
            logger.info("Connected to MongoDB Atlas database: %s", settings.mongodb_atlas_db)
            await _create_atlas_indexes()
        except Exception as e:
            logger.warning("Atlas connection failed (SURA demo no funcionará): %s", e)
            _atlas_client = None
            _atlas_database = None
    else:
        logger.info("MONGODB_ATLAS_URI no configurado — saltando Atlas")

    await _create_indexes()


async def _create_indexes() -> None:
    """Create required indexes en Mongo local (metadatos generales)."""
    db = get_database()

    # Businesses: unique index on slug, sparse index on vapi_assistant_id
    await db.businesses.create_index("slug", unique=True)
    await db.businesses.create_index("vapi_assistant_id", sparse=True)

    logger.info("Database indexes created")


async def _create_atlas_indexes() -> None:
    """Crea índices base en Atlas (los índices vectoriales se crean vía Atlas UI/API aparte)."""
    db = get_atlas_db()

    # SURA collections
    await db.sura_businesses.create_index("slug", unique=True)

    await db.sura_policyholders.create_index("policy_number", unique=True)
    await db.sura_policyholders.create_index("insured.phone")
    await db.sura_policyholders.create_index("business_id")

    await db.sura_claims.create_index("claim_number", unique=True)
    await db.sura_claims.create_index("policyholder_id")
    await db.sura_claims.create_index(
        [("business_id", 1), ("status", 1), ("created_at", -1)]
    )
    await db.sura_claims.create_index("fnol_call_id", sparse=True)

    await db.sura_claim_events.create_index(
        [("claim_id", 1), ("created_at", 1)]
    )
    await db.sura_claim_events.create_index("claim_number")

    # sura_claim_photos: collection central para vector search
    # El índice vectorial (Atlas Search KNN) se crea aparte vía Atlas UI/API,
    # no se puede crear via driver. Aquí solo el de búsqueda por folio.
    await db.sura_claim_photos.create_index("claim_number")
    await db.sura_claim_photos.create_index("business_id")

    await db.sura_messages.create_index(
        [("claim_id", 1), ("created_at", 1)]
    )
    await db.sura_messages.create_index("claim_number")

    logger.info("Atlas indexes ensured for SURA collections")


async def close_db() -> None:
    """Close MongoDB connections (local + Atlas si aplica)."""
    global _client, _database, _atlas_client, _atlas_database
    if _client:
        _client.close()
        _client = None
        _database = None
        logger.info("Local MongoDB connection closed")
    if _atlas_client:
        _atlas_client.close()
        _atlas_client = None
        _atlas_database = None
        logger.info("Atlas connection closed")


def get_database() -> AsyncIOMotorDatabase:
    """Get the LOCAL MongoDB database (metadatos generales)."""
    if _database is None:
        raise RuntimeError("Database not initialized. Call connect_db() first.")
    return _database


def get_atlas_db() -> AsyncIOMotorDatabase:
    """Get the Atlas MongoDB database (SURA Colombia con Vector Search)."""
    if _atlas_database is None:
        raise RuntimeError(
            "Atlas no inicializado. Configura MONGODB_ATLAS_URI en .env."
        )
    return _atlas_database


def atlas_available() -> bool:
    """¿Atlas está disponible para queries?"""
    return _atlas_database is not None
