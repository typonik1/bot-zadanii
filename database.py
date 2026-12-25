"""Асинхронное SQLite-хранилище: пользователи, активность, рассылки.

Почему SQLite вместо JSON:
  * атомарные инкременты (UPSERT) вместо read-modify-write всего файла —
    исчезают race condition при одновременных апдейтах;
  * не нужно держать и перезаписывать 700+ КБ на каждое действие;
  * агрегаты по датам считаются запросом, а не перебором в Python.

Схема активности намеренно агрегатная: одна строка на (дата, пользователь),
а не на каждое нажатие. Это даёт ровно те же показатели (новые / активные /
взаимодействия), но объём данных растёт линейно от числа активных за день,
а не от числа кликов.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

import aiosqlite

import config

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id            INTEGER PRIMARY KEY,
    username           TEXT,
    first_name         TEXT,
    last_name          TEXT,
    -- Метки времени в unix-секундах UTC. NULL = достоверно неизвестно.
    first_seen_at      INTEGER,
    last_seen_at       INTEGER,
    first_start_at     INTEGER,
    last_start_at      INTEGER,
    -- Локальные даты (часовой пояс приложения) для быстрых суточных выборок.
    first_seen_date    TEXT,
    last_activity_date TEXT,
    interactions_count INTEGER NOT NULL DEFAULT 0,
    -- Доступность для рассылки.
    is_active          INTEGER NOT NULL DEFAULT 1,
    blocked_at         INTEGER,
    -- Пользователь импортирован из старого users.json без истории.
    is_legacy          INTEGER NOT NULL DEFAULT 0,
    imported_at        INTEGER
);

CREATE INDEX IF NOT EXISTS idx_users_first_seen_date ON users(first_seen_date);
CREATE INDEX IF NOT EXISTS idx_users_last_activity   ON users(last_activity_date);
CREATE INDEX IF NOT EXISTS idx_users_is_active       ON users(is_active);

-- Активность: одна строка на пользователя в сутки.
-- активные за день   = COUNT(*)          по дате
-- взаимодействия     = SUM(interactions) по дате
CREATE TABLE IF NOT EXISTS user_daily_activity (
    local_date   TEXT    NOT NULL,
    user_id      INTEGER NOT NULL,
    interactions INTEGER NOT NULL DEFAULT 0,
    first_at     INTEGER,
    last_at      INTEGER,
    PRIMARY KEY (local_date, user_id)
);

CREATE INDEX IF NOT EXISTS idx_uda_date ON user_daily_activity(local_date);

-- Разбивка по типам событий без строки на каждое событие.
CREATE TABLE IF NOT EXISTS daily_event_counters (
    local_date TEXT    NOT NULL,
    event_type TEXT    NOT NULL,
    count      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (local_date, event_type)
);

-- История рассылок.
CREATE TABLE IF NOT EXISTS broadcasts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id         INTEGER,
    admin_username   TEXT,
    text             TEXT,
    entities_json    TEXT,
    photo_file_id    TEXT,
    media_json       TEXT,
    buttons_json     TEXT,
    buttons_per_row  INTEGER NOT NULL DEFAULT 1,
    status           TEXT    NOT NULL DEFAULT 'running',
    total_recipients INTEGER NOT NULL DEFAULT 0,
    sent_ok          INTEGER NOT NULL DEFAULT 0,
    blocked          INTEGER NOT NULL DEFAULT 0,
    failed           INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL,
    started_at       INTEGER,
    finished_at      INTEGER,
    scheduled_at     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_broadcasts_created ON broadcasts(created_at DESC);

CREATE TABLE IF NOT EXISTS broadcast_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

-- Черновик рассылки в разработке. Один активный черновик на администратора.
-- Хранится в БД, а не только в FSM, чтобы перезапуск бота не терял работу.
CREATE TABLE IF NOT EXISTS broadcast_drafts (
    admin_id     INTEGER PRIMARY KEY,
    payload_json TEXT    NOT NULL,
    updated_at   INTEGER NOT NULL
);
"""


class Database:
    """Обёртка над одним соединением aiosqlite.

    Одно соединение + WAL + busy_timeout — достаточная и самая простая
    надёжная схема для одного процесса бота. Явный ``_write_lock`` защищает
    многошаговые транзакции; одиночные UPSERT атомарны сами по себе.
    """

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._conn: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()

    # ---------- жизненный цикл ----------

    @property
    def path(self) -> Path:
        return self._path

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("База данных не инициализирована: вызовите await db.connect()")
        return self._conn

    async def connect(self) -> None:
        """Открыть соединение, применить схему и миграции."""
        if self._conn is not None:
            return

        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path)
        conn.row_factory = aiosqlite.Row

        # WAL — параллельное чтение при записи; NORMAL — разумный компромисс
        # надёжность/скорость; busy_timeout спасает от "database is locked".
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA foreign_keys=ON")

        await conn.executescript(_SCHEMA)
        await conn.commit()

        self._conn = conn
        await self._apply_migrations()
        logger.info("База данных готова: %s", self._path)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def _apply_migrations(self) -> None:
        """Место для будущих изменений схемы. Версия хранится в meta."""
        current = int(await self.get_meta("schema_version", "0") or 0)
        if current >= SCHEMA_VERSION:
            return
        columns = {row["name"] for row in await self.fetch_all("PRAGMA table_info(broadcasts)")}
        if "media_json" not in columns:
            await self.execute("ALTER TABLE broadcasts ADD COLUMN media_json TEXT")
        if "scheduled_at" not in columns:
            await self.execute("ALTER TABLE broadcasts ADD COLUMN scheduled_at INTEGER")
        await self.execute(
            "CREATE INDEX IF NOT EXISTS idx_broadcasts_due "
            "ON broadcasts(scheduled_at, id) WHERE status = 'scheduled'"
        )
        await self.set_meta("schema_version", str(SCHEMA_VERSION))
        logger.info("Схема БД обновлена: %s -> %s", current, SCHEMA_VERSION)

    # ---------- низкоуровневые помощники ----------

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute(sql, params)
            await conn.commit()

    async def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        conn = self._require_conn()
        async with self._write_lock:
            await conn.executemany(sql, list(rows))
            await conn.commit()

    async def execute_batch(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> None:
        """Выполнить несколько запросов одной транзакцией.

        Нужно там, где учёт события состоит из нескольких UPSERT-ов: либо
        применяются все, либо ни один — статистика не «разъезжается».
        """
        conn = self._require_conn()
        async with self._write_lock:
            try:
                for sql, params in statements:
                    await conn.execute(sql, params)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def insert_returning_id(self, sql: str, params: Sequence[Any] = ()) -> int:
        """INSERT с возвратом lastrowid."""
        conn = self._require_conn()
        async with self._write_lock:
            cursor = await conn.execute(sql, params)
            await conn.commit()
            row_id = cursor.lastrowid
            await cursor.close()
            return int(row_id or 0)

    async def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[aiosqlite.Row]:
        conn = self._require_conn()
        async with conn.execute(sql, params) as cursor:
            return await cursor.fetchone()

    async def write_returning_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> Optional[aiosqlite.Row]:
        conn = self._require_conn()
        async with self._write_lock:
            try:
                async with conn.execute(sql, params) as cursor:
                    row = await cursor.fetchone()
                await conn.commit()
                return row
            except BaseException:
                await conn.rollback()
                raise

    async def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> List[aiosqlite.Row]:
        conn = self._require_conn()
        async with conn.execute(sql, params) as cursor:
            return list(await cursor.fetchall())

    async def fetch_value(self, sql: str, params: Sequence[Any] = (), default: Any = 0) -> Any:
        row = await self.fetch_one(sql, params)
        if row is None or row[0] is None:
            return default
        return row[0]

    # ---------- meta ----------

    async def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = await self.fetch_one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    async def set_meta(self, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ---------- миграция из users.json ----------

    async def migrate_legacy_users(self, users_file: Optional[Path] = None) -> Dict[str, int]:
        """Однократно перенести пользователей из старого users.json.

        Идемпотентна дважды:
          * флаг в meta не даёт запуститься повторно;
          * INSERT OR IGNORE не создаст дубликат, даже если флаг потерян.

        Историческую дату регистрации не выдумываем: у импортированных
        пользователей ``first_seen_at`` = NULL и ``is_legacy`` = 1. Они входят
        в «Всего пользователей», но не попадают в «Новые сегодня».
        """
        path = Path(users_file) if users_file else config.LEGACY_USERS_FILE
        result = {"found": 0, "imported": 0, "skipped": 0}

        already = await self.get_meta("legacy_users_migrated_at")
        if already:
            logger.info("Миграция users.json уже выполнялась (%s) — пропускаю", already)
            return result

        if not path.exists():
            # Флаг «миграция выполнена» здесь НЕ ставим. Иначе один запуск без
            # users.json (не тот путь, файл ещё не загружен на хостинг) навсегда
            # закрыл бы миграцию, и накопленная база потом не подхватилась бы
            # никогда — при этом сам файл остался бы лежать целым и нетронутым.
            logger.warning(
                "Файл %s не найден. Если у вас есть накопленная база пользователей, "
                "положите её сюда и перезапустите — миграция ждёт файл.", path
            )
            return result

        try:
            # Чтение файла — блокирующая операция, уводим в поток.
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            # Важно: НЕ трогаем и НЕ перезаписываем исходный файл.
            logger.error("Не удалось прочитать %s (%s). Миграция отложена.", path, exc)
            return result

        if not isinstance(payload, dict):
            logger.error("Ожидался объект в %s, получено %s — миграция отменена", path, type(payload))
            return result

        if not payload:
            # Пустой словарь — тоже не повод закрывать миграцию: файл может быть
            # ещё не скопирован целиком. Ждём непустой.
            logger.warning("Файл %s пуст — миграция отложена до появления данных", path)
            return result

        now = config.utc_timestamp()
        rows: List[tuple] = []

        for key, info in payload.items():
            result["found"] += 1
            user_id = _coerce_user_id(key, info)
            if user_id is None:
                result["skipped"] += 1
                logger.warning("Пропускаю запись без корректного user_id: %r", key)
                continue

            if isinstance(info, dict):
                username = _clean_username(info.get("username"))
                first_name = (info.get("first_name") or "") or None
                last_name = (info.get("last_name") or "") or None
            else:
                username = first_name = last_name = None

            rows.append((user_id, username, first_name, last_name, now))

        if rows:
            await self.executemany(
                """
                INSERT INTO users(
                    user_id, username, first_name, last_name,
                    first_seen_at, first_seen_date,
                    interactions_count, is_active, is_legacy, imported_at
                )
                VALUES(?, ?, ?, ?, NULL, NULL, 0, 1, 1, ?)
                ON CONFLICT(user_id) DO NOTHING
                """,
                rows,
            )

        imported = await self.fetch_value("SELECT COUNT(*) FROM users WHERE is_legacy = 1")
        result["imported"] = int(imported)
        await self.set_meta("legacy_users_migrated_at", str(now))
        await self.set_meta("legacy_users_source_count", str(result["found"]))

        logger.info(
            "Миграция users.json завершена: в файле %d, импортировано legacy %d, пропущено %d",
            result["found"],
            result["imported"],
            result["skipped"],
        )
        return result


def _coerce_user_id(key: Any, info: Any) -> Optional[int]:
    """Достать user_id из ключа или из тела записи."""
    for candidate in (key, info.get("user_id") if isinstance(info, dict) else None):
        if candidate is None:
            continue
        try:
            value = int(str(candidate).strip())
        except (TypeError, ValueError):
            continue
        if value != 0:
            return value
    return None


def _clean_username(raw: Any) -> Optional[str]:
    """Нормализовать username к виду 'name' без '@' (или None)."""
    if not raw or not isinstance(raw, str):
        return None
    value = raw.strip().lstrip("@")
    return value or None


# ---------- глобальный экземпляр ----------

_db: Optional[Database] = None


def get_db() -> Database:
    """Единственный экземпляр БД для всего приложения."""
    global _db
    if _db is None:
        _db = Database(config.DB_FILE)
    return _db


def set_db(instance: Optional[Database]) -> None:
    """Подменить экземпляр (используется в тестах)."""
    global _db
    _db = instance


async def init_db(users_file: Optional[Path] = None) -> Database:
    """Подключиться и выполнить миграцию старых пользователей."""
    db = get_db()
    await db.connect()
    await db.migrate_legacy_users(users_file)
    return db
