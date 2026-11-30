"""Bounded durable recovery of primary-channel bot_added events.

Only the existing primary worker uses this store. Redis AOF/volume keeps
pending records across worker restarts; PostgreSQL remains authoritative for
connected channels. Never store MAX payloads, links, owners or credentials.
"""
from __future__ import annotations

import json
import time

from redis.exceptions import RedisError

KEY = "maxibot:primary-channel-recovery:v1"
RETRY_DELAYS = (15, 60, 180, 600, 1800, 3600, 7200, 14400, 28800, 86400)
RETENTION_SECONDS = 7 * 86400
MAX_RECORDS = 2048
SUCCESS = {"created", "updated", "duplicate"}
PERMANENT_REJECTIONS = {"channel_owned_by_another_admin", "channel_admin_conflict", "channel_slug_conflict"}


class RecoveryStorageError(RuntimeError):
    """A channel update cannot safely be acknowledged before it is recorded."""


class ChannelConnectionRecovery:
    def __init__(self, redis, *, clock=time.time):
        self.redis = redis
        self.clock = clock

    async def _get(self, chat_id):
        try:
            value = await self.redis.hget(KEY, str(chat_id))
            return json.loads(value) if value is not None else None
        except (RedisError, ValueError, TypeError) as exc:
            raise RecoveryStorageError("channel recovery read failed") from exc

    async def _all(self):
        try:
            return {key: json.loads(value) for key, value in (await self.redis.hgetall(KEY)).items()}
        except (RedisError, ValueError, TypeError) as exc:
            raise RecoveryStorageError("channel recovery read failed") from exc

    async def _put(self, chat_id, record):
        try:
            await self.redis.hset(KEY, str(chat_id), json.dumps(record, separators=(",", ":")))
        except RedisError as exc:
            raise RecoveryStorageError("channel recovery write failed") from exc

    async def _delete(self, keys):
        if keys:
            try:
                await self.redis.hdel(KEY, *keys)
            except RedisError as exc:
                raise RecoveryStorageError("channel recovery cleanup failed") from exc

    async def _prune(self, records):
        now = self.clock()
        # Pending attempts are never silently evicted. An expired pending
        # attempt becomes terminal, retaining the ID for manual diagnosis.
        for chat_id, record in records.items():
            if record["status"] == "pending" and now - record["first_seen"] >= RETENTION_SECONDS:
                record.update(status="exhausted", reason="retry_window_expired", updated_at=now)
                await self._put(chat_id, record)
        expired = [key for key, rec in records.items()
                   if rec["status"] != "pending" and now - rec["updated_at"] >= RETENTION_SECONDS]
        await self._delete(expired)
        for key in expired:
            records.pop(key, None)
        return records

    async def remember(self, chat_id):
        chat_id = str(chat_id)
        record = await self._get(chat_id)
        if record and record["status"] == "pending":
            return  # A replay must not reset its attempt budget.
        if record is None:
            records = await self._prune(await self._all())
            if len(records) >= MAX_RECORDS:
                terminal = sorted(
                    (rec["updated_at"], key) for key, rec in records.items() if rec["status"] != "pending"
                )
                if not terminal:
                    raise RecoveryStorageError("channel recovery capacity exhausted")
                await self._delete([terminal[0][1]])
        now = self.clock()
        await self._put(chat_id, {"status": "pending", "reason": "bot_added", "attempts": 0,
                                  "first_seen": now, "updated_at": now, "next_at": now})

    async def record_result(self, chat_id, result):
        record = await self._get(chat_id)
        if not record or record["status"] != "pending":
            return
        now = self.clock()
        status = result.get("status", "error")
        reason = result.get("reason") or status
        # Only internal bounded status codes, never provider response bodies.
        if not isinstance(reason, str) or len(reason) > 64 or not all(c.isascii() and (c.isalnum() or c == "_") for c in reason):
            reason = "verification_failed"
        attempts = record["attempts"] + 1
        record.update(attempts=attempts, reason=reason, updated_at=now)
        if status in SUCCESS:
            record["status"] = "connected"
        elif reason in PERMANENT_REJECTIONS:
            record["status"] = "rejected"
        elif attempts > len(RETRY_DELAYS) or now - record["first_seen"] >= RETENTION_SECONDS:
            record["status"] = "exhausted"
        else:
            record["next_at"] = now + RETRY_DELAYS[attempts - 1]
        await self._put(chat_id, record)

    async def remove(self, chat_id):
        record = await self._get(chat_id)
        if record:
            record.update(status="removed", reason="bot_removed", updated_at=self.clock())
            await self._put(chat_id, record)

    async def due(self):
        records = await self._prune(await self._all())
        now = self.clock()
        eligible = [(rec["next_at"], key) for key, rec in records.items()
                    if rec["status"] == "pending" and rec["next_at"] <= now]
        return min(eligible)[1] if eligible else None
