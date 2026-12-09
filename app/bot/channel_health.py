"""Reconcile saved primary-channel destinations with official MAX observations."""
import asyncio
import json
import logging

from sqlalchemy import select

from app.db.models import Admin, Channel, TrafficProfile
from app.integrations.max_client import MaxApiError

logger = logging.getLogger(__name__)


def metadata(channel):
    try:
        value = json.loads(channel.max_chat_metadata_json or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def suspend(channel, reason):
    state = metadata(channel)
    state.setdefault("receiving_before_suspend", channel.accepting)
    state["connection_problem"] = reason
    channel.accepting = False
    channel.max_chat_metadata_json = json.dumps(state, ensure_ascii=False)


def restore(channel):
    state = metadata(channel)
    if "connection_problem" in state:
        channel.accepting = state.pop("receiving_before_suspend", False) is True
        state.pop("connection_problem")
        channel.max_chat_metadata_json = json.dumps(state, ensure_ascii=False)


async def observe(client, external_id, saved_owner, bot_id):
    from app.bot.menu import official_channel_roles
    from app.traffic.deep_link import valid_max_target

    try:
        chat = await client.get_chat(external_id)
        if str(chat.get("chat_id")) != str(external_id):
            return "channel_unverified", None
        admins = await client.get_admins(external_id)
    except MaxApiError as exc:
        if exc.status_code in (403, 404):
            return f"max_{exc.status_code}", None
        raise
    owner, admin = official_channel_roles(chat, admins, bot_id)
    if not owner or not admin:
        return "roles_unverified", None
    if owner != saved_owner:
        return "owner_changed", None
    link = chat.get("link")
    try:
        return None, link if isinstance(link, str) and valid_max_target(link) else None
    except ValueError:
        return None, None


async def reconcile_channels(client, session_factory):
    cursor = ""
    while True:
        try:
            async with session_factory() as db:
                row = (await db.execute(select(Channel.id, Channel.external_id, Admin.external_id, Channel.max_chat_metadata_json)
                    .join(Admin, Channel.admin_id == Admin.id)
                    .where(Channel.id > cursor, Channel.max_connection_kind == "PRIMARY",
                           Channel.bot_connection_id.is_(None))
                    .order_by(Channel.id).limit(1))).first()
            if row is None:
                cursor = ""
                await asyncio.sleep(60)
                continue
            cursor, external_id, owner, previous_metadata = row
            bot_id = (await client.get_me())["user_id"]
            result = await observe(client, external_id, owner, bot_id)
            if result[0]:
                # Confirm access loss independently before changing customer state.
                await asyncio.sleep(2)
                if await observe(client, external_id, owner, bot_id) != result:
                    continue
            problem, target = result
            async with session_factory() as db:
                channel = await db.scalar(select(Channel).join(Admin).where(
                    Channel.id == cursor, Channel.external_id == external_id, Admin.external_id == owner,
                    Channel.max_connection_kind == "PRIMARY", Channel.bot_connection_id.is_(None)
                ).with_for_update(of=Channel))
                if channel and channel.max_chat_metadata_json == previous_metadata:
                    if problem:
                        suspend(channel, problem)
                    else:
                        restore(channel)
                    profile = await db.scalar(select(TrafficProfile).where(TrafficProfile.channel_id == cursor))
                    if profile and (problem or target is not None):
                        profile.target_url = target
                    await db.commit()
        except Exception as exc:
            logger.warning("MAX channel health check failed: %s", type(exc).__name__)
        await asyncio.sleep(10)
