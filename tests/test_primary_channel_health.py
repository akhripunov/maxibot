import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot import channel_health
from app.bot.menu import MenuRepository
from app.db.models import Admin, Base, Channel, TrafficProfile
from app.integrations.max_client import MaxApiError


@pytest.mark.parametrize("paused", [True, False])
async def test_health_cycle_updates_link_and_preserves_receiving_preference(monkeypatch, paused):
    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessions() as db:
        admin = Admin(external_id="101")
        db.add(admin)
        await db.flush()
        channel = Channel(external_id="-12", admin_id=admin.id, title="Example",
                          max_owner_user_id="101", public_slug="example", accepting=not paused)
        db.add(channel)
        await db.flush()
        db.add(TrafficProfile(channel_id=channel.id, target_url="https://max.ru/old"))
        await db.commit()
    admins = {"members": [{"user_id": 101, "is_owner": True}, {"user_id": 202, "is_admin": True}]}
    client = SimpleNamespace(
        get_me=AsyncMock(return_value={"user_id": 202}),
        get_chat=AsyncMock(return_value={"chat_id": -12, "type": "channel", "link": "https://max.ru/new"}),
        get_admins=AsyncMock(return_value=admins),
    )

    async def one_record(delay):
        if delay != 2:
            raise asyncio.CancelledError

    async def check(expected_link, accepting, reason):
        with pytest.raises(asyncio.CancelledError):
            await channel_health.reconcile_channels(client, sessions)
        async with sessions() as db:
            row = await db.get(Channel, channel.id)
            assert row.accepting is accepting
            assert row.max_owner_user_id == "101" and row.admin_id == admin.id
            assert channel_health.metadata(row).get("connection_problem") == reason
            assert await db.scalar(select(TrafficProfile.target_url)) == expected_link

    with monkeypatch.context() as patch:
        patch.setattr(channel_health, "asyncio", SimpleNamespace(sleep=one_record))
        await check("https://max.ru/new", not paused, None)
        client.get_admins.side_effect = MaxApiError(403, "")
        await check(None, False, "max_403")
        client.get_admins.side_effect = None
        admins["members"][0]["user_id"] = 303
        await check(None, False, "owner_changed")
        admins["members"][0]["user_id"] = 101
        await check("https://max.ru/new", not paused, None)
        client.get_chat.side_effect = MaxApiError(404, "")
        await check(None, False, "max_404")
        await MenuRepository(sessions).set_receiving(channel.id, False)
        client.get_chat.side_effect = None
        await check("https://max.ru/new", False, None)
    await engine.dispose()
