from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.channel_connection_journal import ChannelConnectionJournal, journal_page
from app.bot.channel_connection_recovery import ChannelConnectionRecovery, RETRY_DELAYS
from app.bot.menu import MenuRepository
from app.bot.runtime import MaxBotRuntime
from app.db.models import Admin, Base, Channel
from app.integrations.max_client import MaxApiError, RealMaxClient
from test_channel_connection_recovery import MemoryRedis


def parse(raw):
    return RealMaxClient(token="fixture")._parse_update(raw)


@pytest.fixture
async def actorless_runtime():
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    clock = [1000.0]
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "channel", "title": "Synthetic"}),
        get_admins=AsyncMock(side_effect=MaxApiError(403, "denied")),
        get_me=AsyncMock(return_value={"user_id": 202}),
        send_message=AsyncMock(), send_chat_message=AsyncMock(),
        answer_callback=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, sessions)
    runtime.channel_recovery = ChannelConnectionRecovery(MemoryRedis(), clock=lambda: clock[0])
    runtime.connection_journal = ChannelConnectionJournal(sessions)
    runtime.repo.queue_system_channel_connected = AsyncMock()
    runtime._render = AsyncMock()
    try:
        yield runtime, client, sessions, clock
    finally:
        await engine.dispose()


async def test_december_channel_actorless_403_then_success_and_removal(actorless_runtime):
    runtime, client, sessions, clock = actorless_runtime
    event = parse({"update_type": "bot_added", "timestamp": 1, "chat_id": -404, "is_channel": True})
    assert event.user_id is None
    await runtime.handle(event)
    assert (await runtime.channel_recovery._get("-404"))["status"] == "pending"
    client.send_message.assert_not_awaited()
    async with sessions() as db:
        assert await db.scalar(select(Channel)) is None
    clock[0] += RETRY_DELAYS[0]
    client.get_admins.side_effect = None
    client.get_admins.return_value = {"members": [{"user_id": 101, "is_owner": True}, {"user_id": 202, "is_admin": True}]}
    await runtime._retry_pending_channel_connection()
    async with sessions() as db:
        channel = await db.scalar(select(Channel))
        assert channel.external_id == "-404" and channel.max_owner_user_id == "101"
        assert channel.accepting
        rows = await journal_page(db, "chat", "-404", 0)
        assert any(row.owner_id == "101" and row.event == "roles_checked" for row in rows)
        assert all(row.actor_id is None for row in rows)
    assert (await runtime.channel_recovery._get("-404"))["status"] == "connected"
    assert client.send_message.await_args.args[0] == "101"
    await runtime.handle(parse({"update_type": "bot_removed", "chat_id": -404, "is_channel": True}))
    async with sessions() as db:
        assert not (await db.scalar(select(Channel))).accepting
    assert (await runtime.channel_recovery._get("-404"))["status"] == "removed"


@pytest.mark.parametrize("event", [
    {"update_type": "bot_removed", "chat_id": -404},
    {"update_type": "bot_removed", "chat": {"chat_id": -404}},
    {"update_type": "bot_removed", "chat_id": -404, "is_channel": True, "user": {"user_id": 999}},
])
async def test_removed_known_primary_without_owner_identity(actorless_runtime, event):
    runtime, client, sessions, _ = actorless_runtime
    async with sessions() as db:
        owner = Admin(external_id="101")
        db.add(owner)
        await db.flush()
        db.add(Channel(admin_id=owner.id, external_id="-404", title="Synthetic", public_slug="synthetic", max_connection_kind="PRIMARY"))
        await db.commit()
    await runtime.handle(parse(event))
    async with sessions() as db:
        assert not (await db.scalar(select(Channel))).accepting
    client.get_admins.assert_not_awaited()


async def test_actorless_group_requires_explicit_authenticated_confirmation():
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "chat", "title": "Group"}),
        get_admins=AsyncMock(return_value={"members": [{"user_id": 101, "is_admin": True}, {"user_id": 202, "is_admin": True}]}),
        get_me=AsyncMock(return_value={"user_id": 202}),
        send_message=AsyncMock(), send_chat_message=AsyncMock(), answer_callback=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, None)
    runtime.repo = AsyncMock(spec=MenuRepository)
    runtime.repo.pending_inbox_channel.return_value = "channel-1"
    runtime.repo.channel_owned.return_value = True
    runtime.repo.channel_by_inbox_chat.return_value = None
    runtime._bind_inbox_chat = AsyncMock()
    await runtime.handle(parse({"update_type": "bot_added", "chat_id": -505, "is_channel": False}))
    runtime._bind_inbox_chat.assert_not_awaited()
    runtime.repo.pending_inbox_candidates.assert_not_awaited()
    assert client.send_chat_message.await_args.kwargs["buttons"][0][0]["callback_data"] == "inbox_confirm:-505"
    await runtime.handle(parse({"update_type": "message_callback", "chat_id": -505,
        "callback": {"callback_id": "confirm-1", "payload": "inbox_confirm:-505", "user": {"user_id": 101}}}))
    runtime._bind_inbox_chat.assert_awaited_once_with("101", "channel-1", "-505")


@pytest.mark.parametrize("case", ["no_actor_admin", "no_bot_admin", "other_binding", "wrong_type", "not_owner", "403"])
async def test_actorless_inbox_confirmation_fails_closed(case):
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "chat"}),
        get_admins=AsyncMock(return_value={"members": [{"user_id": 101, "is_admin": True}, {"user_id": 202, "is_admin": True}]}),
        get_me=AsyncMock(return_value={"user_id": 202}), send_message=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, None)
    runtime.repo = AsyncMock(spec=MenuRepository)
    runtime.repo.pending_inbox_channel.return_value = "channel-1"
    runtime.repo.channel_owned.return_value = case != "not_owner"
    runtime.repo.channel_by_inbox_chat.return_value = SimpleNamespace(id="other") if case == "other_binding" else None
    runtime._bind_inbox_chat = AsyncMock()
    if case == "no_actor_admin":
        client.get_admins.return_value["members"][0]["is_admin"] = False
    if case == "no_bot_admin":
        client.get_admins.return_value["members"][1]["is_admin"] = False
    if case == "wrong_type":
        client.get_chat.return_value["type"] = "channel"
    if case == "403":
        client.get_admins.side_effect = MaxApiError(403, "denied")
    await runtime._confirm_actorless_inbox("101", "-505")
    runtime._bind_inbox_chat.assert_not_awaited()


async def test_actorless_group_command_uses_direct_chat_not_forwarded_source():
    runtime = MaxBotRuntime(SimpleNamespace(), None)
    runtime._confirm_actorless_inbox = AsyncMock()
    await runtime._message(parse({"update_type": "message_created", "message": {
        "sender": {"user_id": 101}, "recipient": {"chat_id": -505, "chat_type": "chat"},
        "link": {"chat_id": -999}, "body": {"mid": "m1", "text": "/connect_inbox"},
    }}))
    runtime._confirm_actorless_inbox.assert_awaited_once_with("101", "-505")
