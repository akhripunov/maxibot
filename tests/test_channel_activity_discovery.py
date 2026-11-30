from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.bot.channel_connection_recovery import activity_channel_id, ChannelConnectionRecovery, RecoveryStorageError
from app.bot.runtime import MaxBotRuntime
from app.bot.menu import MenuRepository, official_bot_added_channel
from app.db.models import Admin, Base, Channel, ChannelSlugRegistry, LandingPage, TrafficProfile
from app.integrations.max_client import MaxApiError, MaxUpdate, RealMaxClient
from test_channel_connection_recovery import MemoryRedis


def parse(raw):
    return RealMaxClient(token="fixture")._parse_update(raw)


@pytest.mark.parametrize("raw", [
    {"update_type": "user_added", "chat_id": -404, "user": {"user_id": 101}},
    {"update_type": "user_removed", "channel_id": -404, "user": {"user_id": 101}},
    {"update_type": "join_request_created", "channel_id": {"chat_id": -404}},
    {"update_type": "message_created", "message": {"recipient": {"chat_id": -404, "chat_type": "channel"}, "body": {"mid": "m1", "text": "Post"}}},
    {"update_type": "chat_title_changed", "chat": {"chat_id": -404, "type": "channel"}},
    {"update_type": "bot_admin_permissions_changed", "chat_id": -404, "is_channel": True},
])
def test_extract_direct_channel_candidates(raw):
    assert activity_channel_id(parse(raw)) == "-404"


@pytest.mark.parametrize("raw", [
    {"update_type": "message_created", "message": {"recipient": {"user_id": 202, "chat_type": "dialog"}, "link": {"chat_id": -404}, "body": {"text": "Forward"}}},
    {"update_type": "message_created", "message": {"recipient": {"chat_id": -500, "chat_type": "chat"}, "link": {"chat_id": -404}, "body": {"text": "Forward"}}},
    {"update_type": "message_created", "chat_id": -404, "message": {"recipient": {"chat_id": -405, "chat_type": "channel"}, "body": {"text": "Conflict"}}},
    {"update_type": "user_added", "chat_id": -404, "channel_id": -405},
    {"update_type": "user_added", "chat_id": -404, "is_channel": False},
    {"update_type": "user_added", "chat_id": -404, "chat_type": "group"},
    {"update_type": "user_added", "chat_id": 101, "user": {"user_id": 101}},
    {"update_type": "user_added", "chat_id": "12345678901234567890"},
    {"update_type": "bot_removed", "chat_id": -404, "is_channel": True},
])
def test_excludes_private_forwarded_conflicting_or_removed(raw):
    assert activity_channel_id(parse(raw)) is None


@pytest.fixture
async def activity_runtime():
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "channel", "title": "Recovered"}),
        get_admins=AsyncMock(return_value={"members": [{"user_id": 101, "is_owner": True}, {"user_id": 202, "is_admin": True}]}),
        get_me=AsyncMock(return_value={"user_id": 202}),
        send_message=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, sessions)
    runtime.channel_recovery = ChannelConnectionRecovery(MemoryRedis())
    runtime.repo.queue_system_channel_connected = AsyncMock()
    runtime._render = AsyncMock()
    runtime._message = AsyncMock()
    try:
        yield runtime, client, sessions
    finally:
        await engine.dispose()


async def test_activity_recovers_missing_channel_without_bot_added(activity_runtime):
    runtime, client, sessions = activity_runtime
    event = parse({"update_type": "user_added", "chat_id": -404, "user": {"user_id": 303}})
    await runtime.handle(event)
    assert await runtime.channel_recovery.due() == "-404"
    client.get_chat.assert_not_awaited()
    # Normal membership path did not fabricate a channel/membership before proof.
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Channel)) == 0
    await runtime._retry_pending_channel_connection()
    async with sessions() as db:
        channel = await db.scalar(select(Channel))
        assert channel.external_id == "-404"
        assert channel.max_owner_user_id == "101"
        assert await db.scalar(select(func.count()).select_from(LandingPage)) == 1
        assert await db.scalar(select(func.count()).select_from(TrafficProfile)) == 1
    assert (await runtime.channel_recovery._get("-404"))["status"] == "connected"
    runtime.repo.queue_system_channel_connected.assert_not_awaited()
    await runtime.handle(event)
    assert client.get_chat.await_count == 1


async def test_channel_post_discovery_and_replay_preserve_budget(activity_runtime):
    runtime, client, _ = activity_runtime
    event = parse({"update_type": "message_created", "message": {
        "recipient": {"chat_id": -404, "chat_type": "channel"}, "body": {"mid": "m1", "text": "Post"},
    }})
    client.get_admins.side_effect = MaxApiError(403, "no access")
    await runtime.handle(event)
    await runtime._retry_pending_channel_connection()
    first = await runtime.channel_recovery._get("-404")
    assert first["attempts"] == 1 and first["reason"] == "max_api_403"
    await runtime.handle(event)
    assert (await runtime.channel_recovery._get("-404")) == first
    assert await runtime.channel_recovery.due() is None
    runtime._message.assert_awaited_once()


async def test_untyped_group_candidate_rejected_by_official_chat_type(activity_runtime):
    runtime, client, sessions = activity_runtime
    client.get_chat.return_value = {"type": "chat", "title": "Group"}
    await runtime.handle(parse({"update_type": "user_added", "chat_id": -404, "user": {"user_id": 303}}))
    await runtime._retry_pending_channel_connection()
    assert (await runtime.channel_recovery._get("-404"))["reason"] == "not_channel"
    client.get_admins.assert_not_awaited()
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Channel)) == 0


async def test_owner_deleted_channel_never_reconnected_by_activity(activity_runtime):
    runtime, client, sessions = activity_runtime
    event = parse({"update_type": "user_added", "chat_id": -404, "user": {"user_id": 303}})
    await runtime.handle(event)
    # Owner disconnects after queueing and before the retry.
    async with sessions() as db:
        db.add(ChannelSlugRegistry(max_channel_external_id="-404", public_slug="removed", disconnected_at=datetime.now(timezone.utc)))
        await db.commit()
    await runtime._retry_pending_channel_connection()
    assert (await runtime.channel_recovery._get("-404"))["reason"] == "channel_disconnected"
    client.get_chat.assert_not_awaited()
    await runtime.handle(event)
    assert await runtime.channel_recovery.due() is None
    payload = official_bot_added_channel(client.get_chat.return_value, None, admins=client.get_admins.return_value, bot_user_id=202)
    assert (await runtime.repo.connect_channel_from_bot_added("-404", payload, activity_recovery=True))["reason"] == "channel_disconnected"
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Channel)) == 0
        assert await db.scalar(select(func.count()).select_from(Admin)) == 0


async def test_activity_does_not_refresh_existing_channel(activity_runtime):
    runtime, client, sessions = activity_runtime
    payload = official_bot_added_channel(client.get_chat.return_value, None, admins=client.get_admins.return_value, bot_user_id=202)
    assert (await runtime.repo.connect_channel_from_bot_added("-404", payload))["status"] == "created"
    await runtime.handle(parse({"update_type": "user_added", "chat_id": -404, "user": {"user_id": 303}}))
    assert await runtime.channel_recovery._get("-404") is None
    client.get_chat.assert_not_awaited()
    result = await runtime.repo.connect_channel_from_bot_added("-404", dict(payload, title="Other"), activity_recovery=True)
    assert result == {"status": "duplicate", "reason": "already_registered"}
    async with sessions() as db:
        assert (await db.scalar(select(Channel))).title == "Recovered"


async def test_custom_events_and_removed_records_not_requeued(activity_runtime):
    runtime, _, _ = activity_runtime
    event = MaxUpdate(update_type="user_added", chat_id="-404", raw={"is_channel": True}, bot_connection_id="custom")
    await runtime.handle(event)
    assert await runtime.channel_recovery._get("-404") is None
    await runtime.channel_recovery.remember("-404")
    await runtime.channel_recovery.remove("-404")
    event.bot_connection_id = None
    await runtime.handle(event)
    assert (await runtime.channel_recovery._get("-404"))["status"] == "removed"
    assert await runtime.channel_recovery.due() is None


async def test_activity_storage_failure_precedes_message_dedup(activity_runtime):
    runtime, _, _ = activity_runtime
    event = parse({"update_type": "message_created", "message": {
        "recipient": {"chat_id": -404, "chat_type": "channel"}, "body": {"mid": "m1", "text": "Post"},
    }})
    original = runtime.channel_recovery.remember
    runtime.channel_recovery.remember = AsyncMock(side_effect=RecoveryStorageError("offline"))
    with pytest.raises(RecoveryStorageError):
        await runtime.handle(event)
    runtime._message.assert_not_awaited()
    runtime.channel_recovery.remember = original
    await runtime.handle(event)
    runtime._message.assert_awaited_once()
    assert await runtime.channel_recovery.due() == "-404"


async def test_known_inbox_chat_not_queued(activity_runtime):
    runtime, client, sessions = activity_runtime
    payload = official_bot_added_channel(client.get_chat.return_value, None, admins=client.get_admins.return_value, bot_user_id=202)
    await runtime.repo.connect_channel_from_bot_added("-404", payload)
    async with sessions() as db:
        channel = await db.scalar(select(Channel))
        channel.inbox_chat_id = "-505"
        await db.commit()
    await runtime.handle(parse({"update_type": "user_added", "chat_id": -505, "user": {"user_id": 303}}))
    assert await runtime.channel_recovery._get("-505") is None
    client.get_chat.assert_not_awaited()


@pytest.mark.parametrize("raw", [
    {"update_type": "bot_added", "chat_id": -404, "user": {"user_id": 101}},
    {"update_type": "bot_added", "chat": {"chat_id": -404}},
])
def test_unclassified_bot_added_is_only_an_opt_in_candidate(raw):
    update = parse(raw)
    assert activity_channel_id(update) is None
    assert activity_channel_id(update, allow_unclassified_bot_added=True) == "-404"


@pytest.mark.parametrize("raw", [
    {"update_type": "bot_added", "chat_id": -404, "is_channel": False},
    {"update_type": "bot_added", "chat_id": -404, "chat_type": "group"},
    {"update_type": "bot_added", "chat_id": 101, "user": {"user_id": 101}},
    {"update_type": "bot_added", "chat_id": -404, "chat": {"chat_id": -505}},
])
def test_unclassified_candidate_rejects_nonchannel_or_conflicting_identity(raw):
    assert activity_channel_id(parse(raw), allow_unclassified_bot_added=True) is None


@pytest.mark.parametrize("event", [
    {"update_type": "bot_added", "chat_id": -404, "user": {"user_id": 101}},
    {"update_type": "bot_added", "chat": {"chat_id": -404}, "user": {"user_id": 101}},
])
async def test_unclassified_addition_recovers_only_after_official_verification(activity_runtime, event):
    runtime, client, sessions = activity_runtime
    await runtime.handle(parse(event))
    assert await runtime.channel_recovery.due() == "-404"
    await runtime._retry_pending_channel_connection()
    async with sessions() as db:
        assert (await db.scalar(select(Channel))).external_id == "-404"
    runtime.repo.queue_system_channel_connected.assert_not_awaited()
    assert (await runtime.channel_recovery._get("-404"))["status"] == "connected"


async def test_unclassified_addition_cannot_reconnect_removed_channel(activity_runtime):
    runtime, client, sessions = activity_runtime
    async with sessions() as db:
        db.add(ChannelSlugRegistry(max_channel_external_id="-404", public_slug="removed", disconnected_at=datetime.now(timezone.utc)))
        await db.commit()
    await runtime.handle(parse({"update_type": "bot_added", "chat_id": -404}))
    assert await runtime.channel_recovery.due() is None
    client.get_chat.assert_not_awaited()


async def test_nested_removal_cancels_pending_unclassified_addition(activity_runtime):
    runtime, client, _ = activity_runtime
    await runtime.handle(parse({"update_type": "bot_added", "chat": {"chat_id": -404}}))
    assert await runtime.channel_recovery.due() == "-404"
    await runtime.handle(parse({"update_type": "bot_removed", "chat": {"chat_id": -404}}))
    assert await runtime.channel_recovery.due() is None
    assert (await runtime.channel_recovery._get("-404"))["status"] == "removed"
    client.get_chat.assert_not_awaited()
