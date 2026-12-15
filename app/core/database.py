"""MongoDB Atlas asynchronous connection lifecycle and pooling using PyMongo AsyncMongoClient."""

import logging
import time
from typing import Any

import certifi
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import (
    ConfigurationError,
    ConnectionFailure,
    PyMongoError,
    ServerSelectionTimeoutError,
)

from app.core.config import get_settings

logger = logging.getLogger("uv_edtech.database")


class DatabaseError(Exception):
    """Base exception for MongoDB infrastructure and operation errors."""


class DatabaseNotConfiguredError(DatabaseError):
    """Raised when MONGODB_URI is missing or invalid."""


class DatabaseUnavailableError(DatabaseError):
    """Raised when MongoDB Atlas cannot be reached or pinged."""


class DatabaseDuplicateKeyError(DatabaseError):
    """Raised on unique index constraint violations."""


class DatabaseOperationError(DatabaseError):
    """Raised on unexpected MongoDB query or write failures."""


class MongoManager:
    """Manages a single pooled AsyncMongoClient across the FastAPI lifespan."""

    def __init__(self) -> None:
        self._client: AsyncMongoClient | None = None
        self._db_name: str = "uv_edtech"

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    def _build_client_kwargs(self, uri: str) -> dict[str, Any]:
        settings = get_settings()
        kwargs: dict[str, Any] = {
            "appname": "uv-edtech-api",
            "minPoolSize": max(0, settings.mongodb_min_pool_size),
            "maxPoolSize": max(1, settings.mongodb_max_pool_size),
            "maxIdleTimeMS": max(1000, settings.mongodb_max_idle_time_ms),
            "serverSelectionTimeoutMS": max(500, settings.mongodb_server_selection_timeout_ms),
            "connectTimeoutMS": max(500, settings.mongodb_connect_timeout_ms),
            "socketTimeoutMS": max(1000, settings.mongodb_socket_timeout_ms),
            "retryWrites": True,
        }
        if uri.startswith("mongodb+srv://") or settings.mongodb_tls_enabled:
            if not uri.startswith("mongodb://localhost") and not uri.startswith("mongodb://127.0.0.1"):
                kwargs["tlsCAFile"] = certifi.where()
        return kwargs

    async def connect(self, verify_ping: bool = False) -> AsyncMongoClient | None:
        """Initialize the AsyncMongoClient pool if MONGODB_URI is configured."""
        settings = get_settings()
        uri = settings.mongodb_uri.strip()
        self._db_name = settings.mongodb_db_name.strip() or "uv_edtech"

        if not uri:
            logger.warning("MONGODB_URI is not configured; MongoDB client skipped on startup.")
            return None

        if self._client is not None:
            return self._client

        try:
            kwargs = self._build_client_kwargs(uri)
            client: AsyncMongoClient = AsyncMongoClient(uri, **kwargs)
            self._client = client
            if verify_ping:
                await self.ping()
            logger.info(
                "MongoDB AsyncMongoClient initialized (db=%s, minPoolSize=%s, maxPoolSize=%s).",
                self._db_name,
                kwargs["minPoolSize"],
                kwargs["maxPoolSize"],
            )
            return self._client
        except (ConfigurationError, ServerSelectionTimeoutError, ConnectionFailure) as exc:
            logger.error("MongoDB initialization failed: %s", type(exc).__name__)
            await self.close()
            raise DatabaseUnavailableError("Unable to initialize MongoDB connection.") from exc
        except PyMongoError as exc:
            logger.error("Unexpected MongoDB error during connect: %s", type(exc).__name__)
            await self.close()
            raise DatabaseOperationError("MongoDB connection failed.") from exc

    async def close(self) -> None:
        """Close the MongoDB client pool gracefully."""
        if self._client is not None:
            try:
                await self._client.close()
                logger.info("MongoDB AsyncMongoClient closed cleanly.")
            except Exception as exc:
                logger.warning("Error while closing MongoDB client: %s", type(exc).__name__)
            finally:
                self._client = None

    def get_client(self) -> AsyncMongoClient:
        if self._client is None:
            settings = get_settings()
            if not settings.mongodb_uri.strip():
                raise DatabaseNotConfiguredError("MONGODB_URI is not configured.")
            raise DatabaseUnavailableError("MongoDB client has not been connected.")
        return self._client

    def get_database(self) -> AsyncDatabase:
        client = self.get_client()
        return client[self._db_name]

    async def ping(self) -> dict[str, Any]:
        """Run an admin ping command and return sanitized health metadata."""
        settings = get_settings()
        if not settings.mongodb_uri.strip():
            raise DatabaseNotConfiguredError("MONGODB_URI is not configured.")

        if self._client is None:
            await self.connect(verify_ping=False)

        client = self.get_client()
        start = time.perf_counter()
        try:
            result = await client.admin.command("ping")
        except (ServerSelectionTimeoutError, ConnectionFailure) as exc:
            logger.warning("MongoDB ping failed: %s", type(exc).__name__)
            raise DatabaseUnavailableError("MongoDB cluster unreachable.") from exc
        except PyMongoError as exc:
            logger.error("MongoDB ping error: %s", type(exc).__name__)
            raise DatabaseOperationError("MongoDB health ping failed.") from exc

        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return {
            "status": "connected",
            "ok": bool(result.get("ok", 0)),
            "db_name": self._db_name,
            "latency_ms": latency_ms,
        }


mongo_manager = MongoManager()


async def connect_to_mongo(verify_ping: bool = False) -> AsyncMongoClient | None:
    return await mongo_manager.connect(verify_ping=verify_ping)


async def close_mongo_connection() -> None:
    await mongo_manager.close()


def get_mongo_database() -> AsyncDatabase:
    """FastAPI dependency returning the configured MongoDB AsyncDatabase."""
    return mongo_manager.get_database()


async def ping_mongo() -> dict[str, Any]:
    return await mongo_manager.ping()
