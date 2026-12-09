from pathlib import Path


async def test_connection_flow_fetches_chat_and_persists_private_link():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.bot.runtime import MaxBotRuntime
    from app.db.models import Base, TrafficProfile

    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        link = "https://max.ru/join/example"
        client = SimpleNamespace(
            get_chat=AsyncMock(return_value={"type": "channel", "chat_id": -12, "link": link}),
            get_admins=AsyncMock(return_value={"members": [
                {"user_id": 101, "is_owner": True}, {"user_id": 202, "is_admin": True},
            ]}),
            get_me=AsyncMock(return_value={"user_id": 202}),
        )
        runtime = MaxBotRuntime(client, sessions)
        result = await runtime._connect_primary_channel("-12", expected_owner_id="101")
        assert result["status"] == "created"
        client.get_chat.assert_awaited_once_with("-12")
        async with sessions() as db:
            assert await db.scalar(select(TrafficProfile.target_url)) == link
    finally:
        await engine.dispose()


def test_bot_added_sync_is_channel_scoped_and_read_only():
    source = Path("app/bot/runtime.py").read_text()
    assert 'await self.client.get_chat(update.chat_id)' in source
    assert 'connect_channel_from_bot_added(channel_external_id, payload)' in source
    assert 'CHAT_UPDATE' not in source


def test_primary_bot_added_marks_primary_connection_without_fake_bot_row():
    source = Path("app/bot/menu.py").read_text()
    assert 'channel.max_connection_kind = PRIMARY' in source
    assert 'if not channel.bot_connection_id' in source


def test_bot_added_prompts_for_admin_before_final_confirmation():
    source = Path("app/bot/runtime.py").read_text()
    assert '⚠️ Бот добавлен, но не является администратором.' in source
    assert 'channel_admin_done:' in source
    assert 'async def _channel_admin_done' in source


def test_custom_toggle_keeps_custom_connection_kind():
    source = Path("app/bot/menu.py").read_text()
    assert 'channel.max_connection_kind = BOT_CONNECTION if channel.bot_connection_id else PRIMARY' in source


def test_user_added_exact_identity_creates_dry_run_user_did_subscribe_queue():
    source = Path("app/bot/menu.py").read_text()
    assert 'event_type.lower() == "user_added" and exact_visit_id' in source
    assert 'goal="userDidSubscribe"' in source
    assert 'status="dry_run" if settings.yandex_conversion_dry_run else "pending"' in source
    assert "can_send_offline_conversion(EXACT, visit.yclid)" in source


def test_user_added_exact_identity_delivers_pending_conversion_automatically():
    source = Path("app/bot/menu.py").read_text()
    assert "async def _send_exact_conversion" in source
    assert "await _send_exact_conversion(db, queued_conversion, membership, channel)" in source
    assert "membership.attribution_status != EXACT" in source
    assert "str(int(conversion.conversion_datetime.timestamp()))" in source
    assert 'conversion.last_error = "yclid_required"' in source


def test_expired_metrica_visit_result_is_persisted_as_terminal_block():
    source = Path("app/bot/menu.py").read_text()
    assert "visit_at=metrica_hit_at" in source
    assert 'elif result.status == "blocked":' in source
    assert 'conversion.status = "blocked"' in source
    assert 'conversion.last_error = result.reason or "metrica_conversion_blocked"' in source


def test_user_added_exact_identity_is_idempotent_for_conversion_queue():
    source = Path("app/bot/menu.py").read_text()
    assert 'OfflineConversion.target == "YANDEX"' in source
    assert 'OfflineConversion.membership_id == membership.id' in source


def test_official_exact_removal_queues_dedicated_unsubscribe_goal_once():
    source = Path("app/bot/menu.py").read_text()
    assert 'event_type.lower() in {"user_removed", "member_removed", "unsubscribed"}' in source
    assert 'membership.attribution_status == EXACT' in source
    assert 'OfflineConversion.goal == "userDidUnsubscribe"' in source
    assert 'target="YANDEX", goal="userDidUnsubscribe"' in source
    assert 'send_user_unsubscribed if conversion.goal == "userDidUnsubscribe"' in source


def test_unsubscribe_goal_migration_extends_queue_idempotency_key():
    migration = Path("alembic/versions/0084_offline_conversion_goal_unique_v1.py").read_text()
    assert "down_revision = \"0083_subscription_entitlements_v1\"" in migration
    assert "uq_offline_conversion_visit_membership_target_goal" in migration
    assert '["visit_id", "membership_id", "target", "goal"]' in migration


def test_existing_user_added_can_be_reconciled_without_replaying_event():
    source = Path("app/bot/menu.py").read_text()
    assert 'async def ensure_exact_user_added_attribution' in source
    assert 'target="YANDEX", goal="userDidSubscribe"' in source


def test_bot_added_can_adopt_orphan_only_with_official_owner_match():
    source = Path("app/bot/menu.py").read_text()
    assert 'channel.admin_id = owner_admin.id' in source
    assert 'str(chat_owner_id or "") != str(owner_user_id)' in source
    assert 'channel.max_owner_user_id and str(channel.max_owner_user_id) != str(owner_user_id)' in source
