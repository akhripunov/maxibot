"""Daily channel report calculations and rendering; automatic delivery is disabled."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.db.models import TrafficEvent, TrafficMembership
from app.db.models import TrafficVisit
from app.traffic.attribution import EXACT


MOSCOW = ZoneInfo("Europe/Moscow")
DAILY_SEND_TIME = time(hour=8, minute=30)
REMOVAL_EVENTS = ("user_removed", "member_removed", "unsubscribed")


def report_date_due(now: datetime) -> date | None:
    """Return the prior Moscow day when its 08:30 report is due."""
    local = now.astimezone(MOSCOW)
    if local.timetz().replace(tzinfo=None) < DAILY_SEND_TIME:
        return None
    return local.date() - timedelta(days=1)


def channel_existed_on_report_day(connected_at: datetime | None, report_day: date) -> bool:
    """Do not send a historical daily report immediately after connection."""
    if connected_at is None:
        return True
    if connected_at.tzinfo is None:
        connected_at = connected_at.replace(tzinfo=timezone.utc)
    return connected_at.astimezone(MOSCOW).date() <= report_day


def chat_subscriber_count(payload: dict | None) -> int | None:
    """Read only a documented/observed aggregate count, never infer one."""
    if not isinstance(payload, dict):
        return None
    candidates = (payload, payload.get("chat"), payload.get("result"))
    for item in candidates:
        if not isinstance(item, dict):
            continue
        for key in ("participants_count", "members_count", "subscribers_count"):
            value = item.get(key)
            if isinstance(value, int) and value >= 0:
                return value
    return None


def render_daily_report(title: str, subscriber_count: int | None, subscriber_delta: int | None,
                        subscribed: int, unsubscribed: int, invite_link_unsubscribed: int,
                        confirmed_paid: int = 0, source_unconfirmed: int | None = None,
                        confirmed_unsubscribed: int = 0) -> str:
    count = str(subscriber_count) if subscriber_count is not None else "—"
    delta = f"{subscriber_delta:+d}" if subscriber_delta is not None else "—"
    undetermined = max(0, unsubscribed - invite_link_unsubscribed)
    undetermined_unsubscribed = max(0, undetermined - confirmed_unsubscribed)
    source_unconfirmed = subscribed - confirmed_paid if source_unconfirmed is None else source_unconfirmed
    return (
        f"⚡️ Дэйли: {title}\n"
        f"Подписчиков сейчас: {count}\n"
        f"Изменение за прошлый день: {delta}\n\n"
        f"✅ Подписалось: +{subscribed}\n"
        f"   ├─ подтверждено из рекламы: +{confirmed_paid}\n"
        f"   └─ источник не подтверждён: +{source_unconfirmed}\n\n"
        f"⛔️ Отписалось: -{unsubscribed}\n"
        f"   ├─ подтверждено из рекламы: -{confirmed_unsubscribed}\n"
        f"   └─ источник не подтверждён: -{undetermined_unsubscribed}"
    )


async def _day_counts(db, channel_id: str, report_day: date) -> tuple[int, int, int, int, int]:
    start = datetime.combine(report_day, time.min, tzinfo=MOSCOW).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    subscribed = int(await db.scalar(select(func.count(func.distinct(TrafficEvent.max_user_id))).where(
        TrafficEvent.channel_id == channel_id,
        TrafficEvent.event_type == "user_added",
        TrafficEvent.max_user_id.is_not(None),
        TrafficEvent.event_time >= start,
        TrafficEvent.event_time < end,
    )) or 0)
    exact = int(await db.scalar(
        select(func.count(func.distinct(TrafficEvent.max_user_id)))
        .select_from(TrafficEvent)
        .join(
            TrafficMembership,
            (TrafficMembership.channel_id == TrafficEvent.channel_id)
            & (TrafficMembership.max_user_id == TrafficEvent.max_user_id),
        )
        .join(TrafficVisit, TrafficVisit.id == TrafficMembership.attributed_visit_id)
        .where(
            TrafficEvent.channel_id == channel_id,
            TrafficEvent.event_type == "user_added",
            TrafficEvent.max_user_id.is_not(None),
            TrafficEvent.event_time >= start,
            TrafficEvent.event_time < end,
            TrafficMembership.attribution_status == EXACT,
            TrafficVisit.yclid.is_not(None),
            TrafficVisit.yclid != "",
        )
    ) or 0)
    # A confirmed MAX subscription without exact Yandex identity evidence is
    # still a real subscription, but its source remains unconfirmed.
    source_unconfirmed = max(0, subscribed - exact)
    unsubscribed = int(await db.scalar(select(func.count(func.distinct(TrafficEvent.max_user_id))).where(
        TrafficEvent.channel_id == channel_id,
        TrafficEvent.event_type.in_(REMOVAL_EVENTS),
        TrafficEvent.max_user_id.is_not(None),
        TrafficEvent.event_time >= start,
        TrafficEvent.event_time < end,
    )) or 0)
    confirmed_unsubscribed = int(await db.scalar(
        select(func.count(func.distinct(TrafficEvent.max_user_id)))
        .select_from(TrafficEvent)
        .join(
            TrafficMembership,
            (TrafficMembership.channel_id == TrafficEvent.channel_id)
            & (TrafficMembership.max_user_id == TrafficEvent.max_user_id),
        )
        .join(TrafficVisit, TrafficVisit.id == TrafficMembership.attributed_visit_id)
        .where(
            TrafficEvent.channel_id == channel_id,
            TrafficEvent.event_type.in_(REMOVAL_EVENTS),
            TrafficEvent.max_user_id.is_not(None),
            TrafficEvent.event_time >= start,
            TrafficEvent.event_time < end,
            TrafficMembership.attribution_status == EXACT,
            TrafficVisit.yclid.is_not(None),
            TrafficVisit.yclid != "",
        )
    ) or 0)
    return subscribed, exact, source_unconfirmed, unsubscribed, confirmed_unsubscribed


async def send_due_daily_reports(client, session_factory, now: datetime | None = None) -> int:
    """Legacy entry point. Automatic MAX delivery is prohibited by API terms 1.5.

    Do not inspect settings or pending deliveries: even a retry after a restart
    must never send a report. Report rendering and statistics remain available.
    """
    return 0
