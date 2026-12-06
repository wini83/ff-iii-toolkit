"""Temporary Redis previews with atomic, globally bounded admission/eviction."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from redis.asyncio import Redis

from services.infrastructure.redis_previews import RedisPreviewStorage
from services.velobank_import.parser import VeloBankStatement
from services.velobank_import.session import (
    PREVIEW_TTL_SECONDS,
    ImportPreview,
    PreviewNotFound,
    deserialize_preview,
    serialize_preview,
)

logger = logging.getLogger(__name__)


class RedisVeloBankPreviewStore(RedisPreviewStorage):
    def __init__(
        self,
        redis: Redis,
        *,
        namespace: str = "ff-iii-toolkit:{velobank-preview-v1}",
        ttl_seconds: int = PREVIEW_TTL_SECONDS,
    ):
        super().__init__(redis, namespace=namespace, ttl_seconds=ttl_seconds)

    async def create(self, owner: UUID, statement: VeloBankStatement) -> ImportPreview:
        entry = ImportPreview(
            uuid4(),
            owner,
            statement,
            datetime.now(UTC) + timedelta(seconds=self.ttl_seconds),
        )
        payload = serialize_preview(entry)
        # Enforce the same wire validation as reads before touching Redis.
        entry = deserialize_preview(payload)
        await self.put(entry.id, owner, payload)
        return entry

    async def get(self, key: UUID, owner: UUID) -> ImportPreview:
        try:
            payload = await self.read(key, owner)
            entry = deserialize_preview(payload)
            if (
                entry.id != key
                or entry.owner != owner
                or entry.expires_at <= datetime.now(UTC)
            ):
                raise PreviewNotFound()
            return entry
        except ValueError, UnicodeDecodeError:
            # Never log bank data or delete a possibly concurrently replaced key.
            logger.warning("Ignoring invalid VeloBank preview payload")
            raise PreviewNotFound() from None

    async def delete(self, key: UUID, owner: UUID) -> None:
        # Validate ownership and expiry before an atomic payload/index removal.
        await self.get(key, owner)
        await self.remove(key, owner)
