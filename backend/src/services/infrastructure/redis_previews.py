"""Bounded storage for temporary, user-owned preview payloads."""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

MAX_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_PREVIEWS_PER_USER = 5
MAX_PREVIEWS_GLOBAL = 100
PREVIEW_TTL_SECONDS = 1800


class PreviewStoreUnavailable(RuntimeError):
    """Preview storage cannot be reached."""


class PreviewNotFound(LookupError):
    """Missing, expired or inaccessible preview."""


class PreviewLimitReached(RuntimeError):
    """Existing previews are retained until their deadlines."""


class PreviewTooLarge(ValueError):
    """Serialized preview exceeds the storage budget."""


# One index of at most 100 owner:id members avoids persistent per-user indexes.
# Scores are deadlines, also giving oldest-first eviction for a fixed TTL.
# Every key shares a hash tag. This script requires no SCAN, KEYS or background job.
# Explicit script flags (no allow-oom) make Redis reject OOM before any writes.
# Legacy EVAL mode can bypass OOM checks after the initial index cleanup.
CREATE = """#!lua
local index, prefix = KEYS[1], ARGV[1]
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local ttl = tonumber(ARGV[5])
redis.call('ZREMRANGEBYSCORE', index, '-inf', now)
local members = redis.call('ZRANGE', index, 0, -1)
local own = {}
for _, member in ipairs(members) do
    if redis.call('EXISTS', prefix .. member) == 0 then
        redis.call('ZREM', index, member)
    elseif string.sub(member, 1, string.len(ARGV[2])) == ARGV[2] then
        table.insert(own, member)
    end
end
local function discard(member)
    redis.call('DEL', prefix .. member)
    redis.call('ZREM', index, member)
end
if ARGV[8] == 'retain' and (#own >= tonumber(ARGV[6]) or redis.call('ZCARD', index) >= tonumber(ARGV[7])) then
    return 0
end
while #own >= tonumber(ARGV[6]) do
    discard(table.remove(own, 1))
end
while redis.call('ZCARD', index) >= tonumber(ARGV[7]) do
    discard(redis.call('ZRANGE', index, 0, 0)[1])
end
redis.call('SET', KEYS[2], ARGV[4], 'EX', ttl)
redis.call('ZADD', index, now + ttl, ARGV[3])
redis.call('EXPIRE', index, ttl)
return 1
"""

# Keep deletion available during OOM: neither command allocates preview data.
DELETE = """
local removed = redis.call('DEL', KEYS[2])
redis.call('ZREM', KEYS[1], ARGV[1])
return removed
"""

DELETE_OWNED = """
local index, prefix, owner = KEYS[1], ARGV[1], ARGV[2]
local removed = 0
for _, member in ipairs(redis.call('ZRANGE', index, 0, -1)) do
    if string.sub(member, 1, string.len(owner)) == owner then
        removed = removed + redis.call('DEL', prefix .. member)
        redis.call('ZREM', index, member)
    end
end
return removed
"""


class RedisPreviewStorage:
    def __init__(
        self,
        redis: Redis,
        *,
        namespace: str,
        ttl_seconds: int,
    ):
        if not namespace or ttl_seconds <= 0:
            raise ValueError("Preview namespace and positive TTL required")
        self.redis = redis
        self.prefix = namespace + ":data:"
        self.index = namespace + ":index"
        self.ttl_seconds = ttl_seconds

    def _key(self, key: UUID, owner: UUID) -> str:
        return self.prefix + f"{owner}:{key}"

    async def _execute[R](self, operation: Callable[..., Awaitable[R]], *args) -> R:
        try:
            async with asyncio.timeout(2):
                return await operation(*args)
        except RedisError, OSError, TimeoutError:
            raise PreviewStoreUnavailable("Preview storage unavailable") from None

    async def put(
        self, key: UUID, owner: UUID, payload: str, *, retain_existing: bool = False
    ) -> None:
        stored = await self._execute(
            self.redis.eval,
            CREATE,
            2,
            self.index,
            self._key(key, owner),
            self.prefix,
            f"{owner}:",
            f"{owner}:{key}",
            payload,
            self.ttl_seconds,
            MAX_PREVIEWS_PER_USER,
            MAX_PREVIEWS_GLOBAL,
            "retain" if retain_existing else "evict",
        )
        if stored == 0:
            raise PreviewLimitReached()

    async def read(self, key: UUID, owner: UUID) -> str | bytes:
        payload = await self._execute(self.redis.get, self._key(key, owner))
        if payload is None:
            raise PreviewNotFound()
        return payload

    async def remove(self, key: UUID, owner: UUID) -> None:
        removed = await self._execute(
            self.redis.eval,
            DELETE,
            2,
            self.index,
            self._key(key, owner),
            f"{owner}:{key}",
        )
        if not removed:
            raise PreviewNotFound()

    async def remove_owned(self, owner: UUID) -> int:
        return await self._execute(
            self.redis.eval, DELETE_OWNED, 1, self.index, self.prefix, f"{owner}:"
        )
