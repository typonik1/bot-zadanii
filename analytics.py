"""Аналитика: учёт активности пользователей и расчёт статистики.

Ключевые определения (их нельзя путать):
  * **Новый пользователь** — тот, кто впервые появился в боте в этот день.
    Считается по ``users.first_seen_date``.
  * **Активный пользователь** — уникальный пользователь, совершивший в этот
    день хотя бы одно действие. Считается как COUNT(*) строк за дату в
    ``user_daily_activity`` (PK гарантирует уникальность пользователя в сутках).
  * **Взаимодействия** — общее число действий за день, SUM(interactions).

Один человек, нажавший 20 кнопок за день, даёт +1 активного и +20 взаимодействий.

Все «сутки» — по часовому поясу приложения (config.APP_TZ), а не по UTC.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence

import config
from database import Database, get_db

logger = logging.getLogger(__name__)


class EventType:
    """Типы отслеживаемых событий."""

    START = "start"
    MESSAGE = "message"
    CALLBACK = "callback"
    PHOTO = "photo"
    OTHER = "other"

    ALL = (START, MESSAGE, CALLBACK, PHOTO, OTHER)


# ========= UPSERT-запросы =========

_UPSERT_USER = """
INSERT INTO users(
    user_id, username, first_name, last_name,
    first_seen_at, first_seen_date, last_seen_at, last_activity_date,
    interactions_count, is_active, is_legacy
)
VALUES(?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 0)
ON CONFLICT(user_id) DO UPDATE SET
    username           = excluded.username,
    first_name         = excluded.first_name,
    last_name          = excluded.last_name,
    last_seen_at       = excluded.last_seen_at,
    last_activity_date = excluded.last_activity_date,
    interactions_count = users.interactions_count + 1
"""
# ВАЖНО: first_seen_at / first_seen_date в DO UPDATE не трогаются.
# У legacy-пользователей они остаются NULL — импортированные не попадут
# в «Новые сегодня», хотя и будут корректно считаться активными.

_UPSERT_DAILY = """
INSERT INTO user_daily_activity(local_date, user_id, interactions, first_at, last_at)
VALUES(?, ?, 1, ?, ?)
ON CONFLICT(local_date, user_id) DO UPDATE SET
    interactions = user_daily_activity.interactions + 1,
    last_at      = excluded.last_at
"""

_UPSERT_EVENT = """
INSERT INTO daily_event_counters(local_date, event_type, count)
VALUES(?, ?, 1)
ON CONFLICT(local_date, event_type) DO UPDATE SET
    count = daily_event_counters.count + 1
"""

_TOUCH_START = """
UPDATE users
   SET first_start_at = COALESCE(first_start_at, ?),
       last_start_at  = ?,
       is_active      = 1,
       blocked_at     = NULL
 WHERE user_id = ?
"""


@dataclass(slots=True)
class UserProfile:
    """Данные пользователя, приходящие из апдейта Telegram."""

    user_id: int
    username: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None

    @classmethod
    def from_telegram(cls, user: Any) -> "UserProfile":
        username = getattr(user, "username", None)
        return cls(
            user_id=int(user.id),
            username=username.lstrip("@") if isinstance(username, str) and username else None,
            first_name=getattr(user, "first_name", None) or None,
            last_name=getattr(user, "last_name", None) or None,
        )


async def track_event(
    profile: UserProfile,
    event_type: str = EventType.OTHER,
    *,
    db: Optional[Database] = None,
) -> None:
    """Зафиксировать одно взаимодействие пользователя.

    Все записи выполняются одной транзакцией, поэтому счётчики пользователя,
    суточной активности и типов событий не могут разойтись.
    """
    database = db or get_db()
    if not database.is_connected:
        logger.debug("БД не подключена — событие %s пропущено", event_type)
        return

    if event_type not in EventType.ALL:
        event_type = EventType.OTHER

    now = config.now_utc()
    ts = int(now.timestamp())
    today = config.local_date_str(now)

    statements: List[tuple[str, Sequence[Any]]] = [
        (
            _UPSERT_USER,
            (
                profile.user_id,
                profile.username,
                profile.first_name,
                profile.last_name,
                ts,
                today,
                ts,
                today,
            ),
        ),
        (_UPSERT_DAILY, (today, profile.user_id, ts, ts)),
        (_UPSERT_EVENT, (today, event_type, )),
    ]

    if event_type == EventType.START:
        statements.append((_TOUCH_START, (ts, ts, profile.user_id)))

    try:
        await database.execute_batch(statements)
    except Exception:
        # Учёт статистики не должен рвать обработку апдейта пользователя.
        logger.exception("Не удалось записать событие %s для %s", event_type, profile.user_id)


async def mark_inactive(
    user_id: int,
    *,
    reason: str = "blocked",
    db: Optional[Database] = None,
) -> None:
    """Пометить пользователя недоступным для рассылки."""
    database = db or get_db()
    if not database.is_connected:
        return
    try:
        await database.execute(
            "UPDATE users SET is_active = 0, blocked_at = ? WHERE user_id = ?",
            (config.utc_timestamp(), user_id),
        )
        logger.debug("Пользователь %s помечен неактивным (%s)", user_id, reason)
    except Exception:
        logger.exception("Не удалось пометить пользователя %s неактивным", user_id)


async def mark_active(user_id: int, *, db: Optional[Database] = None) -> None:
    """Вернуть пользователя в активную базу (например, после нового /start)."""
    database = db or get_db()
    if not database.is_connected:
        return
    try:
        await database.execute(
            "UPDATE users SET is_active = 1, blocked_at = NULL WHERE user_id = ?",
            (user_id,),
        )
    except Exception:
        logger.exception("Не удалось активировать пользователя %s", user_id)


async def get_active_user_ids(*, db: Optional[Database] = None) -> List[int]:
    """Список user_id, доступных для рассылки."""
    database = db or get_db()
    rows = await database.fetch_all(
        "SELECT user_id FROM users WHERE is_active = 1 ORDER BY user_id"
    )
    return [int(row["user_id"]) for row in rows]


async def get_user(user_id: int, *, db: Optional[Database] = None) -> Optional[Dict[str, Any]]:
    database = db or get_db()
    row = await database.fetch_one("SELECT * FROM users WHERE user_id = ?", (user_id,))
    return dict(row) if row else None


async def find_user_ids_by_usernames(
    usernames: Sequence[str],
    *,
    db: Optional[Database] = None,
) -> Dict[str, int]:
    """username (без '@', регистронезависимо) -> user_id.

    Заменяет старый перебор всего users.json при поиске чатов админов.
    """
    cleaned = [u.strip().lstrip("@").lower() for u in usernames if u and u.strip()]
    if not cleaned:
        return {}

    database = db or get_db()
    placeholders = ",".join("?" for _ in cleaned)
    rows = await database.fetch_all(
        f"SELECT user_id, username FROM users "
        f"WHERE username IS NOT NULL AND LOWER(username) IN ({placeholders})",
        cleaned,
    )
    return {str(row["username"]).lower(): int(row["user_id"]) for row in rows}


# ========= СТАТИСТИКА =========


@dataclass(slots=True)
class PeriodMetric:
    """Один показатель по стандартным окнам времени."""

    today: int = 0
    yesterday: int = 0
    last_7d: int = 0
    last_30d: int = 0


@dataclass(slots=True)
class BotStats:
    """Полный снимок статистики бота."""

    total_users: int = 0
    legacy_users: int = 0
    new_users: PeriodMetric = field(default_factory=PeriodMetric)
    active_users: PeriodMetric = field(default_factory=PeriodMetric)
    interactions: PeriodMetric = field(default_factory=PeriodMetric)
    reachable: int = 0
    blocked: int = 0
    requests: Dict[str, int] = field(default_factory=dict)
    event_breakdown: Dict[str, int] = field(default_factory=dict)
    generated_at_local: str = ""


def _date_windows() -> Dict[str, str]:
    """Границы окон в локальных датах.

    «За 7 дней» — последние 7 суток включая сегодня (сегодня-6 … сегодня).
    """
    today_local = config.now_local().date()
    return {
        "today": today_local.isoformat(),
        "yesterday": (today_local - timedelta(days=1)).isoformat(),
        "start_7d": (today_local - timedelta(days=6)).isoformat(),
        "start_30d": (today_local - timedelta(days=29)).isoformat(),
    }


async def collect_stats(
    *,
    db: Optional[Database] = None,
    requests_counts: Optional[Dict[str, int]] = None,
) -> BotStats:
    """Посчитать всю статистику из реальных данных БД.

    Ничего не кэшируется и не хранится «однажды посчитанным» — каждый вызов
    читает актуальное состояние, поэтому кнопка «Обновить» работает без
    перезапуска бота.
    """
    database = db or get_db()
    w = _date_windows()
    stats = BotStats(generated_at_local=config.now_local().strftime("%d.%m.%Y %H:%M"))

    stats.total_users = int(await database.fetch_value("SELECT COUNT(*) FROM users"))
    stats.legacy_users = int(
        await database.fetch_value("SELECT COUNT(*) FROM users WHERE is_legacy = 1")
    )

    # --- Новые пользователи (по дате первого появления) ---
    stats.new_users = PeriodMetric(
        today=int(
            await database.fetch_value(
                "SELECT COUNT(*) FROM users WHERE first_seen_date = ?", (w["today"],)
            )
        ),
        yesterday=int(
            await database.fetch_value(
                "SELECT COUNT(*) FROM users WHERE first_seen_date = ?", (w["yesterday"],)
            )
        ),
        last_7d=int(
            await database.fetch_value(
                "SELECT COUNT(*) FROM users WHERE first_seen_date >= ?", (w["start_7d"],)
            )
        ),
        last_30d=int(
            await database.fetch_value(
                "SELECT COUNT(*) FROM users WHERE first_seen_date >= ?", (w["start_30d"],)
            )
        ),
    )

    # --- Активные пользователи (уникальные за период) ---
    stats.active_users = PeriodMetric(
        today=int(
            await database.fetch_value(
                "SELECT COUNT(*) FROM user_daily_activity WHERE local_date = ?", (w["today"],)
            )
        ),
        yesterday=int(
            await database.fetch_value(
                "SELECT COUNT(*) FROM user_daily_activity WHERE local_date = ?", (w["yesterday"],)
            )
        ),
        last_7d=int(
            await database.fetch_value(
                "SELECT COUNT(DISTINCT user_id) FROM user_daily_activity WHERE local_date >= ?",
                (w["start_7d"],),
            )
        ),
        last_30d=int(
            await database.fetch_value(
                "SELECT COUNT(DISTINCT user_id) FROM user_daily_activity WHERE local_date >= ?",
                (w["start_30d"],),
            )
        ),
    )

    # --- Взаимодействия (все действия) ---
    stats.interactions = PeriodMetric(
        today=int(
            await database.fetch_value(
                "SELECT COALESCE(SUM(interactions), 0) FROM user_daily_activity "
                "WHERE local_date = ?",
                (w["today"],),
            )
        ),
        yesterday=int(
            await database.fetch_value(
                "SELECT COALESCE(SUM(interactions), 0) FROM user_daily_activity "
                "WHERE local_date = ?",
                (w["yesterday"],),
            )
        ),
        last_7d=int(
            await database.fetch_value(
                "SELECT COALESCE(SUM(interactions), 0) FROM user_daily_activity "
                "WHERE local_date >= ?",
                (w["start_7d"],),
            )
        ),
        last_30d=int(
            await database.fetch_value(
                "SELECT COALESCE(SUM(interactions), 0) FROM user_daily_activity "
                "WHERE local_date >= ?",
                (w["start_30d"],),
            )
        ),
    )

    # --- Рассылочная база ---
    stats.reachable = int(
        await database.fetch_value("SELECT COUNT(*) FROM users WHERE is_active = 1")
    )
    stats.blocked = int(
        await database.fetch_value("SELECT COUNT(*) FROM users WHERE is_active = 0")
    )

    # --- Разбивка по типам событий за сегодня ---
    rows = await database.fetch_all(
        "SELECT event_type, count FROM daily_event_counters WHERE local_date = ?",
        (w["today"],),
    )
    stats.event_breakdown = {str(r["event_type"]): int(r["count"]) for r in rows}

    stats.requests = dict(requests_counts or {})
    return stats


async def get_daily_series(
    days: int = 14,
    *,
    db: Optional[Database] = None,
) -> List[Dict[str, Any]]:
    """Разбивка по дням: дата, активные, взаимодействия, новые.

    Полезно для наглядного графика/таблицы в админке.
    """
    database = db or get_db()
    today_local = config.now_local().date()
    start = (today_local - timedelta(days=max(days, 1) - 1)).isoformat()

    activity_rows = await database.fetch_all(
        "SELECT local_date, COUNT(*) AS active, COALESCE(SUM(interactions), 0) AS inter "
        "FROM user_daily_activity WHERE local_date >= ? GROUP BY local_date",
        (start,),
    )
    new_rows = await database.fetch_all(
        "SELECT first_seen_date AS d, COUNT(*) AS cnt FROM users "
        "WHERE first_seen_date >= ? GROUP BY first_seen_date",
        (start,),
    )

    activity = {str(r["local_date"]): (int(r["active"]), int(r["inter"])) for r in activity_rows}
    new_by_date = {str(r["d"]): int(r["cnt"]) for r in new_rows}

    series: List[Dict[str, Any]] = []
    for offset in range(max(days, 1) - 1, -1, -1):
        day = (today_local - timedelta(days=offset)).isoformat()
        active, inter = activity.get(day, (0, 0))
        series.append(
            {
                "date": day,
                "active": active,
                "interactions": inter,
                "new": new_by_date.get(day, 0),
            }
        )
    return series
