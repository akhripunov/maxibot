from datetime import datetime, timezone

import pytest

from app.daily_reports import chat_subscriber_count, channel_existed_on_report_day, render_daily_report, report_date_due


def test_daily_report_is_due_at_0830_moscow_for_the_prior_day():
    assert report_date_due(datetime(2026, 8, 20, 5, 29, tzinfo=timezone.utc)) is None
    assert str(report_date_due(datetime(2026, 8, 20, 5, 30, tzinfo=timezone.utc))) == "2026-08-19"


def test_new_channel_is_not_reported_until_the_following_day():
    report_day = datetime(2026, 8, 19, tzinfo=timezone.utc).date()
    connected_today = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)
    connected_yesterday = datetime(2026, 8, 19, 8, 0, tzinfo=timezone.utc)
    assert not channel_existed_on_report_day(connected_today, report_day)
    assert channel_existed_on_report_day(connected_yesterday, report_day)


def test_daily_report_reads_only_an_explicit_member_count():
    assert chat_subscriber_count({"chat": {"participants_count": 1837}}) == 1837
    assert chat_subscriber_count({"result": {"members_count": 9}}) == 9
    assert chat_subscriber_count({"title": "no count"}) is None


def test_daily_report_keeps_unknown_unsubscribe_source_fail_closed():
    text = render_daily_report("Твой Петербург", 1837, -1, 0, 1, 0, 0, 0)
    assert text == (
        "⚡️ Дэйли: Твой Петербург\n"
        "Подписчиков сейчас: 1837\n"
        "Изменение за прошлый день: -1\n\n"
        "✅ Подписалось: +0\n"
        "   ├─ подтверждено из рекламы: +0\n"
        "   └─ источник не подтверждён: +0\n\n"
        "⛔️ Отписалось: -1\n"
        "   ├─ подтверждено из рекламы: -0\n"
        "   └─ источник не подтверждён: -1"
        ""
    )


def test_daily_report_does_not_call_unattributed_members_organic():
    text = render_daily_report("Москва 365", 38, 1, 3, 0, 0, 1, 2)
    assert "подтверждено из рекламы: +1" in text
    assert "источник не подтверждён: +2" in text
    assert "органически" not in text


def test_daily_report_classifies_confirmed_ad_unsubscribes_separately():
    text = render_daily_report("Москва 365", 41, 2, 4, 2, 0, 0, 4, 1)
    assert "Отписалось: -2" in text
    assert "подтверждено из рекламы: -1" in text
    assert "источник не подтверждён: -1" in text


async def test_daily_report_delivery_is_disabled_even_at_scheduled_time():
    from datetime import datetime
    from unittest.mock import AsyncMock, Mock
    from zoneinfo import ZoneInfo
    from app.daily_reports import send_due_daily_reports

    client = Mock()
    client.send_message = AsyncMock()
    client.get_chat = AsyncMock()
    sessions = Mock(side_effect=AssertionError("Delivery must not read enabled, pending or failed reports"))
    now = datetime(2026, 11, 30, 8, 30, tzinfo=ZoneInfo("Europe/Moscow"))
    assert await send_due_daily_reports(client, sessions, now) == 0
    assert await send_due_daily_reports(client, sessions, now) == 0
    sessions.assert_not_called()
    client.send_message.assert_not_awaited()
    client.get_chat.assert_not_awaited()


async def test_old_daily_report_buttons_do_not_change_settings():
    from unittest.mock import AsyncMock, Mock
    from app.bot.runtime import MaxBotRuntime
    from app.integrations.max_client import MaxUpdate

    client = Mock(answer_callback=AsyncMock(), send_message=AsyncMock())
    runtime = MaxBotRuntime(client, Mock())
    runtime.repo.channel_owned = AsyncMock(return_value=True)
    runtime.repo.service_message_id = AsyncMock(return_value=None)
    runtime._render = AsyncMock()
    for action in ("on", "off"):
        await runtime._callback(MaxUpdate("message_callback", user_id="owner", callback_id=f"cb-{action}",
                                          button_payload=f"daily_reports:channel:{action}"))
    assert not hasattr(runtime.repo, "set_daily_reports")
    assert runtime._render.await_count == 2
    client.send_message.assert_not_awaited()


async def test_worker_restart_never_sends_daily_reports(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from app.bot.runtime import MaxBotRuntime

    monkeypatch.setattr("app.security_tokens.validate_crypto_settings", lambda: None)
    for _ in range(2):
        client = Mock(updates=AsyncMock(side_effect=asyncio.CancelledError), send_message=AsyncMock())
        runtime = MaxBotRuntime(client, Mock())
        runtime._load_primary_marker = AsyncMock(return_value=None)
        runtime._retry_pending_channel_connection = AsyncMock()
        runtime._ads_ai_event_loop = AsyncMock()
        runtime.connection_journal = Mock(prune_due=AsyncMock())
        with pytest.raises(asyncio.CancelledError):
            await runtime.run_forever()
        await asyncio.sleep(0)
        await runtime.stop()
        client.send_message.assert_not_awaited()
        runtime.connection_journal.prune_due.assert_awaited_once()


def test_daily_report_counts_unique_members_and_exact_yclid_attribution():
    from pathlib import Path

    source = (Path(__file__).parents[1] / "app" / "daily_reports.py").read_text()
    assert "func.count(func.distinct(TrafficEvent.max_user_id))" in source
    assert "TrafficMembership.source_event_id == TrafficEvent.id" not in source
    assert "TrafficVisit.yclid.is_not(None)" in source
