"""Store parsed Alior statements for their owners in Redis."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict
from redis.asyncio import Redis

from services.infrastructure.redis_previews import (
    MAX_PREVIEW_BYTES,
    PREVIEW_TTL_SECONDS,
    PreviewNotFound,
    PreviewTooLarge,
    RedisPreviewStorage,
)
from services.reconciliation.alior_pdf import AliorStatement


class AliorPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1] = 1
    id: UUID
    owner: UUID
    statement: AliorStatement
    expires_at: AwareDatetime


class RedisAliorPreviewStore(RedisPreviewStorage):
    def __init__(
        self,
        redis: Redis,
        *,
        namespace: str = "ff-iii-toolkit:{alior-preview-v1}",
        ttl_seconds: int = PREVIEW_TTL_SECONDS,
    ):
        super().__init__(redis, namespace=namespace, ttl_seconds=ttl_seconds)

    async def create(self, owner: UUID, statement: AliorStatement) -> AliorPreview:
        entry = AliorPreview(
            id=uuid4(),
            owner=owner,
            statement=statement,
            expires_at=datetime.now(UTC) + timedelta(seconds=self.ttl_seconds),
        )
        payload = entry.model_dump_json()
        if len(payload.encode("utf-8")) > MAX_PREVIEW_BYTES:
            raise PreviewTooLarge()
        await self.put(entry.id, owner, payload, retain_existing=True)
        return entry

    async def get(self, key: UUID, owner: UUID) -> AliorPreview:
        payload = await self.read(key, owner)
        try:
            entry = AliorPreview.model_validate_json(payload)
        except ValueError:
            raise PreviewNotFound() from None
        if (
            entry.id != key
            or entry.owner != owner
            or entry.expires_at <= datetime.now(UTC)
        ):
            raise PreviewNotFound()
        return entry
