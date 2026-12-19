"""Reusable asynchronous MongoDB collection service with structured error handling."""

from dataclasses import dataclass
import logging
from typing import Any

from pymongo import IndexModel, ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError

from app.core.database import (
    DatabaseDuplicateKeyError,
    DatabaseOperationError,
    get_mongo_database,
)

logger = logging.getLogger("uv_edtech.db_service")


@dataclass(frozen=True, slots=True)
class UpdateResult:
    """Structured result for MongoDB update_one operations."""

    matched_count: int
    modified_count: int
    upserted_id: Any | None = None

    @property
    def matched(self) -> bool:
        return self.matched_count > 0 or self.upserted_id is not None


class MongoCollectionService:
    """Base reusable repository service for a MongoDB collection."""

    def __init__(self, collection_name: str, database: AsyncDatabase | None = None) -> None:
        self.collection_name = collection_name
        self._database = database

    @property
    def collection(self) -> AsyncCollection:
        db = self._database if self._database is not None else get_mongo_database()
        return db[self.collection_name]

    @staticmethod
    def _session_kwargs(session: AsyncClientSession | None) -> dict[str, Any]:
        return {"session": session} if session is not None else {}

    async def find_one(
        self,
        filter_query: dict[str, Any],
        projection: dict[str, Any] | None = None,
        *,
        session: AsyncClientSession | None = None,
    ) -> dict[str, Any] | None:
        try:
            return await self.collection.find_one(
                filter_query, projection, **self._session_kwargs(session)
            )
        except PyMongoError as exc:
            logger.error(
                "Mongo find_one error on %s: %s", self.collection_name, type(exc).__name__
            )
            raise DatabaseOperationError(
                f"Failed to read from '{self.collection_name}'."
            ) from exc

    async def find_many(
        self,
        filter_query: dict[str, Any] | None = None,
        projection: dict[str, Any] | None = None,
        sort: list[tuple[str, int]] | None = None,
        skip: int = 0,
        limit: int = 50,
        *,
        session: AsyncClientSession | None = None,
    ) -> list[dict[str, Any]]:
        try:
            cursor = self.collection.find(
                filter_query or {}, projection, **self._session_kwargs(session)
            )
            if sort:
                cursor = cursor.sort(sort)
            if skip > 0:
                cursor = cursor.skip(skip)
            if limit > 0:
                cursor = cursor.limit(limit)
            return await cursor.to_list(length=limit if limit > 0 else None)
        except PyMongoError as exc:
            logger.error(
                "Mongo find_many error on %s: %s", self.collection_name, type(exc).__name__
            )
            raise DatabaseOperationError(
                f"Failed to query '{self.collection_name}'."
            ) from exc

    async def insert_one(
        self,
        document: dict[str, Any],
        *,
        session: AsyncClientSession | None = None,
    ) -> Any:
        try:
            result = await self.collection.insert_one(
                document, **self._session_kwargs(session)
            )
            return result.inserted_id
        except DuplicateKeyError as exc:
            raise DatabaseDuplicateKeyError(
                f"Duplicate key in '{self.collection_name}'."
            ) from exc
        except PyMongoError as exc:
            logger.error(
                "Mongo insert_one error on %s: %s", self.collection_name, type(exc).__name__
            )
            raise DatabaseOperationError(
                f"Failed to insert into '{self.collection_name}'."
            ) from exc

    async def insert_many(
        self,
        documents: list[dict[str, Any]],
        *,
        ordered: bool = True,
        session: AsyncClientSession | None = None,
    ) -> list[Any]:
        if not documents:
            return []
        try:
            result = await self.collection.insert_many(
                documents, ordered=ordered, **self._session_kwargs(session)
            )
            return list(getattr(result, "inserted_ids", []))
        except DuplicateKeyError as exc:
            raise DatabaseDuplicateKeyError(
                f"Duplicate key in '{self.collection_name}'."
            ) from exc
        except BulkWriteError as exc:
            write_errors = (exc.details or {}).get("writeErrors") or []
            if write_errors and all(err.get("code") == 11000 for err in write_errors):
                raise DatabaseDuplicateKeyError(
                    f"Duplicate key in '{self.collection_name}'."
                ) from exc
            logger.error(
                "Mongo insert_many bulk write error on %s: %s",
                self.collection_name,
                type(exc).__name__,
            )
            raise DatabaseOperationError(
                f"Failed to insert documents into '{self.collection_name}'."
            ) from exc
        except PyMongoError as exc:
            logger.error(
                "Mongo insert_many error on %s: %s", self.collection_name, type(exc).__name__
            )
            raise DatabaseOperationError(
                f"Failed to insert documents into '{self.collection_name}'."
            ) from exc

    async def update_one_result(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        upsert: bool = False,
        *,
        session: AsyncClientSession | None = None,
    ) -> UpdateResult:
        """Execute update_one and preserve matched_count, modified_count, and upserted_id."""
        try:
            result = await self.collection.update_one(
                filter_query, update_doc, upsert=upsert, **self._session_kwargs(session)
            )
            return UpdateResult(
                matched_count=int(getattr(result, "matched_count", 0)),
                modified_count=int(getattr(result, "modified_count", 0)),
                upserted_id=getattr(result, "upserted_id", None),
            )
        except DuplicateKeyError as exc:
            raise DatabaseDuplicateKeyError(
                f"Duplicate key on update in '{self.collection_name}'."
            ) from exc
        except PyMongoError as exc:
            logger.error(
                "Mongo update_one error on %s: %s", self.collection_name, type(exc).__name__
            )
            raise DatabaseOperationError(
                f"Failed to update '{self.collection_name}'."
            ) from exc

    async def update_one(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        upsert: bool = False,
        *,
        session: AsyncClientSession | None = None,
    ) -> int:
        """Execute update_one and return modified_count (use update_one_result for full metadata)."""
        result = await self.update_one_result(
            filter_query, update_doc, upsert=upsert, session=session
        )
        return result.modified_count

    async def find_one_and_update(
        self,
        filter_query: dict[str, Any],
        update_doc: dict[str, Any],
        *,
        projection: dict[str, Any] | None = None,
        sort: list[tuple[str, int]] | None = None,
        upsert: bool = False,
        return_document: ReturnDocument = ReturnDocument.AFTER,
        session: AsyncClientSession | None = None,
    ) -> dict[str, Any] | None:
        """Atomically find a single document and apply an update."""
        try:
            return await self.collection.find_one_and_update(
                filter_query,
                update_doc,
                projection=projection,
                sort=sort,
                upsert=upsert,
                return_document=return_document,
                **self._session_kwargs(session),
            )
        except DuplicateKeyError as exc:
            raise DatabaseDuplicateKeyError(
                f"Duplicate key on find_one_and_update in '{self.collection_name}'."
            ) from exc
        except PyMongoError as exc:
            logger.error(
                "Mongo find_one_and_update error on %s: %s",
                self.collection_name,
                type(exc).__name__,
            )
            raise DatabaseOperationError(
                f"Failed to atomically update '{self.collection_name}'."
            ) from exc

    async def delete_one(
        self,
        filter_query: dict[str, Any],
        *,
        session: AsyncClientSession | None = None,
    ) -> int:
        try:
            result = await self.collection.delete_one(
                filter_query, **self._session_kwargs(session)
            )
            return int(result.deleted_count)
        except PyMongoError as exc:
            logger.error(
                "Mongo delete_one error on %s: %s", self.collection_name, type(exc).__name__
            )
            raise DatabaseOperationError(
                f"Failed to delete from '{self.collection_name}'."
            ) from exc

    async def count_documents(
        self,
        filter_query: dict[str, Any] | None = None,
        *,
        session: AsyncClientSession | None = None,
    ) -> int:
        try:
            return int(
                await self.collection.count_documents(
                    filter_query or {}, **self._session_kwargs(session)
                )
            )
        except PyMongoError as exc:
            logger.error(
                "Mongo count_documents error on %s: %s",
                self.collection_name,
                type(exc).__name__,
            )
            raise DatabaseOperationError(
                f"Failed to count documents in '{self.collection_name}'."
            ) from exc

    async def ensure_indexes(self, indexes: list[IndexModel]) -> list[str]:
        if not indexes:
            return []
        try:
            return await self.collection.create_indexes(indexes)
        except PyMongoError as exc:
            logger.error(
                "Mongo create_indexes error on %s: %s",
                self.collection_name,
                type(exc).__name__,
            )
            raise DatabaseOperationError(
                f"Failed to create indexes on '{self.collection_name}'."
            ) from exc
