from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError

from app.bot.channel_connection_recovery import ChannelConnectionRecovery, KEY, RecoveryStorageError, RETRY_DELAYS
from app.bot.runtime import MaxBotRuntime
from app.integrations.max_client import MaxApiError, MaxUpdate


class MemoryRedis:
    def __init__(self):
        self.data = {}

    async def hget(self, name, key):
        assert name == KEY
        return self.data.get(key)

    async def hgetall(self, name):
        assert name == KEY
        return dict(self.data)

    async def hset(self, name, key, value):
        assert name == KEY
        self.data[key] = value

    async def hdel(self, name, *keys):
        assert name == KEY
        for key in keys:
            self.data.pop(key, None)


@pytest.fixture
def setup():
    now = [1000.0]
    redis = MemoryRedis()
    queue = ChannelConnectionRecovery(redis, clock=lambda: now[0])
    client = SimpleNamespace(
        get_chat=AsyncMock(return_value={"type": "channel", "title": "Test channel"}),
        get_admins=AsyncMock(side_effect=MaxApiError(403, "no access")),
        get_me=AsyncMock(return_value={"user_id": 202}),
        send_message=AsyncMock(),
    )
    runtime = MaxBotRuntime(client, None)
    runtime.channel_recovery = queue
    runtime.repo = SimpleNamespace(
        connect_channel_from_bot_added=AsyncMock(return_value={"status": "created", "title": "Test channel"}),
        queue_system_channel_connected=AsyncMock(return_value="queued"),
        mark_max_channel_removed=AsyncMock(),
    )
    runtime._render = AsyncMock()
    return now, redis, queue, client, runtime


async def test_subscriber_without_owner_then_admin_after_worker_restart(setup):
    now, redis, queue, client, runtime = setup
    async def denied(chat_id):
        assert (await queue._get(chat_id))["status"] == "pending"
        raise MaxApiError(403, "no access")
    client.get_admins.side_effect = denied
    event = MaxUpdate(update_type="bot_added", chat_id="-404", raw={"is_channel": True})
    await runtime.handle(event)
    runtime.repo.connect_channel_from_bot_added.assert_not_awaited()
    client.send_message.assert_not_awaited()
    assert (await queue._get("-404"))["reason"] == "max_api_403"
    assert await queue.due() is None

    # The original event is not replayed; only admin permissions become valid.
    now[0] += RETRY_DELAYS[0]
    client.get_admins.side_effect = None
    client.get_admins.return_value = {"members": [
        {"user_id": 101, "is_owner": True},
        {"user_id": 202, "is_admin": True},
    ]}
    restarted = MaxBotRuntime(client, None)
    restarted.channel_recovery = ChannelConnectionRecovery(redis, clock=lambda: now[0])
    restarted.repo = runtime.repo
    restarted._render = AsyncMock()
    await restarted._retry_pending_channel_connection()
    args = restarted.repo.connect_channel_from_bot_added.await_args.args
    assert args[0] == "-404" and args[1]["owner_user_id"] == "101"
    assert (await queue._get("-404"))["status"] == "connected"
    assert await queue.due() is None
    restarted.repo.queue_system_channel_connected.assert_awaited_once_with("101")


async def test_removal_cancels_retry(setup):
    now, _, queue, client, runtime = setup
    await runtime.handle(MaxUpdate(update_type="bot_added", chat_id="-404", raw={"is_channel": True}))
    await runtime.handle(MaxUpdate(update_type="bot_removed", chat_id="-404", raw={"is_channel": True}))
    now[0] += 3600
    await runtime._retry_pending_channel_connection()
    assert (await queue._get("-404"))["status"] == "removed"
    runtime.repo.connect_channel_from_bot_added.assert_not_awaited()
    assert client.get_admins.await_count == 1


async def test_retry_budget_and_duplicate_event(setup):
    now, _, queue, _, _ = setup
    await queue.remember("-404")
    for index, delay in enumerate(RETRY_DELAYS, 1):
        await queue.record_result("-404", {"status": "error", "reason": "max_api_403"})
        await queue.remember("-404")
        assert (await queue._get("-404"))["attempts"] == index
        now[0] += delay
        assert await queue.due() == "-404"
    await queue.record_result("-404", {"status": "error", "reason": "max_api_403"})
    assert (await queue._get("-404"))["status"] == "exhausted"
    assert await queue.due() is None


async def test_storage_failure_prevents_initial_verification(setup):
    _, redis, _, client, runtime = setup
    redis.hset = AsyncMock(side_effect=ConnectionError("offline"))
    with pytest.raises(RecoveryStorageError):
        await runtime.handle(MaxUpdate(update_type="bot_added", chat_id="-404", raw={"is_channel": True}))
    client.get_chat.assert_not_awaited()


async def test_retry_never_registers_ambiguous_owner(setup):
    now, _, queue, client, runtime = setup
    await runtime.handle(MaxUpdate(update_type="bot_added", chat_id="-404", raw={"is_channel": True}))
    now[0] += RETRY_DELAYS[0]
    client.get_admins.side_effect = None
    client.get_admins.return_value = {"members": [
        {"user_id": 101, "is_owner": True}, {"user_id": 303, "is_owner": True},
        {"user_id": 202, "is_admin": True},
    ]}
    await runtime._retry_pending_channel_connection()
    runtime.repo.connect_channel_from_bot_added.assert_not_awaited()
    assert (await queue._get("-404"))["status"] == "pending"


async def test_polling_does_not_advance_marker_when_recovery_storage_fails(setup, monkeypatch):
    _, redis, _, client, runtime = setup
    event = MaxUpdate(update_type="bot_added", chat_id="-404", raw={"is_channel": True})
    runtime._load_primary_marker = AsyncMock(return_value=7)
    runtime._store_primary_marker = AsyncMock()
    runtime._daily_report_loop = AsyncMock()
    runtime._ads_ai_event_loop = AsyncMock()
    runtime._poll_custom_bots = AsyncMock()
    client.updates = AsyncMock(return_value=([event], 8))

    async def fail_store(*args, **kwargs):
        runtime._stop.set()
        raise ConnectionError("offline")

    redis.hset = fail_store
    heartbeat = AsyncMock()
    monkeypatch.setattr("app.bot.runtime.write_heartbeat", heartbeat)
    # The outer polling loop handles the failure without committing the cursor.
    await runtime.run_forever()
    runtime._store_primary_marker.assert_not_awaited()
    client.get_chat.assert_not_awaited()
    heartbeat.assert_not_called()
    assert runtime.marker == 7
    await runtime.stop()


async def test_transient_403_notifies_observed_initiator_without_claiming_ownership(setup):
    _, _, queue, client, runtime = setup
    event = MaxUpdate(update_type="bot_added", chat_id="-404", user_id="101", raw={"is_channel": True})
    await runtime.handle(event)
    recipient, text, buttons = client.send_message.await_args.args
    assert recipient == "101" and "пока не подтвердил" in text
    assert "Test channel" not in text
    assert buttons[0][0]["callback_data"] == "channel_recheck"
    assert (await queue._get("-404"))["status"] == "pending"
    runtime.repo.connect_channel_from_bot_added.assert_not_awaited()
