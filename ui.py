"""UI-слой: кнопки с цветными стилями и Premium-иконками.

Bot API 10.x добавил у InlineKeyboardButton / KeyboardButton поля:
  * ``style`` — 'primary' | 'success' | 'danger' (официально поддерживаемые);
  * ``icon_custom_emoji_id`` — Premium/custom emoji как иконка кнопки.

aiogram 3.29+ эти поля уже знает. Но сервер Telegram может их отвергнуть
(например, если у бота нет доступа к нужному эмодзи). Поэтому здесь есть
механизм мягкой деградации: при отказе бот один раз «понижает» UI и
продолжает работать обычными кнопками, а не падает.

Смысл цветов (единый по всему боту):
  primary — основное/навигационное действие;
  success — позитивное, подтверждающее, продающее;
  danger  — удаление, отклонение, отмена;
  без style — «Назад» и второстепенное, чтобы не конкурировать с главным.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable, Iterable, List, Optional, Sequence, TypeVar

from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Стили — короткие псевдонимы, чтобы не тащить enum по всему коду.
PRIMARY = ButtonStyle.PRIMARY.value
SUCCESS = ButtonStyle.SUCCESS.value
DANGER = ButtonStyle.DANGER.value

VALID_STYLES = frozenset({PRIMARY, SUCCESS, DANGER})


class _Capabilities:
    """Что реально принимает Telegram для этого бота.

    Флаги живут в рантайме: при первом отказе сервера выключаются, и весь
    интерфейс автоматически становится «обычным», не ломая функционал.
    """

    def __init__(self) -> None:
        self.custom_emoji: bool = config.USE_CUSTOM_EMOJI
        self.styles: bool = config.USE_BUTTON_STYLES

    def disable_custom_emoji(self, reason: str) -> None:
        if self.custom_emoji:
            self.custom_emoji = False
            logger.warning(
                "Telegram отверг icon_custom_emoji_id — Premium-иконки на кнопках отключены "
                "до перезапуска. Причина: %s",
                reason,
            )

    def disable_styles(self, reason: str) -> None:
        if self.styles:
            self.styles = False
            logger.warning(
                "Telegram отверг style у кнопок — цветные кнопки отключены "
                "до перезапуска. Причина: %s",
                reason,
            )


CAPS = _Capabilities()

# Подстроки в тексте ошибки Telegram, по которым понимаем, какое поле не зашло.
_ICON_ERROR_MARKERS = ("custom_emoji", "icon_custom_emoji_id", "CUSTOM_EMOJI")
_STYLE_ERROR_MARKERS = ("button_style", "BUTTON_STYLE", "style")


def btn(
    text: str,
    *,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: Optional[str] = None,
    icon: Optional[str] = None,
    **kwargs: Any,
) -> InlineKeyboardButton:
    """Собрать inline-кнопку с опциональным цветом и Premium-иконкой.

    ``icon`` — custom_emoji_id (см. emoji_pack.Emo).
    Поля добавляются только если они разрешены и валидны — иначе кнопка
    остаётся обычной и рабочей.
    """
    if style is not None and style not in VALID_STYLES:
        logger.warning("Неизвестный style=%r для кнопки %r — игнорирую", style, text)
        style = None

    payload: dict[str, Any] = {"text": text}
    if callback_data is not None:
        payload["callback_data"] = callback_data
    if url is not None:
        payload["url"] = url
    payload.update(kwargs)

    if style and CAPS.styles:
        payload["style"] = style
    if icon and CAPS.custom_emoji:
        payload["icon_custom_emoji_id"] = icon

    return InlineKeyboardButton(**payload)


def kb(*rows: Sequence[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    """Клавиатура из готовых строк. Пустые строки отбрасываются."""
    cleaned = [list(row) for row in rows if row]
    return InlineKeyboardMarkup(inline_keyboard=cleaned)


def grid(
    buttons: Iterable[InlineKeyboardButton],
    per_row: int = 2,
) -> List[List[InlineKeyboardButton]]:
    """Разложить кнопки по строкам (по ``per_row`` штук)."""
    items = list(buttons)
    if per_row < 1:
        per_row = 1
    return [items[i : i + per_row] for i in range(0, len(items), per_row)]


def back_button(
    callback_data: str,
    text: str = "◀️ Назад",
) -> InlineKeyboardButton:
    """«Назад» намеренно без style — не должна конкурировать с основным действием."""
    return btn(text, callback_data=callback_data)


def strip_markup(
    markup: Optional[InlineKeyboardMarkup],
    *,
    drop_icons: bool = False,
    drop_styles: bool = False,
) -> Optional[InlineKeyboardMarkup]:
    """Копия клавиатуры без новых полей — для повторной попытки после отказа."""
    if markup is None or not (drop_icons or drop_styles):
        return markup

    rows: List[List[InlineKeyboardButton]] = []
    for row in markup.inline_keyboard:
        new_row: List[InlineKeyboardButton] = []
        for button in row:
            data = button.model_dump(exclude_none=True)
            if drop_icons:
                data.pop("icon_custom_emoji_id", None)
            if drop_styles:
                data.pop("style", None)
            new_row.append(InlineKeyboardButton(**data))
        rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _classify_error(message: str) -> tuple[bool, bool]:
    """Вернуть (проблема_в_иконках, проблема_в_стилях) по тексту ошибки."""
    lowered = message.lower()
    icon_issue = any(marker.lower() in lowered for marker in _ICON_ERROR_MARKERS)
    style_issue = any(marker.lower() in lowered for marker in _STYLE_ERROR_MARKERS)
    # 'style' встречается и в 'icon_custom_emoji_id'-ошибках редко, но если
    # сработали оба маркера — сначала считаем виноватыми иконки.
    if icon_issue:
        style_issue = False
    return icon_issue, style_issue


async def safe_call(
    factory: Callable[[Optional[InlineKeyboardMarkup]], Awaitable[T]],
    markup: Optional[InlineKeyboardMarkup] = None,
    *,
    rebuild: Optional[Callable[[bool, bool], Awaitable[T]]] = None,
) -> T:
    """Выполнить запрос к Telegram, при отказе из-за новых полей — повторить без них.

    ``factory`` получает клавиатуру и возвращает корутину запроса. Такой
    контракт нужен, чтобы можно было пересобрать запрос с «урезанной»
    клавиатурой (корутину нельзя переиспользовать).

    ``rebuild(drop_icons, drop_styles)`` — необязательная полная пересборка
    запроса. Нужна там, где custom emoji есть не только на кнопках, но и в
    тексте (<tg-emoji>): простое обрезание клавиатуры там не помогает.

    Все прочие ошибки пробрасываются наверх — глотать их нельзя.
    """
    try:
        return await factory(markup)
    except TelegramBadRequest as exc:
        icon_issue, style_issue = _classify_error(str(exc))
        if not (icon_issue or style_issue):
            raise
        if markup is None and rebuild is None:
            raise

        if icon_issue:
            CAPS.disable_custom_emoji(str(exc))
        if style_issue:
            CAPS.disable_styles(str(exc))

        logger.info("Повторная отправка без %s", "иконок" if icon_issue else "стилей")

        if rebuild is not None:
            return await rebuild(icon_issue, style_issue)

        degraded = strip_markup(markup, drop_icons=icon_issue, drop_styles=style_issue)
        return await factory(degraded)


_TG_EMOJI_RE = re.compile(r'<tg-emoji\s+emoji-id="\d+">(.*?)</tg-emoji>', re.DOTALL)


def strip_tg_emoji(text: Optional[str]) -> Optional[str]:
    """Заменить <tg-emoji>…</tg-emoji> на обычный символ внутри.

    Используется как fallback, если Telegram отказался принимать custom emoji
    в тексте сообщения.
    """
    if not text:
        return text
    return _TG_EMOJI_RE.sub(r"\1", text)


# ========= ТЕКСТОВОЕ ОФОРМЛЕНИЕ =========

def nbsp_number(value: int) -> str:
    """12430 -> '12 430' (узкий неразрывный пробел, красиво в Telegram)."""
    return f"{value:,}".replace(",", " ")


def title(text: str, icon_id: Optional[str] = None, fallback: str = "") -> str:
    """Заголовок раздела: Premium-эмодзи (если доступен) + жирный текст."""
    from emoji_pack import tg_emoji  # локальный импорт: избегаем цикла

    if icon_id and CAPS.custom_emoji:
        prefix = tg_emoji(icon_id, fallback or None) + " "
    elif fallback:
        prefix = f"{fallback} "
    else:
        prefix = ""
    return f"{prefix}<b>{text}</b>"


def section(header: str, lines: Sequence[str]) -> str:
    """Блок «заголовок + пункты» с единым отступом."""
    body = "\n".join(f"• {line}" for line in lines)
    return f"{header}\n{body}" if body else header


def kv(label: str, value: Any) -> str:
    """Строка 'Подпись: значение' с форматированием чисел."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = nbsp_number(value)
    return f"{label}: <b>{value}</b>"
