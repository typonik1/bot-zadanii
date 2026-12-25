"""Конфигурация бота.

Все секреты берутся из переменных окружения или файла .env рядом с ботом.
Токен НИКОГДА не хранится в коде.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Set

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
ENV_FILE = ROOT_DIR / ".env"

# Файл базы данных для пользователей / активности / рассылок
DB_FILE = DATA_DIR / "bot.db"

# Старое JSON-хранилище пользователей (источник для одноразовой миграции)
LEGACY_USERS_FILE = DATA_DIR / "users.json"


def _load_env_file(path: Path) -> None:
    """Минимальный парсер .env без внешних зависимостей.

    Существующие переменные окружения имеют приоритет над файлом.
    """
    if not path.exists():
        return
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("Не удалось прочитать %s: %s", path, exc)
        return

    for line_no, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            logger.warning("%s:%d — строка без '=', пропущена", path.name, line_no)
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # Снимаем парные кавычки
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


_load_env_file(ENV_FILE)


class ConfigError(RuntimeError):
    """Ошибка конфигурации, при которой бот не может стартовать."""


def _get_env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _get_int_env(name: str, default: int) -> int:
    raw = _get_env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("%s=%r не является целым числом, использую %s", name, raw, default)
        return default


def _get_float_env(name: str, default: float) -> float:
    raw = _get_env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r не является числом, использую %s", name, raw, default)
        return default


def get_bot_token() -> str:
    """Токен бота из окружения. Бросает ConfigError, если не задан."""
    token = _get_env("BOT_TOKEN")
    if not token:
        raise ConfigError(
            "Переменная окружения BOT_TOKEN не задана.\n"
            "Создайте файл .env рядом с bot.py и укажите:\n"
            "    BOT_TOKEN=123456:ABC-DEF...\n"
            "Либо экспортируйте BOT_TOKEN в окружение перед запуском."
        )
    if ":" not in token:
        raise ConfigError("BOT_TOKEN выглядит некорректно (ожидается формат '<id>:<hash>').")
    return token


# ========= ЧАСОВОЙ ПОЯС =========
# Все "сутки" в статистике считаются по этому поясу, а не по UTC.
TIMEZONE_NAME = _get_env("BOT_TIMEZONE", "Europe/Moscow")
_FALLBACK_TZ_OFFSET_HOURS = _get_int_env("BOT_TZ_OFFSET_HOURS", 3)


def _resolve_timezone(name: str, fallback_offset_hours: int) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception as exc:  # noqa: BLE001 - нужен любой сбой резолва пояса
        logger.warning(
            "Часовой пояс %r недоступен (%s). Использую фиксированное смещение UTC%+d. "
            "Установите пакет tzdata для корректной работы переходов на летнее время.",
            name,
            exc,
            fallback_offset_hours,
        )
        return timezone(timedelta(hours=fallback_offset_hours))


APP_TZ: tzinfo = _resolve_timezone(TIMEZONE_NAME, _FALLBACK_TZ_OFFSET_HOURS)


def now_utc() -> datetime:
    """Текущее время в UTC (aware)."""
    return datetime.now(timezone.utc)


def now_local() -> datetime:
    """Текущее время в часовом поясе приложения (aware)."""
    return datetime.now(APP_TZ)


def to_local(dt: datetime) -> datetime:
    """Перевести любой datetime в локальный пояс приложения.

    Наивный datetime трактуется как UTC — так хранятся все метки в БД.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(APP_TZ)


def local_date_str(dt: datetime | None = None) -> str:
    """Локальная дата в формате YYYY-MM-DD."""
    return to_local(dt or now_utc()).strftime("%Y-%m-%d")


def utc_timestamp(dt: datetime | None = None) -> int:
    """Unix-время в секундах (UTC)."""
    return int((dt or now_utc()).timestamp())


# ========= АДМИНЫ =========
# Совместимость со старым кодом: username-ы остаются рабочими.
_DEFAULT_ADMIN_USERNAMES: Set[str] = set()


def _parse_admins() -> tuple[Set[str], Set[int]]:
    """Разбирает ADMINS из окружения: '@user1, 12345, @user2'.

    Если переменная не задана — используется исторический список username-ов.
    """
    raw = _get_env("ADMINS")
    usernames: Set[str] = set()
    ids: Set[int] = set()

    if not raw:
        usernames = {u.lower() for u in _DEFAULT_ADMIN_USERNAMES}
    else:
        for chunk in raw.replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if chunk.lstrip("-").isdigit():
                ids.add(int(chunk))
            else:
                usernames.add(chunk if chunk.startswith("@") else f"@{chunk}")

    extra_ids = _get_env("ADMIN_IDS")
    for chunk in extra_ids.replace(";", ",").split(","):
        chunk = chunk.strip()
        if chunk.lstrip("-").isdigit():
            ids.add(int(chunk))

    return {u.lower() for u in usernames}, ids


ADMIN_USERNAMES, ADMIN_IDS = _parse_admins()

# Множество для обратной совместимости со старым кодом (ADMINS as set of "@name")
ADMINS: Set[str] = set(ADMIN_USERNAMES)


# ========= РАССЫЛКА =========
# Telegram допускает ~30 сообщений/сек в разные чаты. Держим запас.
BROADCAST_MESSAGES_PER_SECOND = _get_float_env("BROADCAST_RATE", 20.0)
# Сколько одновременных отправок держим в воздухе.
BROADCAST_CONCURRENCY = _get_int_env("BROADCAST_CONCURRENCY", 6)
# Сколько раз повторяем отправку при временной сетевой ошибке.
BROADCAST_MAX_RETRIES = _get_int_env("BROADCAST_MAX_RETRIES", 3)
# Как часто обновлять сообщение о прогрессе рассылки (в получателях).
BROADCAST_PROGRESS_EVERY = _get_int_env("BROADCAST_PROGRESS_EVERY", 100)
# Максимум кнопок в одной рассылке (Telegram ограничивает разметку).
BROADCAST_MAX_BUTTONS = _get_int_env("BROADCAST_MAX_BUTTONS", 10)

# Сколько рассылок показывать в истории.
BROADCAST_HISTORY_LIMIT = _get_int_env("BROADCAST_HISTORY_LIMIT", 10)


# ========= ПРОЧЕЕ =========
LOG_LEVEL = _get_env("LOG_LEVEL", "INFO").upper()
LOG_FILE = _get_env("LOG_FILE", "")

# Разрешить ли Premium/custom emoji на кнопках. Если Telegram их отвергнет,
# UI-слой автоматически деградирует до обычных кнопок (см. ui.py).
USE_CUSTOM_EMOJI = _get_env("USE_CUSTOM_EMOJI", "1") not in {"0", "false", "False", "no"}
USE_BUTTON_STYLES = _get_env("USE_BUTTON_STYLES", "1") not in {"0", "false", "False", "no"}


def describe() -> str:
    """Краткое описание конфигурации для лога при старте (без секретов)."""
    return (
        f"TZ={TIMEZONE_NAME} | админов: {len(ADMIN_USERNAMES)} username + {len(ADMIN_IDS)} id | "
        f"рассылка: {BROADCAST_MESSAGES_PER_SECOND}/сек x{BROADCAST_CONCURRENCY} | "
        f"custom_emoji={USE_CUSTOM_EMOJI} styles={USE_BUTTON_STYLES} | db={DB_FILE.name}"
    )
