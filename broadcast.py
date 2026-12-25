"""Конструктор и движок рассылок.

Три составляющие:
  1. ``BroadcastDraft`` — черновик: текст, entities, фото, кнопки, раскладка.
  2. Сериализация Telegram entities — чтобы форматирование, ссылки и Premium
     emoji, поставленные администратором родным редактором Telegram, дошли до
     получателя без ручного HTML.
  3. ``BroadcastSender`` — контролируемая отправка с rate limiting, обработкой
     flood control и учётом заблокировавших бота.

Про entities: если передавать ``entities``/``caption_entities``, то
``parse_mode`` обязан быть None — иначе Telegram применит глобальный HTML и
разметка сломается. Во всех отправках ниже parse_mode передаётся явно.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    MessageEntity,
)

import analytics
import config
import ui
from database import Database, get_db

logger = logging.getLogger(__name__)
SEND_LOCK = asyncio.Lock()

# Telegram принимает в одной медиагруппе не более 10 элементов.
MAX_ALBUM_PHOTOS = 10

# Виды медиа, которые поддерживает рассылка. Фото и видео можно смешивать в
# одной медиагруппе — Bot API это разрешает.
MEDIA_PHOTO = "photo"
MEDIA_VIDEO = "video"


# ========= СЕРИАЛИЗАЦИЯ ENTITIES =========

def dump_entities(entities: Optional[Sequence[MessageEntity]]) -> Optional[str]:
    """Entities -> JSON-строка для хранения в БД/FSM.

    ``mode='json'`` даёт примитивы, пригодные для json.dumps; exclude_none
    убирает пустые поля, поэтому строка компактная. custom_emoji_id, url,
    language сохраняются как есть.
    """
    if not entities:
        return None
    payload = [entity.model_dump(exclude_none=True, mode="json") for entity in entities]
    return json.dumps(payload, ensure_ascii=False)


def load_entities(raw: Optional[str]) -> Optional[List[MessageEntity]]:
    """JSON-строка -> список MessageEntity. Битые данные не валят рассылку."""
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("Не удалось разобрать entities: %r", raw[:200])
        return None
    if not isinstance(payload, list):
        logger.error("Ожидался список entities, получено %s", type(payload))
        return None

    result: List[MessageEntity] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            result.append(MessageEntity.model_validate(item))
        except Exception as exc:  # noqa: BLE001 - валидация pydantic
            logger.warning("Пропускаю некорректный entity %r: %s", item, exc)
    return result or None


def entities_to_dicts(entities: Optional[Sequence[MessageEntity]]) -> List[Dict[str, Any]]:
    if not entities:
        return []
    return [e.model_dump(exclude_none=True, mode="json") for e in entities]


def describe_entities(entities: Optional[Sequence[MessageEntity]]) -> str:
    """Человекочитаемая сводка: что за форматирование внутри."""
    if not entities:
        return "без форматирования"
    names = {
        "bold": "жирный",
        "italic": "курсив",
        "underline": "подчёркнутый",
        "strikethrough": "зачёркнутый",
        "spoiler": "спойлер",
        "code": "код",
        "pre": "блок кода",
        "blockquote": "цитата",
        "expandable_blockquote": "цитата",
        "text_link": "ссылка",
        "url": "ссылка",
        "custom_emoji": "Premium emoji",
        "mention": "упоминание",
    }
    counter: Dict[str, int] = {}
    for entity in entities:
        label = names.get(entity.type, entity.type)
        counter[label] = counter.get(label, 0) + 1
    return ", ".join(f"{label} ×{count}" if count > 1 else label for label, count in counter.items())


# ========= ВАЛИДАЦИЯ URL =========

# Схемы, которые Telegram реально принимает в url у inline-кнопки.
ALLOWED_URL_SCHEMES = frozenset({"http", "https", "tg"})


def validate_button_url(raw: str) -> Tuple[bool, str]:
    """Проверить URL кнопки. Возвращает (ок, url_или_текст_ошибки)."""
    url = (raw or "").strip()
    if not url:
        return False, "Ссылка пустая."
    if len(url) > 2048:
        return False, "Ссылка слишком длинная (максимум 2048 символов)."
    if any(ch.isspace() for ch in url):
        return False, "Ссылка не должна содержать пробелов."

    # Частый ввод вида "t.me/channel" — дополняем схему сами.
    if "://" not in url and not url.startswith("tg:"):
        if url.startswith(("t.me/", "telegram.me/", "www.")):
            url = f"https://{url}"
        else:
            return False, (
                "Укажите схему: <code>https://</code>, <code>http://</code> или <code>tg://</code>"
            )

    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        return False, (
            f"Схема <code>{scheme or '—'}</code> не поддерживается. "
            "Допустимы: https://, http://, tg://"
        )
    if scheme in {"http", "https"}:
        if not parsed.netloc:
            return False, "В ссылке отсутствует домен."
        if "." not in parsed.netloc.strip("[]"):
            return False, "Домен выглядит некорректно."
    elif scheme == "tg":
        # tg://resolve?domain=... — обязателен непустой «путь» после tg://
        if not (parsed.netloc or parsed.path):
            return False, "Некорректная tg:// ссылка."

    return True, url


# ========= ЧЕРНОВИК =========

@dataclass(slots=True)
class BroadcastButton:
    """Кнопка рассылки со всеми настройками оформления."""

    text: str
    url: str
    style: Optional[str] = None
    icon_custom_emoji_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BroadcastButton":
        return cls(
            text=str(data.get("text", "")),
            url=str(data.get("url", "")),
            style=data.get("style") or None,
            icon_custom_emoji_id=data.get("icon_custom_emoji_id") or None,
        )


@dataclass(slots=True)
class BroadcastMedia:
    """Один медиа-элемент рассылки: file_id + вид (фото или видео)."""

    file_id: str
    kind: str = MEDIA_PHOTO

    def to_dict(self) -> Dict[str, Any]:
        return {"file_id": self.file_id, "kind": self.kind}

    @classmethod
    def from_dict(cls, data: Any) -> Optional["BroadcastMedia"]:
        # Старые черновики хранили просто строку file_id — это всегда фото.
        if isinstance(data, str):
            return cls(file_id=data, kind=MEDIA_PHOTO) if data else None
        if not isinstance(data, dict):
            return None
        file_id = str(data.get("file_id") or "")
        if not file_id:
            return None
        kind = str(data.get("kind") or MEDIA_PHOTO)
        return cls(file_id=file_id, kind=kind if kind in (MEDIA_PHOTO, MEDIA_VIDEO) else MEDIA_PHOTO)

    @property
    def is_video(self) -> bool:
        return self.kind == MEDIA_VIDEO


@dataclass(slots=True)
class BroadcastDraft:
    """Черновик рассылки. Живёт в FSM администратора до отправки или отмены."""

    author_id: int = 0
    author_username: Optional[str] = None
    created_at: int = field(default_factory=lambda: config.utc_timestamp())

    text: Optional[str] = None
    entities_json: Optional[str] = None
    # Фото и видео по порядку; первый элемент — основной (несёт подпись).
    # ВАЖНО: Telegram не разрешает inline-клавиатуру у медиагрупп, поэтому при
    # альбоме кнопки игнорируются. Один-в-один как в Bot API — не наше решение.
    media: List[BroadcastMedia] = field(default_factory=list)
    buttons: List[BroadcastButton] = field(default_factory=list)
    buttons_per_row: int = 1

    # ---------- содержимое ----------

    @property
    def has_content(self) -> bool:
        return bool(self.text or self.media)

    @property
    def photo_file_id(self) -> Optional[str]:
        """file_id основного медиа. Имя историческое — колонка в БД та же."""
        return self.media[0].file_id if self.media else None

    @property
    def video_count(self) -> int:
        return sum(1 for item in self.media if item.is_video)

    @property
    def is_album(self) -> bool:
        """Отправляем ли медиагруппой (кнопки в этом режиме недоступны)."""
        return len(self.media) > 1


    @property
    def entities(self) -> Optional[List[MessageEntity]]:
        return load_entities(self.entities_json)

    def set_from_message(self, message: Message) -> None:
        """Забрать текст и форматирование из сообщения администратора.

        Работает с обычным текстом и с подписью к фото/видео: сохраняем именно
        entities, поэтому жирный/курсив/ссылки/Premium emoji переносятся
        один-в-один, без ручного HTML.
        """
        if message.photo:
            self.set_media(message.photo[-1].file_id, MEDIA_PHOTO)
            raw_text = message.caption
            raw_entities = message.caption_entities
        elif message.video:
            self.set_media(message.video.file_id, MEDIA_VIDEO)
            raw_text = message.caption
            raw_entities = message.caption_entities
        else:
            raw_text = message.text
            raw_entities = message.entities

        if raw_text is not None:
            self.text = raw_text
            self.entities_json = dump_entities(raw_entities)

    def set_text(self, text: Optional[str], entities: Optional[Sequence[MessageEntity]]) -> None:
        self.text = text
        self.entities_json = dump_entities(entities)

    def clear_text(self) -> None:
        self.text = None
        self.entities_json = None

    def set_media(self, file_id: str, kind: str = MEDIA_PHOTO) -> None:
        """Заменить медиа черновика одним элементом."""
        previous = self.media[0].file_id if self.media else None
        self.media = [BroadcastMedia(file_id=file_id, kind=kind)]
        if previous and previous != file_id:
            logger.info("Медиа черновика заменено (было %s...)", previous[:16])

    def add_media(self, file_id: str, kind: str = MEDIA_PHOTO) -> bool:
        """Добавить медиа. Первое становится основным, далее — альбом.

        Telegram принимает в медиагруппе не более 10 элементов — сверх этого
        возвращаем False, чтобы вызывающий код мог сказать об этом админу.
        """
        if any(item.file_id == file_id for item in self.media):
            return True
        if len(self.media) >= MAX_ALBUM_PHOTOS:
            return False
        self.media.append(BroadcastMedia(file_id=file_id, kind=kind))
        return True

    def clear_media(self) -> None:
        self.media = []


    # ---------- кнопки ----------

    def add_button(self, button: BroadcastButton) -> bool:
        if len(self.buttons) >= config.BROADCAST_MAX_BUTTONS:
            return False
        self.buttons.append(button)
        return True

    def remove_button(self, index: int) -> Optional[BroadcastButton]:
        if 0 <= index < len(self.buttons):
            return self.buttons.pop(index)
        return None

    def move_button(self, index: int, delta: int) -> bool:
        """Сдвинуть кнопку в списке (порядок = порядок отображения)."""
        target = index + delta
        if not (0 <= index < len(self.buttons)) or not (0 <= target < len(self.buttons)):
            return False
        self.buttons[index], self.buttons[target] = self.buttons[target], self.buttons[index]
        return True

    def build_markup(self) -> Optional[InlineKeyboardMarkup]:
        """Собрать inline-клавиатуру рассылки.

        У медиагруппы клавиатуры быть не может (ограничение Bot API), поэтому
        в режиме альбома возвращаем None — иначе Telegram отклонит запрос.
        """
        if not self.buttons or self.is_album:
            return None
        per_row = 2 if self.buttons_per_row == 2 else 1
        buttons = [
            ui.btn(b.text, url=b.url, style=b.style, icon=b.icon_custom_emoji_id)
            for b in self.buttons
        ]
        return InlineKeyboardMarkup(inline_keyboard=ui.grid(buttons, per_row))

    # ---------- сериализация в FSM ----------

    def to_state(self) -> Dict[str, Any]:
        return {
            "author_id": self.author_id,
            "author_username": self.author_username,
            "created_at": self.created_at,
            "text": self.text,
            "entities_json": self.entities_json,
            "media": [m.to_dict() for m in self.media],
            "buttons": [b.to_dict() for b in self.buttons],
            "buttons_per_row": self.buttons_per_row,
        }

    @classmethod
    def from_state(cls, data: Optional[Dict[str, Any]]) -> "BroadcastDraft":
        if not data:
            return cls()
        return cls(
            author_id=int(data.get("author_id") or 0),
            author_username=data.get("author_username"),
            created_at=int(data.get("created_at") or config.utc_timestamp()),
            text=data.get("text"),
            entities_json=data.get("entities_json"),
            media=_media_from_state(data),
            buttons=[BroadcastButton.from_dict(b) for b in (data.get("buttons") or [])],
            buttons_per_row=int(data.get("buttons_per_row") or 1),
        )

    def summary(self) -> str:
        """Краткое описание состояния черновика для меню конструктора."""
        parts: List[str] = []
        if self.text:
            preview = self.text.strip().replace("\n", " ")
            if len(preview) > 60:
                preview = preview[:57] + "…"
            parts.append(f"текст: «{preview}» ({describe_entities(self.entities)})")
        else:
            parts.append("текст: не задан")

        count = len(self.media)
        if count > 1:
            videos = self.video_count
            photos = count - videos
            pieces = []
            if photos:
                pieces.append(f"фото {photos}")
            if videos:
                pieces.append(f"видео {videos}")
            parts.append(f"медиа: {', '.join(pieces)} (альбом)")
        elif count == 1:
            parts.append("медиа: видео" if self.media[0].is_video else "медиа: изображение")
        else:
            parts.append("медиа: нет")

        if self.buttons and self.is_album:
            parts.append(f"кнопок: {len(self.buttons)} — не будут отправлены (альбом)")
        else:
            parts.append(f"кнопок: {len(self.buttons)}")
        return "\n".join(f"• {p}" for p in parts)


def _media_from_state(data: Dict[str, Any]) -> List[BroadcastMedia]:
    """Достать медиа из сохранённого черновика, понимая и старый формат."""
    raw = data.get("media")
    if raw is None:
        # Черновики до появления видео: одно фото + альбомные дополнения.
        raw = [data.get("photo_file_id"), *(data.get("extra_photo_ids") or [])]
    items = [BroadcastMedia.from_dict(entry) for entry in (raw or [])]
    return [item for item in items if item is not None]


def build_album(
    media: Sequence[BroadcastMedia],
    caption: Optional[str],
    entities: Optional[Sequence[MessageEntity]],
) -> List[Any]:
    """Собрать медиагруппу: подпись — только у первого элемента.

    Фото и видео перемешиваются свободно, Telegram это допускает.
    """
    album: List[Any] = []
    for index, item in enumerate(media[:MAX_ALBUM_PHOTOS]):
        cls = InputMediaVideo if item.is_video else InputMediaPhoto
        if index == 0:
            album.append(
                cls(
                    media=item.file_id,
                    caption=caption or None,
                    caption_entities=list(entities) if entities else None,
                    parse_mode=None,
                )
            )
        else:
            album.append(cls(media=item.file_id, parse_mode=None))
    return album



# ========= ОТПРАВКА =========

class SendOutcome:
    """Результат отправки одному получателю."""

    OK = "ok"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(slots=True)
class BroadcastResult:
    """Итоги рассылки."""

    total: int = 0
    sent_ok: int = 0
    blocked: int = 0
    failed: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    cancelled: bool = False

    @property
    def processed(self) -> int:
        return self.sent_ok + self.blocked + self.failed

    @property
    def elapsed_seconds(self) -> float:
        end = self.finished_at or time.monotonic()
        return max(end - self.started_at, 0.0)

    def elapsed_human(self) -> str:
        seconds = int(self.elapsed_seconds)
        if seconds < 60:
            return f"{seconds} сек"
        minutes, sec = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes} мин {sec} сек"
        hours, minutes = divmod(minutes, 60)
        return f"{hours} ч {minutes} мин"


class _RateLimiter:
    """Простой ограничитель: не более N отправок в секунду суммарно.

    Реализован как «расписание слотов»: каждый вызов занимает следующий
    свободный момент времени и ждёт до него. Это ровно распределяет запросы
    и не создаёт всплесков, в отличие от sleep после каждого батча.
    """

    def __init__(self, rate_per_second: float) -> None:
        self._interval = 1.0 / rate_per_second if rate_per_second > 0 else 0.0
        self._next_slot = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        if self._interval <= 0:
            return
        async with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
            delay = slot - now
        if delay > 0:
            await asyncio.sleep(delay)

    async def pause_for(self, seconds: float) -> None:
        """Сдвинуть все будущие слоты — реакция на flood control."""
        async with self._lock:
            self._next_slot = max(self._next_slot, time.monotonic() + seconds)


# Признаки того, что писать пользователю больше нельзя (в тексте ошибки).
_PERMANENT_ERROR_MARKERS = (
    "chat not found",
    "user is deactivated",
    "bot was blocked",
    "bot was kicked",
    "peer_id_invalid",
    "user_is_blocked",
    "chat_write_forbidden",
)


def _is_permanent_failure(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _PERMANENT_ERROR_MARKERS)


class BroadcastSender:
    """Массовая отправка с контролируемой скоростью и корректной обработкой ошибок."""

    def __init__(
        self,
        bot: Bot,
        draft: BroadcastDraft,
        *,
        db: Optional[Database] = None,
        rate_per_second: Optional[float] = None,
        concurrency: Optional[int] = None,
        max_retries: Optional[int] = None,
    ) -> None:
        self._bot = bot
        self._draft = draft
        self._db = db or get_db()
        self._limiter = _RateLimiter(rate_per_second or config.BROADCAST_MESSAGES_PER_SECOND)
        # Число параллельных воркеров. Скорость ограничивает _limiter,
        # а воркеры нужны, чтобы сетевые задержки не простаивали очередь.
        self._concurrency = max(1, concurrency or config.BROADCAST_CONCURRENCY)
        self._max_retries = max_retries if max_retries is not None else config.BROADCAST_MAX_RETRIES
        self._markup = draft.build_markup()
        self._entities = draft.entities
        self._result = BroadcastResult()
        self._cancelled = asyncio.Event()
        self._blocked_ids: List[int] = []

    @property
    def result(self) -> BroadcastResult:
        return self._result

    def cancel(self) -> None:
        self._cancelled.set()

    # ---------- отправка одному ----------

    async def _send_once(self, user_id: int, markup: Optional[InlineKeyboardMarkup]) -> None:
        """Один запрос к Telegram. parse_mode=None — работаем на entities."""
        draft = self._draft
        media = draft.media

        if len(media) > 1:
            # Альбом. Подпись и форматирование ставятся только первому элементу —
            # так Telegram показывает её под всей группой. Клавиатуры здесь быть
            # не может, поэтому markup осознанно не передаём.
            await self._bot.send_media_group(
                chat_id=user_id,
                media=build_album(media, draft.text, self._entities),
            )
        elif media:
            item = media[0]
            if item.is_video:
                await self._bot.send_video(
                    chat_id=user_id,
                    video=item.file_id,
                    caption=draft.text or None,
                    caption_entities=self._entities,
                    parse_mode=None,
                    reply_markup=markup,
                )
            else:
                await self._bot.send_photo(
                    chat_id=user_id,
                    photo=item.file_id,
                    caption=draft.text or None,
                    caption_entities=self._entities,
                    parse_mode=None,
                    reply_markup=markup,
                )
        else:
            await self._bot.send_message(
                chat_id=user_id,
                text=draft.text or "",
                entities=self._entities,
                parse_mode=None,
                reply_markup=markup,
                link_preview_options=None,
            )

    async def _deliver(self, user_id: int) -> str:
        """Отправить одному получателю, вернуть SendOutcome."""
        attempt = 0
        while True:
            attempt += 1
            await self._limiter.acquire()
            try:
                # ui.safe_call страхует от отказа по style/icon_custom_emoji_id.
                await ui.safe_call(lambda m: self._send_once(user_id, m), self._markup)
                return SendOutcome.OK

            except TelegramRetryAfter as exc:
                # Flood control: Telegram сам сказал, сколько ждать.
                wait = float(exc.retry_after) + 0.5
                logger.warning(
                    "Flood control: ждём %.1f сек (получатель %s, попытка %d)",
                    wait,
                    user_id,
                    attempt,
                )
                await self._limiter.pause_for(wait)
                await asyncio.sleep(wait)
                if attempt > self._max_retries + 2:
                    logger.error("Слишком много flood-ретраев для %s", user_id)
                    return SendOutcome.FAILED
                continue

            except TelegramForbiddenError:
                # Бот заблокирован пользователем — исключаем из базы.
                return SendOutcome.BLOCKED

            except TelegramBadRequest as exc:
                if _is_permanent_failure(str(exc)):
                    return SendOutcome.BLOCKED
                logger.warning("Не удалось отправить %s: %s", user_id, exc)
                return SendOutcome.FAILED

            except (TelegramNetworkError, TelegramServerError) as exc:
                if attempt <= self._max_retries:
                    backoff = min(2.0 * attempt, 10.0)
                    logger.info(
                        "Временная ошибка для %s (%s), повтор через %.1f сек",
                        user_id,
                        type(exc).__name__,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
                logger.warning("Сетевая ошибка для %s исчерпала повторы: %s", user_id, exc)
                return SendOutcome.FAILED

            except Exception:
                # Одна проблемная запись не должна валить всю рассылку.
                logger.exception("Неожиданная ошибка при отправке %s", user_id)
                return SendOutcome.FAILED

    # ---------- отправка всем ----------

    async def run(
        self,
        user_ids: Sequence[int],
        *,
        broadcast_id: Optional[int] = None,
        progress_callback: Optional[Any] = None,
    ) -> BroadcastResult:
        """Отправить всем получателям.

        ``progress_callback(result)`` вызывается периодически — можно обновлять
        сообщение администратору. Исключения в колбэке не влияют на рассылку.
        """
        self._result = BroadcastResult(total=len(user_ids), started_at=time.monotonic())
        if not user_ids:
            self._result.finished_at = time.monotonic()
            return self._result

        queue: asyncio.Queue[int] = asyncio.Queue()
        for user_id in user_ids:
            queue.put_nowait(user_id)

        progress_every = max(config.BROADCAST_PROGRESS_EVERY, 1)

        async def worker() -> None:
            while not self._cancelled.is_set():
                try:
                    user_id = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    outcome = await self._deliver(user_id)
                    if outcome == SendOutcome.OK:
                        self._result.sent_ok += 1
                    elif outcome == SendOutcome.BLOCKED:
                        self._result.blocked += 1
                        self._blocked_ids.append(user_id)
                    else:
                        self._result.failed += 1

                    processed = self._result.processed
                    if progress_callback and processed % progress_every == 0:
                        await _safe_progress(progress_callback, self._result)
                finally:
                    queue.task_done()

        workers = [
            asyncio.create_task(worker(), name=f"broadcast-worker-{i}")
            for i in range(self._concurrency)
        ]
        try:
            await asyncio.gather(*workers)
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

        self._result.cancelled = self._cancelled.is_set()
        self._result.finished_at = time.monotonic()

        await self._flush_blocked()
        if broadcast_id:
            await update_broadcast_result(broadcast_id, self._result, db=self._db)

        logger.info(
            "Рассылка завершена: получателей %d, успешно %d, заблокировали %d, ошибок %d, время %s",
            self._result.total,
            self._result.sent_ok,
            self._result.blocked,
            self._result.failed,
            self._result.elapsed_human(),
        )
        return self._result

    async def _flush_blocked(self) -> None:
        """Одним запросом пометить всех заблокировавших неактивными."""
        if not self._blocked_ids:
            return
        try:
            await self._db.executemany(
                "UPDATE users SET is_active = 0, blocked_at = ? WHERE user_id = ?",
                [(config.utc_timestamp(), uid) for uid in self._blocked_ids],
            )
            logger.info("Помечено неактивными: %d пользователей", len(self._blocked_ids))
        except Exception:
            logger.exception("Не удалось обновить статусы заблокировавших пользователей")
        finally:
            self._blocked_ids.clear()


async def _safe_progress(callback: Any, result: BroadcastResult) -> None:
    try:
        outcome = callback(result)
        if asyncio.iscoroutine(outcome):
            await outcome
    except Exception:
        logger.debug("Колбэк прогресса рассылки упал — игнорирую", exc_info=True)


# ========= ХРАНЕНИЕ ЧЕРНОВИКА =========
# Черновик держим в БД, а не в FSM: перезапуск бота во время его создания
# не должен терять работу администратора.

async def save_draft(draft: BroadcastDraft, *, db: Optional[Database] = None) -> None:
    """Сохранить/обновить черновик администратора."""
    if not draft.author_id:
        logger.warning("Черновик без author_id не сохраняется")
        return
    database = db or get_db()
    try:
        await database.execute(
            "INSERT INTO broadcast_drafts(admin_id, payload_json, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(admin_id) DO UPDATE SET "
            "payload_json = excluded.payload_json, updated_at = excluded.updated_at",
            (
                draft.author_id,
                json.dumps(draft.to_state(), ensure_ascii=False),
                config.utc_timestamp(),
            ),
        )
    except Exception:
        logger.exception("Не удалось сохранить черновик рассылки для %s", draft.author_id)


async def load_draft(
    admin_id: int,
    *,
    db: Optional[Database] = None,
) -> Optional[BroadcastDraft]:
    """Прочитать сохранённый черновик. None — черновика нет."""
    database = db or get_db()
    try:
        row = await database.fetch_one(
            "SELECT payload_json FROM broadcast_drafts WHERE admin_id = ?", (admin_id,)
        )
    except Exception:
        logger.exception("Не удалось прочитать черновик рассылки для %s", admin_id)
        return None

    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except (json.JSONDecodeError, TypeError):
        logger.error("Черновик %s повреждён — удаляю", admin_id)
        await delete_draft(admin_id, db=database)
        return None

    draft = BroadcastDraft.from_state(payload)
    draft.author_id = admin_id
    return draft


async def delete_draft(admin_id: int, *, db: Optional[Database] = None) -> None:
    """Сбросить черновик (после успешной отправки или отмены)."""
    database = db or get_db()
    try:
        await database.execute("DELETE FROM broadcast_drafts WHERE admin_id = ?", (admin_id,))
    except Exception:
        logger.exception("Не удалось удалить черновик рассылки для %s", admin_id)


# ========= ИСТОРИЯ =========

async def create_broadcast_record(
    draft: BroadcastDraft,
    total_recipients: int,
    *,
    scheduled_at: Optional[int] = None,
    db: Optional[Database] = None,
) -> int:
    """Создать запись в истории перед началом отправки."""
    database = db or get_db()
    now = config.utc_timestamp()
    if scheduled_at is not None and scheduled_at <= now:
        raise ValueError("Укажите время в будущем.")
    return await database.insert_returning_id(
        """
        INSERT INTO broadcasts(
            admin_id, admin_username, text, entities_json,
            photo_file_id, media_json, buttons_json, buttons_per_row,
            status, total_recipients, created_at, started_at, scheduled_at
        )
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            draft.author_id,
            draft.author_username,
            draft.text,
            draft.entities_json,
            draft.photo_file_id,
            json.dumps([m.to_dict() for m in draft.media], ensure_ascii=False)
            if draft.media
            else None,
            json.dumps([b.to_dict() for b in draft.buttons], ensure_ascii=False)
            if draft.buttons
            else None,
            draft.buttons_per_row,
            "scheduled" if scheduled_at is not None else "running",
            total_recipients,
            now,
            now if scheduled_at is None else None,
            scheduled_at,
        ),
    )


async def update_broadcast_result(
    broadcast_id: int,
    result: BroadcastResult,
    *,
    db: Optional[Database] = None,
) -> None:
    """Записать итоги рассылки в историю."""
    database = db or get_db()
    status = "cancelled" if result.cancelled else "completed"
    try:
        await database.execute(
            """
            UPDATE broadcasts
               SET status = ?, sent_ok = ?, blocked = ?, failed = ?, finished_at = ?
             WHERE id = ?
            """,
            (
                status,
                result.sent_ok,
                result.blocked,
                result.failed,
                config.utc_timestamp(),
                broadcast_id,
            ),
        )
    except Exception:
        logger.exception("Не удалось сохранить итоги рассылки %s", broadcast_id)


async def mark_broadcast_failed(
    broadcast_id: int,
    *,
    db: Optional[Database] = None,
) -> None:
    """Отметить рассылку как аварийно завершённую (например, бот упал)."""
    database = db or get_db()
    try:
        await database.execute(
            "UPDATE broadcasts SET status = 'failed', finished_at = ? WHERE id = ?",
            (config.utc_timestamp(), broadcast_id),
        )
    except Exception:
        logger.exception("Не удалось отметить рассылку %s как аварийную", broadcast_id)


async def recover_stuck_broadcasts(*, db: Optional[Database] = None) -> int:
    """При старте закрыть рассылки, оставшиеся в статусе 'running'.

    Такие записи появляются, если бот был остановлен во время отправки.
    Нужно, чтобы история не показывала вечно «идёт рассылка».
    """
    database = db or get_db()
    rows = await database.fetch_all("SELECT id FROM broadcasts WHERE status = 'running'")
    if not rows:
        return 0
    ids = [int(row["id"]) for row in rows]
    await database.executemany(
        "UPDATE broadcasts SET status = 'interrupted', finished_at = ? WHERE id = ?",
        [(config.utc_timestamp(), bid) for bid in ids],
    )
    logger.warning("Найдено прерванных рассылок: %d — статус обновлён", len(ids))
    return len(ids)


async def get_broadcast_history(
    limit: Optional[int] = None,
    *,
    offset: int = 0,
    db: Optional[Database] = None,
) -> List[Dict[str, Any]]:
    database = db or get_db()
    rows = await database.fetch_all(
        "SELECT * FROM broadcasts WHERE status != 'scheduled' ORDER BY id DESC LIMIT ? OFFSET ?",
        (limit or config.BROADCAST_HISTORY_LIMIT, offset),
    )
    return [dict(row) for row in rows]


async def get_broadcast(
    broadcast_id: int,
    *,
    db: Optional[Database] = None,
) -> Optional[Dict[str, Any]]:
    database = db or get_db()
    row = await database.fetch_one("SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,))
    return dict(row) if row else None


def draft_from_record(record: Dict[str, Any]) -> BroadcastDraft:
    """Восстановить черновик из записи истории (для повторной отправки)."""
    buttons_raw = record.get("buttons_json")
    buttons: List[BroadcastButton] = []
    if buttons_raw:
        try:
            buttons = [BroadcastButton.from_dict(b) for b in json.loads(buttons_raw)]
        except (json.JSONDecodeError, TypeError):
            logger.warning("Не удалось разобрать кнопки рассылки %s", record.get("id"))

    media_raw = record.get("media_json")
    media: List[BroadcastMedia] = []
    if media_raw:
        try:
            media = _media_from_state({"media": json.loads(media_raw)})
        except (json.JSONDecodeError, TypeError):
            logger.warning("Не удалось разобрать медиа рассылки %s", record.get("id"))
    if not media:
        # Записи, сделанные до появления видео, хранят только одно фото.
        media = _media_from_state({"photo_file_id": record.get("photo_file_id")})

    return BroadcastDraft(
        author_id=int(record.get("admin_id") or 0),
        author_username=record.get("admin_username"),
        created_at=config.utc_timestamp(),
        text=record.get("text"),
        entities_json=record.get("entities_json"),
        media=media,
        buttons=buttons,
        buttons_per_row=int(record.get("buttons_per_row") or 1),
    )


async def save_template(name: str, draft: BroadcastDraft, *, db: Optional[Database] = None) -> int:
    if not draft.has_content or not 1 <= len(name.strip()) <= 40:
        raise ValueError("Нужны содержимое и название от 1 до 40 символов.")
    return await (db or get_db()).insert_returning_id(
        "INSERT INTO broadcast_templates(name, payload_json) VALUES (?, ?)",
        (name.strip(), json.dumps(draft.to_state(), ensure_ascii=False)),
    )


async def list_templates(limit: int, offset: int = 0, *, db: Optional[Database] = None) -> list:
    return await (db or get_db()).fetch_all(
        "SELECT id, name FROM broadcast_templates ORDER BY id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )


async def get_template(
    template_id: int, *, db: Optional[Database] = None
) -> Optional[Tuple[str, BroadcastDraft]]:
    row = await (db or get_db()).fetch_one(
        "SELECT name, payload_json FROM broadcast_templates WHERE id = ?", (template_id,)
    )
    return (row["name"], BroadcastDraft.from_state(json.loads(row["payload_json"]))) if row else None


async def list_scheduled(
    limit: int, offset: int = 0, *, db: Optional[Database] = None
) -> List[Dict[str, Any]]:
    rows = await (db or get_db()).fetch_all(
        "SELECT * FROM broadcasts WHERE status = 'scheduled' ORDER BY scheduled_at, id LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return [dict(row) for row in rows]


async def cancel_scheduled(broadcast_id: int, *, db: Optional[Database] = None) -> bool:
    row = await (db or get_db()).write_returning_one(
        "UPDATE broadcasts SET status = 'cancelled', finished_at = ? "
        "WHERE id = ? AND status = 'scheduled' RETURNING id",
        (config.utc_timestamp(), broadcast_id),
    )
    return row is not None


def scheduled_timestamp(value: str) -> int:
    """Локальное время -> UTC; неоднозначные часы при смене времени отклоняем."""
    local = datetime.strptime(value.strip(), "%d.%m.%Y %H:%M")
    candidates = set()
    for fold in (0, 1):
        utc = local.replace(tzinfo=config.APP_TZ, fold=fold).astimezone(timezone.utc)
        if config.to_local(utc).replace(tzinfo=None) == local:
            candidates.add(int(utc.timestamp()))
    if len(candidates) != 1:
        raise ValueError("Укажите время вне перехода на летнее/зимнее время.")
    when = candidates.pop()
    if when <= config.utc_timestamp():
        raise ValueError("Укажите время в будущем.")
    return when


async def claim_scheduled(
    now: int, *, db: Optional[Database] = None
) -> Optional[Dict[str, Any]]:
    row = await (db or get_db()).write_returning_one(
        """
        UPDATE broadcasts SET status = 'running', started_at = ?
        WHERE id = (SELECT id FROM broadcasts WHERE status = 'scheduled' AND scheduled_at <= ?
                    ORDER BY scheduled_at, id LIMIT 1)
              AND status = 'scheduled'
        RETURNING *
        """,
        (now, now),
    )
    return dict(row) if row else None


async def run_due_broadcast(bot: Bot, *, db: Optional[Database] = None) -> bool:
    database = db or get_db()
    async with SEND_LOCK:
        record = await claim_scheduled(config.utc_timestamp(), db=database)
        if record is None:
            return False
        broadcast_id = record["id"]
        try:
            draft = draft_from_record(record)
            if not draft.has_content:
                raise ValueError("Запланированная рассылка пуста")
            recipients = await analytics.get_active_user_ids(db=database)
            await database.execute(
                "UPDATE broadcasts SET total_recipients = ? WHERE id = ?",
                (len(recipients), broadcast_id),
            )
            if recipients:
                await BroadcastSender(bot, draft, db=database).run(recipients, broadcast_id=broadcast_id)
            else:
                await update_broadcast_result(broadcast_id, BroadcastResult(), db=database)
        except Exception:
            logger.exception("Ошибка запланированной рассылки #%s", broadcast_id)
            await mark_broadcast_failed(broadcast_id, db=database)
        return True


async def scheduled_worker(bot: Bot) -> None:
    while True:
        try:
            if await run_due_broadcast(bot):
                continue
        except Exception:
            logger.exception("Не удалось проверить очередь рассылок")
        await asyncio.sleep(10)
