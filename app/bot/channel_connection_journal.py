"""Private durable audit trail for primary channel onboarding; no raw MAX updates."""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, exists, func, or_, select

from app.db.models import ChannelConnectionJournalEvent as Event
from app.db.models import ChannelSlugRegistry

RETENTION_DAYS = 90
PRUNE_BATCH = 1000
PAGE_SIZE = 8
CONNECT_ACTIONS = {
    "connect_channel", "add_channel", "promotion_connect", "free_trial_start", "free_trial_connect",
}
SAFE_STATUS = {
    "started", "observed", "checked", "created", "updated", "duplicate", "needs_admin",
    "rejected", "error", "removed", "cancelled", "unknown",
}


def safe_id(value, *, allow_negative=False):
    if type(value) not in (str, int):
        return None
    value = str(value)
    if not re.fullmatch(r"-?[1-9][0-9]{0,18}", value):
        return None
    number = int(value)
    if not -(2**63) <= number < 2**63 or (number < 0 and not allow_negative):
        return None
    return value


def safe_code(value, length=64):
    if isinstance(value, str) and len(value) <= length and re.fullmatch(r"[a-zA-Z0-9_]+", value):
        return value
    return None


def safe_title(value):
    if not isinstance(value, str):
        return None
    # Do not preserve URLs or control characters embedded in display names.
    value = re.sub(r"https?://\S+", "[ссылка]", value, flags=re.I)
    return " ".join(value.split())[:255] or None


class ChannelConnectionJournal:
    def __init__(self, sessions, *, clock=time.monotonic):
        self.sessions = sessions
        self.clock = clock
        self.next_prune = 0.0

    async def record(self, event, *, status="observed", actor_id=None, owner_id=None,
                     chat_id=None, title=None, reason=None, bot_is_admin=None):
        actor = safe_id(actor_id)
        owner = safe_id(owner_id)
        chat = safe_id(chat_id, allow_negative=True)
        if not (actor or owner or chat):
            return
        event = safe_code(event, 48)
        if not event or status not in SAFE_STATUS:
            raise ValueError("invalid channel journal event or status")
        async with self.sessions() as db:
            db.add(Event(
                actor_id=actor, owner_id=owner, chat_id=chat, channel_title=safe_title(title),
                event=event, status=status, reason=safe_code(reason),
                bot_is_admin=bot_is_admin if type(bot_is_admin) is bool else None,
            ))
            await db.commit()

    async def prune_due(self):
        if self.clock() < self.next_prune:
            return
        # At most one bounded batch each minute while backlog exists;
        # never delete any record younger than 90 days.
        cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
        async with self.sessions() as db:
            ids = select(Event.id).where(Event.created_at < cutoff).order_by(Event.created_at, Event.id).limit(PRUNE_BATCH)
            result = await db.execute(delete(Event).where(Event.id.in_(ids)))
            await db.commit()
            self.next_prune = self.clock() + (60 if result.rowcount >= PRUNE_BATCH else 3600)


def parse_screen(screen):
    if screen == "owner_connect_log":
        return "all", None, 0
    match = re.fullmatch(r"owner_connect_log:(all|user|chat):(-?[0-9]{1,19}):([0-9]{1,5})", screen)
    if not match:
        return None
    kind, value, page = match.groups()
    if kind == "all":
        return ("all", None, int(page)) if value == "0" else None
    value = safe_id(value, allow_negative=kind == "chat")
    return (kind, value, int(page)) if value else None


async def journal_page(db, kind, value, page):
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    query = select(Event).where(Event.created_at >= cutoff)
    if kind == "user":
        # Link only exact observed actor/verified owner associations, never
        # infer the owner from an unrelated subscriber or time coincidence.
        related = select(Event.chat_id).where(
            Event.created_at >= cutoff, Event.chat_id.is_not(None),
            or_(Event.actor_id == value, Event.owner_id == value),
        )
        query = query.where(or_(Event.actor_id == value, Event.owner_id == value, Event.chat_id.in_(related)))
    elif kind == "chat":
        query = query.where(Event.chat_id == value)
    return list((await db.scalars(query.order_by(Event.created_at.desc(), Event.id.desc())
                                  .offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1))).all())


async def recent_recheck_candidates(db, actor_id):
    """Use only recent exact observations, never title/time matching or ownership inference."""
    actor = safe_id(actor_id)
    if not actor:
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    observed = select(Event.chat_id, func.max(Event.created_at).label("observed_at")).where(
        Event.created_at >= cutoff, Event.chat_id.is_not(None),
        or_(
            (Event.actor_id == actor) & Event.event.in_(("bot_added", "bot_added_unclassified")),
            (Event.owner_id == actor) & (Event.event == "roles_checked"),
        ),
    ).group_by(Event.chat_id).subquery()
    removed = exists(select(Event.id).where(
        Event.chat_id == observed.c.chat_id, Event.created_at >= observed.c.observed_at,
        Event.event.in_(("bot_removed", "bot_removed_unclassified")),
    ))
    disconnected = exists(select(ChannelSlugRegistry.id).where(
        ChannelSlugRegistry.max_channel_external_id == observed.c.chat_id,
        ChannelSlugRegistry.disconnected_at.is_not(None),
    ))
    rows = (await db.scalars(select(observed.c.chat_id).where(
        ~removed, ~disconnected, observed.c.chat_id != actor,
    ).order_by(observed.c.observed_at.desc()).limit(2))).all()
    return [value for value in rows if safe_id(value, allow_negative=True)]


async def search_channel_titles(db, query):
    query = query.strip()[:100]
    if not query:
        return []
    # Literal substring search; user-supplied wildcard characters stay literal.
    pattern = "%" + query.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    matches = (await db.execute(
        select(Event.chat_id, func.max(Event.created_at).label("last_seen"))
        .where(Event.created_at >= cutoff, Event.chat_id.is_not(None),
               func.lower(Event.channel_title).like(pattern.lower(), escape="!"))
        .group_by(Event.chat_id).order_by(func.max(Event.created_at).desc(), Event.chat_id).limit(PAGE_SIZE)
    )).all()
    # Retrieve the latest matching title for each distinct channel.
    result = []
    for chat_id, _ in matches:
        title = await db.scalar(select(Event.channel_title).where(
            Event.chat_id == chat_id, Event.created_at >= cutoff,
            func.lower(Event.channel_title).like(pattern.lower(), escape="!"),
        ).order_by(Event.created_at.desc(), Event.id.desc()).limit(1))
        result.append((chat_id, title))
    return result


def render_journal_search(rows):
    lines = ["🔎 Поиск в журнале подключений", ""]
    keyboard = []
    for chat_id, title in rows:
        lines.append(f"{title or 'Без названия'} · {chat_id}")
        keyboard.append([{"text": f"📢 {chat_id}", "callback_data": f"owner_connect_log:chat:{chat_id}:0"}])
    if not rows:
        lines.append("Совпадений за последние 90 дней нет.")
    keyboard.append([{"text": "⬅️ Журнал", "callback_data": "owner_connect_log"}])
    return "\n".join(lines), keyboard


def render_journal_page(rows, kind, value, page):
    more = len(rows) > PAGE_SIZE
    labels = {"all": "Все попытки", "user": f"Пользователь {value}", "chat": f"Канал {value}"}
    event_labels = {
        "connect_clicked": "Открытие подключения", "recheck_clicked": "Запрос проверки",
        "manual_check_started": "Ручная проверка", "manual_check_result": "Результат ручной проверки",
        "bot_added": "Бот добавлен", "bot_added_unclassified": "Добавление: тип неизвестен",
        "bot_removed": "Бот удалён", "bot_removed_unclassified": "Удаление: тип неизвестен",
        "activity_candidate": "Обнаружен кандидат", "verification_started": "Проверка",
        "metadata_read": "Получены метаданные", "roles_checked": "Проверены права",
        "permissions_denied": "MAX отклонил запрос прав", "missing_chat_id": "Событие без ID канала",
        "verification_result": "Результат проверки", "cancel_clicked": "Отмена подключения",
    }
    status_labels = {
        "started": "начато", "observed": "зафиксировано", "checked": "проверено",
        "created": "подключён", "updated": "обновлён", "duplicate": "уже подключён",
        "needs_admin": "нужны права администратора", "rejected": "отклонено",
        "error": "ошибка", "removed": "удалён", "cancelled": "отменено", "unknown": "неизвестно",
    }
    lines = ["📋 Журнал подключений", f"{labels[kind]} · стр. {page + 1}", "Последние 90 дней · время UTC", ""]
    keyboard = []
    for row in rows[:PAGE_SIZE]:
        stamp = row.created_at.strftime("%d.%m %H:%M:%S")
        lines.append(f"{stamp} · {event_labels.get(row.event, row.event)}: {status_labels.get(row.status, row.status)}")
        if row.channel_title:
            lines.append(f"Канал: {row.channel_title[:100]}")
        if row.chat_id:
            lines.append(f"ID канала: {row.chat_id}")
        if row.actor_id:
            lines.append(f"Инициатор: {row.actor_id}")
        if row.owner_id:
            lines.append(f"Владелец (проверен): {row.owner_id}")
        if row.bot_is_admin is not None:
            lines.append(f"MAXIBOT админ: {'да' if row.bot_is_admin else 'нет'}")
        if row.reason:
            lines.append(f"Причина: {row.reason}")
        lines.append("")
        links = []
        user = row.owner_id or row.actor_id
        if user and (kind != "user" or user != value):
            links.append({"text": f"👤 {user}", "callback_data": f"owner_connect_log:user:{user}:0"})
        if row.chat_id and (kind != "chat" or row.chat_id != value):
            links.append({"text": f"📢 {row.chat_id}", "callback_data": f"owner_connect_log:chat:{row.chat_id}:0"})
        if links:
            keyboard.append(links)
    if not rows:
        lines.append("Записей нет. История начинается с выпуска журнала.")
    if kind == "all":
        lines.append("Поиск: /connection_log Название канала\nID: /connection_log user 123 или /connection_log chat -123")
    nav = []
    if page:
        nav.append({"text": "⬅️", "callback_data": f"owner_connect_log:{kind}:{value or '0'}:{page-1}"})
    if more:
        nav.append({"text": "➡️", "callback_data": f"owner_connect_log:{kind}:{value or '0'}:{page+1}"})
    if nav:
        keyboard.append(nav)
    if kind != "all":
        keyboard.append([{"text": "Все попытки", "callback_data": "owner_connect_log"}])
    keyboard.append([{"text": "🔄 Обновить", "callback_data": f"owner_connect_log:{kind}:{value or '0'}:{page}"}])
    keyboard.append([{"text": "⬅️ Администратор", "callback_data": "owner_admin"}])
    return "\n".join(lines).strip(), keyboard
