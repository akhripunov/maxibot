from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.bot.channel_connection_journal import ChannelConnectionJournal, journal_page, parse_screen, render_journal_page, search_channel_titles, recent_recheck_candidates
from app.bot.channel_connection_recovery import RecoveryStorageError
from app.bot.runtime import MaxBotRuntime
from app.bot.menu import render_screen
from app.db.models import Admin, Base, ChannelConnectionJournalEvent as Event, ChannelSlugRegistry
from app.integrations.max_client import MaxApiError, MaxMessage, MaxUpdate


@pytest.fixture
async def journal():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as db:
        await db.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield ChannelConnectionJournal(sessions), sessions
    finally:
        await engine.dispose()


async def test_unfinished_attempt_and_verified_channel_history(journal):
    audit, sessions = journal
    await audit.record("connect_clicked", actor_id=101, status="started")
    await audit.record("bot_added", actor_id=101, chat_id=-404)
    await audit.record("metadata_read", chat_id=-404, title="Moscow FM")
    await audit.record("verification_result", chat_id=-404, status="error", reason="max_api_403")
    await audit.record("roles_checked", chat_id=-404, owner_id=101, bot_is_admin=True)
    await audit.record("verification_result", chat_id=-404, owner_id=101, status="created")
    await audit.record("connect_clicked", actor_id=505, status="started")
    async with sessions() as db:
        rows = await journal_page(db, "user", "101", 0)
        assert len(rows) == 6
        assert any(row.reason == "max_api_403" for row in rows)
        assert any(row.channel_title == "Moscow FM" for row in rows)
        assert all(row.actor_id != "505" for row in rows)
        assert len(await journal_page(db, "chat", "-404", 0)) == 5
        assert len(await journal_page(db, "user", "505", 0)) == 1
        message, keyboard = render_journal_page(rows, "user", "101", 0)
        assert "Moscow FM" in message and "max_api_403" in message and "MAXIBOT админ: да" in message


async def test_authorization_and_retention(journal, monkeypatch):
    audit, sessions = journal
    monkeypatch.setattr("app.bot.menu.settings.maxibot_owner_user_id", "101")
    await audit.record("connect_clicked", actor_id=202, status="started")
    async with sessions() as db:
        db.add(Event(actor_id="303", event="connect_clicked", status="started",
                     created_at=datetime.now(timezone.utc)-timedelta(days=91)))
        await db.commit()
        owner = Admin(external_id="101")
        outsider = Admin(external_id="202")
        text, _ = await render_screen(db, outsider, "owner_connect_log")
        assert "доступен только владельцу" in text and "202" not in text
        text, _ = await render_screen(db, owner, "owner_connect_log")
        assert "202" in text and "303" not in text
    await audit.prune_due()
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Event)) == 1


async def test_metadata_saved_before_permission_failure(journal):
    audit, sessions = journal
    client = SimpleNamespace(get_chat=AsyncMock(return_value={"type": "channel", "title": "Moscow FM"}),
                             get_admins=AsyncMock(side_effect=MaxApiError(403, "private response")),
                             send_message=AsyncMock())
    runtime = MaxBotRuntime(client, sessions)
    runtime.connection_journal = audit
    await runtime._attempt_primary_channel_connection("-404")
    async with sessions() as db:
        rows = await journal_page(db, "chat", "-404", 0)
        assert {row.event for row in rows} == {"verification_started", "metadata_read", "permissions_denied", "verification_result"}
        assert any(row.channel_title == "Moscow FM" for row in rows)
        assert any(row.reason == "max_api_403" for row in rows)
        assert all(row.owner_id is None and row.bot_is_admin is None for row in rows)
        assert all(row.reason != "private response" for row in rows)


async def test_storage_failure_before_auto_verification(journal):
    audit, sessions = journal
    runtime = MaxBotRuntime(SimpleNamespace(get_chat=AsyncMock()), sessions)
    runtime.connection_journal = audit
    audit.record = AsyncMock(side_effect=RuntimeError("offline"))
    with pytest.raises(RecoveryStorageError):
        await runtime._attempt_primary_channel_connection("-404")
    runtime.client.get_chat.assert_not_awaited()


async def test_sanitized_identifiers_no_raw_payload(journal):
    audit, sessions = journal
    await audit.record("metadata_read", chat_id="-404", actor_id="invalid",
                       title="Channel\nhttps://max.ru/private-token", reason="raw error: token")
    async with sessions() as db:
        row = await db.scalar(select(Event))
        assert row.actor_id is None and row.reason is None
        assert row.channel_title == "Channel [ссылка]"


@pytest.mark.parametrize("screen", ["owner_connect_log", "owner_connect_log:user:101:0", "owner_connect_log:chat:-404:1"])
def test_screen_parse(screen):
    assert parse_screen(screen) is not None


@pytest.mark.parametrize("screen", ["owner_connect_log:user:-1:0", "owner_connect_log:all:5:0", "owner_connect_log:chat:abc:0"])
def test_bad_screen_parse(screen):
    assert parse_screen(screen) is None


async def test_title_search_literal_case_insensitive_and_distinct(journal):
    audit, sessions = journal
    await audit.record("metadata_read", chat_id=-404, title="Moscow FM")
    await audit.record("metadata_read", chat_id=-404, title="Moscow FM")
    await audit.record("metadata_read", chat_id=-505, title="Moscow OTHER")
    await audit.record("metadata_read", chat_id=-606, title="100% FM")
    async with sessions() as db:
        assert await search_channel_titles(db, "moscow fm") == [("-404", "Moscow FM")]
        assert await search_channel_titles(db, "%") == [("-606", "100% FM")]


async def test_missing_chat_id_has_actor_trace(journal):
    audit, sessions = journal
    runtime = MaxBotRuntime(SimpleNamespace(), sessions)
    runtime.connection_journal = audit
    await runtime.handle(MaxUpdate(update_type="bot_added", user_id="101"))
    async with sessions() as db:
        row = await db.scalar(select(Event))
        assert row.event == "missing_chat_id" and row.actor_id == "101"
        assert row.chat_id is None and row.owner_id is None


async def test_private_search_command_rejects_non_owner_and_renders_owner_history(journal, monkeypatch):
    audit, sessions = journal
    monkeypatch.setattr("app.bot.runtime.settings.maxibot_owner_user_id", "101")
    await audit.record("metadata_read", chat_id=-404, title="Moscow FM")
    client = SimpleNamespace(send_message=AsyncMock())
    runtime = MaxBotRuntime(client, sessions)
    runtime._render = AsyncMock()
    event = MaxUpdate(update_type="message_created", user_id="202",
                      message=MaxMessage("m1", "202", "Other", "/connection_log Moscow FM", recipient_id="999"))
    await runtime._message(event)
    assert "доступен только владельцу" in client.send_message.await_args.args[1]
    event.user_id = "101"
    event.message.sender_id = "101"
    await runtime._message(event)
    assert "Moscow FM" in client.send_message.await_args.args[1]
    assert client.send_message.await_args.kwargs["disable_link_preview"] is True
    event.message.text = "/connection_log chat -404"
    await runtime._message(event)
    runtime._render.assert_awaited_once_with("101", "owner_connect_log:chat:-404:0")


async def test_recheck_resolves_only_recent_exact_associations(journal):
    audit, sessions = journal
    await audit.record("bot_added", actor_id=101, chat_id=-404)
    await audit.record("bot_added", actor_id=202, chat_id=-505)
    await audit.record("manual_check_started", actor_id=101, chat_id=-606)
    await audit.record("bot_added", actor_id=101, chat_id=-707)
    await audit.record("bot_removed", actor_id=202, chat_id=-707, status="removed")
    await audit.record("bot_added_unclassified", actor_id=101, chat_id=-909)
    async with sessions() as db:
        db.add(ChannelSlugRegistry(max_channel_external_id="-909", public_slug="disconnected",
                                   disconnected_at=datetime.now(timezone.utc)))
        db.add(Event(actor_id="101", chat_id="-808", event="bot_added", status="observed",
                     created_at=datetime.now(timezone.utc)-timedelta(days=2)))
        await db.commit()
        assert await recent_recheck_candidates(db, "101") == ["-404"]
        assert await recent_recheck_candidates(db, "202") == ["-505"]
        assert await recent_recheck_candidates(db, "303") == []


async def test_recheck_button_uses_known_candidate_and_still_requires_verified_owner(journal):
    audit, sessions = journal
    await audit.record("bot_added", actor_id=101, chat_id=-404)
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "channel", "title": "Private test"}),
        get_admins=AsyncMock(return_value={"members": [
            {"user_id": 303, "is_owner": True}, {"user_id": 202, "is_admin": True}]}),
        get_me=AsyncMock(return_value={"user_id": 202}),
        send_message=AsyncMock(), answer_callback=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, sessions)
    runtime.connection_journal = audit
    runtime.repo.connect_channel_from_bot_added = AsyncMock()
    runtime._render = AsyncMock()
    await runtime._recheck_observed_channel("101")
    client.get_chat.assert_awaited_once_with("-404")
    runtime.repo.connect_channel_from_bot_added.assert_not_awaited()
    assert "Private test" not in client.send_message.await_args.args[1]
    await audit.record("bot_added", actor_id=101, chat_id=-909)
    client.get_chat.reset_mock()
    await runtime._recheck_observed_channel("101")
    client.get_chat.assert_not_awaited()
    assert "несколько" in client.send_message.await_args.args[1]


async def test_recheck_known_id_after_403_keeps_exact_callback(journal):
    audit, sessions = journal
    await audit.record("bot_added", actor_id=101, chat_id=-404)
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "channel", "title": "Test"}),
        get_admins=AsyncMock(side_effect=MaxApiError(403, "no access")),
        get_me=AsyncMock(return_value={"user_id": 202}), send_message=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, sessions)
    runtime.connection_journal = audit
    runtime.repo.connect_channel_from_bot_added = AsyncMock(return_value={"status": "created", "title": "Test"})
    runtime._render = AsyncMock()
    await runtime._recheck_observed_channel("101")
    assert client.send_message.await_args.args[2][0][0]["callback_data"] == "channel_admin_done:-404"
    runtime.repo.connect_channel_from_bot_added.assert_not_awaited()
    client.get_admins.side_effect = None
    client.get_admins.return_value = {"members": [
        {"user_id": 101, "is_owner": True}, {"user_id": 202, "is_admin": True}]}
    await runtime._recheck_observed_channel("101")
    runtime.repo.connect_channel_from_bot_added.assert_awaited_once()
    assert "подключён" in client.send_message.await_args.args[1]
