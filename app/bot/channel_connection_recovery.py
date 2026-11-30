"""Bounded durable recovery of primary-channel bot_added events.

Only the existing primary worker uses this store. Redis AOF/volume keeps
pending records across worker restarts; PostgreSQL remains authoritative for
connected channels. Never store MAX payloads, links, owners or credentials.
"""
from __future__ import annotations

import json
import re
import time

from redis.exceptions import RedisError

KEY = "maxibot:primary-channel-recovery:v1"
RETRY_DELAYS = (15, 60, 180, 600, 1800, 3600, 7200, 14400, 28800, 86400)
RETENTION_SECONDS = 7 * 86400
MAX_RECORDS = 2048
SUCCESS = {"created", "updated", "duplicate"}
PERMANENT_REJECTIONS = {"channel_owned_by_another_admin", "channel_admin_conflict", "channel_slug_conflict", "channel_disconnected", "not_channel"}
MEMBERSHIP_EVENTS = {"user_added", "user_removed", "join_request_created", "join_request"}
NON_ACTIVITY_EVENTS = {"bot_added", "bot_removed", "bot_started", "bot_stopped", "dialog_removed", "message_callback"}
NON_CHANNEL_TYPES = {"chat", "group", "dialog", "private"}


def activity_channel_id(update, *, allow_unclassified_bot_added=False):
    """Extract only direct chat identity, never forwarded/link/source IDs.

    Untyped membership events can be candidates; official get_chat must
    establish that the candidate really is a channel before registration.
    """
    unclassified_add = allow_unclassified_bot_added and update.update_type in {"bot_added", "bot_removed"}
    if update.bot_connection_id or (update.update_type in NON_ACTIVITY_EVENTS and not unclassified_add):
        return None
    raw = update.raw or {}
    if not isinstance(raw, dict):
        return None
    nested = raw.get("chat") if isinstance(raw.get("chat"), dict) else {}
    message = raw.get("message") or raw.get("body") or {}
    if not isinstance(message, dict):
        message = {}
    recipient = message.get("recipient") or raw.get("recipient") or {}
    if not isinstance(recipient, dict):
        return None
    types = {str(value).lower() for value in (
        raw.get("chat_type"), raw.get("type"), nested.get("chat_type"), nested.get("type"),
        recipient.get("chat_type"), recipient.get("type"),
    ) if value is not None}
    if types & NON_CHANNEL_TYPES or raw.get("is_channel") is False:
        return None
    explicit = raw.get("is_channel") is True or "channel" in types
    if not explicit and update.update_type not in MEMBERSHIP_EVENTS and not unclassified_add:
        return None
    if recipient.get("user_id") is not None and recipient.get("chat_id") is None:
        return None
    direct_ids = [update.chat_id, raw.get("chat_id"), nested.get("chat_id") or nested.get("id"),
                  recipient.get("chat_id")]
    if update.update_type in MEMBERSHIP_EVENTS:
        value = raw.get("channel_id")
        if isinstance(value, dict):
            value = value.get("chat_id") or value.get("id")
        direct_ids.append(value)
    ids = set()
    for value in direct_ids:
        if value is None or value == "":
            continue
        if type(value) not in (str, int):
            return None
        value = str(value)
        if not re.fullmatch(r"-?[1-9][0-9]{0,18}", value) or not -(2**63) <= int(value) < 2**63:
            return None
        ids.add(value)
    if len(ids) != 1:
        return None
    chat_id = ids.pop()
    # An untyped addition is only a candidate, never proof of a channel.
    if unclassified_add and not chat_id.startswith("-"):
        return None
    if not explicit and update.user_id is not None and chat_id == str(update.user_id):
        return None
    return chat_id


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

    async def remember(self, chat_id, *, activity=False):
        chat_id = str(chat_id)
        record = await self._get(chat_id)
        if record and activity:
            # Activity never resets a retry budget or resurrects a tombstone.
            return False
        if record and record["status"] == "pending":
            if record.get("origin") == "activity":
                # A fresh explicit bot_added is the normal reconnect flow.
                record["origin"] = "bot_added"
                await self._put(chat_id, record)
            return False  # A replay must not reset its attempt budget.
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
        origin = "activity" if activity else "bot_added"
        await self._put(chat_id, {"status": "pending", "reason": "channel_activity" if activity else "bot_added",
                                  "origin": origin, "attempts": 0, "first_seen": now,
                                  "updated_at": now, "next_at": now})
        return True

    async def is_activity(self, chat_id):
        record = await self._get(chat_id)
        return bool(record and record.get("origin") == "activity")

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
