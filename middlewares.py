"""Middleware централизованного учёта активности.

Регистрируется как **outer**-middleware на ``dp.update``. Это принципиально:
на один Update приходится ровно один вызов, поэтому одно действие
пользователя не может быть посчитано дважды — даже если внутри его обработают
несколько роутеров или сработает fallback-хендлер.

Дополнительно ловим ``my_chat_member``: когда пользователь блокирует бота,
Telegram присылает статус ``kicked`` — сразу помечаем его недоступным для
рассылки, не дожидаясь следующей рассылки.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Router
from aiogram.types import ChatMemberUpdated, TelegramObject, Update, User

import analytics
from analytics import EventType, UserProfile

logger = logging.getLogger(__name__)


class _RecentUpdateIds:
    """Небольшой LRU-набор для защиты от повторной доставки одного апдейта.

    Telegram может переслать апдейт повторно (например, если бот не успел
    подтвердить его до перезапуска). Такой апдейт не должен ещё раз попасть
    в статистику.
    """

    def __init__(self, capacity: int = 2048) -> None:
        self._capacity = capacity
        self._seen: "OrderedDict[int, None]" = OrderedDict()

    def add_if_new(self, update_id: Optional[int]) -> bool:
        """True — апдейт новый; False — уже видели."""
        if update_id is None:
            return True
        if update_id in self._seen:
            self._seen.move_to_end(update_id)
            return False
        self._seen[update_id] = None
        if len(self._seen) > self._capacity:
            self._seen.popitem(last=False)
        return True


def detect_event_type(update: Update) -> Optional[str]:
    """Определить тип события. None — событие не подлежит учёту."""
    message = update.message or update.edited_message
    if message is not None:
        text = message.text or message.caption or ""
        # /start и /start@botname
        if text.startswith("/start"):
            return EventType.START
        if message.photo:
            return EventType.PHOTO
        return EventType.MESSAGE

    if update.callback_query is not None:
        return EventType.CALLBACK

    # Прочие типы апдейтов (my_chat_member, poll и т.п.) в «взаимодействия»
    # не попадают: это не осознанные действия пользователя в боте.
    return None


def extract_user(update: Update, data: Dict[str, Any]) -> Optional[User]:
    """Пользователь-инициатор апдейта.

    aiogram сам кладёт ``event_from_user`` (UserContextMiddleware выполняется
    раньше нашего), но подстраховываемся ручным разбором.
    """
    user = data.get("event_from_user")
    if isinstance(user, User):
        return user

    message = update.message or update.edited_message
    if message is not None:
        return message.from_user
    if update.callback_query is not None:
        return update.callback_query.from_user
    return None


class ActivityMiddleware(BaseMiddleware):
    """Обновляет профиль пользователя и его суточную активность."""

    def __init__(self) -> None:
        super().__init__()
        self._recent = _RecentUpdateIds()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if isinstance(event, Update):
            try:
                await self._track(event, data)
            except Exception:
                # Учёт статистики никогда не должен блокировать обработку.
                logger.exception("Сбой в ActivityMiddleware — апдейт обработан без учёта")

        return await handler(event, data)

    async def _track(self, update: Update, data: Dict[str, Any]) -> None:
        event_type = detect_event_type(update)
        if event_type is None:
            return

        user = extract_user(update, data)
        if user is None:
            return

        # События от ботов (в т.ч. от самого себя) не считаем.
        if getattr(user, "is_bot", False):
            return

        if not self._recent.add_if_new(update.update_id):
            logger.debug("Повторная доставка апдейта %s — учёт пропущен", update.update_id)
            return

        await analytics.track_event(UserProfile.from_telegram(user), event_type)


# ========= Реакция на блокировку/разблокировку бота =========

activity_router = Router(name="activity")


@activity_router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated) -> None:
    """Пользователь заблокировал бота или вернулся — обновляем доступность.

    Работает только для приватных чатов: в группах/каналах статус бота
    к рассылочной базе пользователей не относится.
    """
    if event.chat.type != "private":
        return

    user_id = event.chat.id
    status = event.new_chat_member.status

    if status in {"kicked", "left"}:
        await analytics.mark_inactive(user_id, reason=f"my_chat_member:{status}")
        logger.info("Пользователь %s заблокировал бота (%s)", user_id, status)
    elif status == "member":
        await analytics.mark_active(user_id)
        logger.info("Пользователь %s разблокировал бота", user_id)
