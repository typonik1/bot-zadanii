"""Проверка прав администратора.

Единая точка истины вместо двух копий логики. Здесь же исправлена старая
ошибка: в прежнем ``is_admin`` множество ADMINS содержало только строки, из-за
чего ``{aid for aid in ADMINS if isinstance(aid, int)}`` всегда было пустым и
администраторы по числовому ID никогда не распознавались.
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional

import analytics
import config

logger = logging.getLogger(__name__)


def is_admin(user: Any) -> bool:
    """Является ли пользователь администратором (по username или по ID)."""
    if user is None:
        return False
    if getattr(user, "is_bot", False):
        return False

    user_id = getattr(user, "id", None)
    if user_id is not None and int(user_id) in config.ADMIN_IDS:
        return True

    username = getattr(user, "username", None)
    if username:
        if f"@{username}".lower() in config.ADMIN_USERNAMES:
            return True

    return False


def admin_label(user: Any) -> str:
    """Подпись администратора для истории рассылок и логов."""
    username = getattr(user, "username", None)
    if username:
        return f"@{username}"
    first = getattr(user, "first_name", "") or ""
    return f"{first} ({getattr(user, 'id', '?')})".strip()


async def resolve_admin_chat_ids(db: Optional[Any] = None) -> List[int]:
    """Числовые chat_id всех админов.

    ID из конфига берём напрямую; username-ы разрешаем одним SQL-запросом
    вместо перебора всего users.json (как было раньше).
    """
    chat_ids = set(config.ADMIN_IDS)

    usernames = [u.lstrip("@") for u in config.ADMIN_USERNAMES]
    if usernames:
        try:
            found = await analytics.find_user_ids_by_usernames(usernames, db=db)
            chat_ids.update(found.values())
        except Exception:
            logger.exception("Не удалось определить chat_id админов по username")

    return sorted(chat_ids)
