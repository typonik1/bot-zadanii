"""Подстановка Premium-эмодзи в уже готовые сообщения и кнопки.

Зачем отдельный модуль. В bot.py 36 клавиатур собраны вручную и 221 место
отправки — править каждое означало бы 250+ точек риска в живом боте. Вместо
этого здесь одна точка входа: session-middleware перехватывает исходящий
запрос к Telegram и подменяет эмодзи прямо перед отправкой.

Что делает:
  * у inline-кнопки, текст которой начинается с известного эмодзи, переносит
    его в ``icon_custom_emoji_id`` и убирает символ из подписи;
  * в тексте и подписи оборачивает известные эмодзи в ``<tg-emoji>``.

Главное свойство — безопасность. ``icon_custom_emoji_id`` работает только у
ботов, чей владелец имеет Telegram Premium (либо куплен username на Fragment).
Если Telegram отвергнет поле, запрос повторяется исходным, неизменённым — и
подстановка отключается до перезапуска. Данные (data/, БД) не затрагиваются
вообще: модуль видит только исходящие сообщения.

Аварийные выключатели (переменные окружения, см. config.py):
  USE_CUSTOM_EMOJI=0  — выключить иконки на кнопках;
  USE_PREMIUM_TEXT=0  — выключить <tg-emoji> в тексте.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

from aiogram.client.default import Default
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

import config
import emoji_pack
from emoji_pack import Emo

logger = logging.getLogger(__name__)

# ========= СООТВЕТСТВИЕ unicode -> custom_emoji_id =========
#
# Заполнено только тем, что реально есть в паках. Остальные эмодзи бота
# (📝 📊 🗑 🔗 и др.) в паке ReactionsEmojiVK отсутствуют — они остаются
# обычными unicode-символами и выглядят как раньше. Это осознанно: лучше
# честный unicode, чем чужая картинка «по смыслу».

# Из пака ReactionsEmojiVK (t.me/addemoji/ReactionsEmojiVK) — см. emoji_pack.py.
_FROM_PACK: Dict[str, str] = {
    "✅": Emo.SUCCESS,
    "🔥": Emo.FIRE,
    "👍": Emo.APPROVE,
    "❤️": Emo.HEART,
    "❤": Emo.HEART,
    "👏": Emo.DONE,
    "👌": Emo.OK,
    "👎": Emo.REJECT,
    "🏆": Emo.PREMIUM,
    "😍": Emo.LOVE,
    "🥳": Emo.CELEBRATE,
    "🤝": Emo.SUPPORT,
    "👀": Emo.PREVIEW,
    "💯": Emo.STATS,
    "⚡️": Emo.FAST,
    "🤔": Emo.THINK,
    "🙏": Emo.PLEASE,
    "😎": Emo.PROFILE,
    "😂": Emo.FUN,
    "😴": Emo.IDLE,
}

# Со скриншотов выгрузки ID Explorer — интерфейсные эмодзи из других паков.
# Именно они закрывают самые частые кнопки бота (❌ 52 раза, ◀️ 21, ➕ 6).
_FROM_SCREENSHOTS: Dict[str, str] = {
    "❌": "5210952531676504517",   # красный крест
    "➕": "5246841673538900394",   # зелёный плюс
    "◀️": "5974120159491657171",  # стрелка влево (кнопки «Назад»)
    "⬅️": "5974120159491657171",
    "🎯": "5310278924616356636",   # мишень с курсором
}

EMOJI_TO_ID: Dict[str, str] = {**_FROM_PACK, **_FROM_SCREENSHOTS}

# Длинные последовательности проверяем первыми: "❤️" (с variation selector)
# должно сматчиться раньше, чем "❤".
_SORTED_EMOJI = sorted(EMOJI_TO_ID, key=len, reverse=True)
_EMOJI_RE = re.compile("|".join(re.escape(e) for e in _SORTED_EMOJI))
_LEADING_EMOJI_RE = re.compile(rf"^\s*({'|'.join(re.escape(e) for e in _SORTED_EMOJI)})\s*")

# Не трогаем то, что уже размечено, иначе получится <tg-emoji> внутри <tg-emoji>.
_ALREADY_WRAPPED_RE = re.compile(r"<tg-emoji\b", re.IGNORECASE)


class _State:
    """Что Telegram реально принимает у этого бота.

    Флаги гаснут при первом отказе сервера и не зажигаются до перезапуска —
    чтобы бот не долбил API заведомо неподходящим полем на каждой отправке.
    """

    def __init__(self) -> None:
        self.icons: bool = config.USE_CUSTOM_EMOJI
        self.text: bool = getattr(config, "USE_PREMIUM_TEXT", True)

    def disable_all(self, reason: str) -> None:
        if self.icons or self.text:
            self.icons = False
            self.text = False
            logger.warning(
                "Telegram отверг Premium-эмодзи — оформление понижено до обычных "
                "эмодзи до перезапуска. Нужен Telegram Premium у владельца бота "
                "либо username с Fragment. Причина: %s",
                reason,
            )


STATE = _State()

# Маркеры в тексте ошибки Telegram, по которым понимаем: виноваты эмодзи.
_EMOJI_ERROR_MARKERS = (
    "custom_emoji",
    "CUSTOM_EMOJI",
    "custom emoji",
    "premium",
    "PREMIUM",
    "tg-emoji",
    "unsupported start tag",
    "entity",
)


def _is_emoji_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker.lower() in lowered for marker in _EMOJI_ERROR_MARKERS)


def wrap_text(text: Optional[str]) -> Optional[str]:
    """Обернуть известные эмодзи в ``<tg-emoji>`` (требует ParseMode.HTML).

    Клиенты без поддержки Premium-эмодзи покажут символ внутри тега, поэтому
    fallback не теряется.
    """
    if not text or not STATE.text:
        return text
    if _ALREADY_WRAPPED_RE.search(text):
        return text

    def _sub(match: re.Match[str]) -> str:
        char = match.group()
        return emoji_pack.tg_emoji(EMOJI_TO_ID[char], char)

    return _EMOJI_RE.sub(_sub, text)


def _convert_button(button: Any) -> Any:
    """Перенести ведущий эмодзи из подписи кнопки в иконку.

    Возвращает копию — исходная кнопка остаётся нетронутой, чтобы при откате
    можно было отправить запрос ровно в первоначальном виде.
    """
    if getattr(button, "icon_custom_emoji_id", None):
        return button  # иконка уже задана явно — не вмешиваемся

    text = getattr(button, "text", None)
    if not text:
        return button

    match = _LEADING_EMOJI_RE.match(text)
    if not match:
        return button

    stripped = text[match.end():].strip()
    if not stripped:
        # Подпись состоит только из эмодзи. Telegram требует непустой text,
        # поэтому оставляем кнопку как есть.
        return button

    return button.model_copy(
        update={"text": stripped, "icon_custom_emoji_id": EMOJI_TO_ID[match.group(1)]}
    )


def convert_markup(markup: Optional[Any]) -> Optional[Any]:
    """Пересобрать клавиатуру с иконками. Не-inline разметку возвращает как есть."""
    if markup is None or not STATE.icons:
        return markup
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup

    rows = [[_convert_button(btn) for btn in row] for row in markup.inline_keyboard]
    return markup.model_copy(update={"inline_keyboard": rows})


# Поля исходящих методов, в которых имеет смысл искать эмодзи.
_TEXT_FIELDS = ("text", "caption")


def _parse_mode_name(value: Any) -> Optional[str]:
    """Имя разметки строкой, независимо от версии Python.

    ``ParseMode`` — строковый enum, но ``str()`` от него на Python 3.10 даёт
    ``'ParseMode.HTML'``, а на 3.11+ — ``'HTML'``. Берём ``.value``, чтобы
    результат не зависел от версии интерпретатора на хостинге.
    """
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _resolve_parse_mode(method: Any, bot: Any) -> Optional[str]:
    """Определить действующий parse_mode запроса.

    aiogram не подставляет значение по умолчанию в сам метод: в поле лежит
    sentinel ``Default('parse_mode')``, а реальное значение берётся из
    ``bot.default`` уже при сериализации. Поэтому sentinel нужно разрешить
    самостоятельно, иначе HTML-разметка ошибочно считается выключенной.
    """
    value = getattr(method, "parse_mode", None)

    if isinstance(value, Default):
        default_props = getattr(bot, "default", None)
        resolved = getattr(default_props, value.name, None) if default_props else None
        return _parse_mode_name(resolved)

    return _parse_mode_name(value)


def _decorate(method: Any, bot: Any) -> Any:
    """Копия метода с подставленными Premium-эмодзи.

    Требует HTML-разметки: у бота она включена глобально через
    DefaultBotProperties, но если конкретный вызов просит иное — текст не
    трогаем, иначе теги приедут получателю как обычные символы.
    """
    update: Dict[str, Any] = {}

    parse_mode = _resolve_parse_mode(method, bot)
    html_ok = parse_mode is not None and parse_mode.upper() == "HTML"

    if html_ok:
        for field in _TEXT_FIELDS:
            value = getattr(method, field, None)
            if isinstance(value, str):
                # entities и parse_mode взаимоисключающи. Если вызов передаёт
                # готовые entities, Telegram игнорирует разметку — теги уехали
                # бы получателю сырым текстом. Проверяем "не None", а не
                # "непустой": при entities=[] поведение неоднозначно, а цена
                # ошибки — видимый мусор в сообщении.
                if (
                    getattr(method, f"{field}_entities", None) is not None
                    or getattr(method, "entities", None) is not None
                ):
                    continue
                wrapped = wrap_text(value)
                if wrapped != value:
                    update[field] = wrapped

    markup = getattr(method, "reply_markup", None)
    if markup is not None:
        converted = convert_markup(markup)
        if converted is not markup:
            update["reply_markup"] = converted

    if not update:
        return method
    return method.model_copy(update=update)


async def middleware(make_request, bot, method):  # noqa: ANN001 - сигнатура aiogram
    """Session-middleware: подставляет эмодзи, при отказе откатывается.

    Регистрация:  ``bot.session.middleware(emoji_map.middleware)``
    """
    if not (STATE.icons or STATE.text):
        return await make_request(bot, method)

    try:
        decorated = _decorate(method, bot)
    except Exception:  # подстраховка: оформление не должно ломать отправку
        logger.exception("Не удалось подставить Premium-эмодзи — отправляю как есть")
        return await make_request(bot, method)

    if decorated is method:
        return await make_request(bot, method)

    try:
        return await make_request(bot, decorated)
    except TelegramBadRequest as exc:
        if not _is_emoji_error(str(exc)):
            raise
        STATE.disable_all(str(exc))
        # Повтор исходным методом: пользователь получит сообщение, просто с
        # обычными эмодзи.
        return await make_request(bot, method)


def coverage() -> Dict[str, int]:
    """Сколько эмодзи покрыто (для диагностики из консоли)."""
    return {
        "из_пака": len(_FROM_PACK),
        "со_скриншотов": len(_FROM_SCREENSHOTS),
        "всего": len(EMOJI_TO_ID),
    }
