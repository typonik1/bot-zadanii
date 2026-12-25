"""Визуальный слой: цветные кнопки + Premium-эмодзи как иконки.

Реализует пп. 16.1–16.7 задания: ``style`` по смыслу действия и
``icon_custom_emoji_id`` вместо unicode-эмодзи в подписи.

Почему централизованно, а не правкой каждой кнопки. В bot.py 36 клавиатур
собраны вручную и 221 точка отправки. Правка каждой — 250+ мест риска в живом
боте с 7571 пользователем. Здесь одна точка входа: session-middleware
перехватывает исходящий запрос и дооформляет кнопки перед отправкой.

Что делает:
  * ``style`` по смыслу действия (danger — удаление, success — подтверждение,
    primary — навигация, «Назад» — без стиля, чтобы не спорил с главным);
  * ведущий эмодзи подписи переносит в ``icon_custom_emoji_id``, оставляя
    текст чистым (п. 16.4);
  * в тексте сообщений оборачивает эмодзи в ``<tg-emoji>``.

Безопасность. ``icon_custom_emoji_id`` требует Premium у владельца бота, а
``style`` — свежего Bot API. Если Telegram отвергнет любое из полей, запрос
повторяется исходным, неизменённым, и оформление гаснет до перезапуска.
Данные (data/, БД) не затрагиваются: слой видит только исходящие сообщения.

Аварийные выключатели (переменные окружения, см. config.py):
  USE_CUSTOM_EMOJI=0   — выключить иконки на кнопках;
  USE_BUTTON_STYLES=0  — выключить цвета;
  USE_PREMIUM_TEXT=0   — выключить <tg-emoji> в тексте.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional, Tuple

from aiogram.client.default import Default
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

import config
import emoji_pack
from emoji_pack import Emo

logger = logging.getLogger(__name__)

# ========= 1. ЭМОДЗИ: unicode -> custom_emoji_id =========
#
# Только реальные ID из присланных паков. Эмодзи, которых в паках нет
# (🔄 📝 🗑 🔗 ✏️ 🖼 …), остаются обычными unicode — осознанно: лучше честный
# символ, чем чужая картинка «по смыслу».

# Пак ReactionsEmojiVK (t.me/addemoji/ReactionsEmojiVK), см. emoji_pack.py.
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
    "💔": Emo.DELETE,
    "😱": Emo.WARNING,
    "🤯": Emo.WOW,
    "🫡": Emo.SALUTE,
}

# Интерфейсные эмодзи из других паков — присланы отдельно (HTML-выгрузка
# ID Explorer + скриншоты). Именно они закрывают самые частые кнопки.
_FROM_USER: Dict[str, str] = {
    "❌": "5210952531676504517",   # красный крест
    "➕": "5246841673538900394",   # зелёный плюс
    "◀️": "5462931610028510371",  # стрелка влево — подтверждена явно
    "⬅️": "5462931610028510371",
    "🎯": "5310278924616356636",   # мишень с курсором
    "❗️": "5352746835389737564",  # восклицание
    "❗": "5352746835389737564",
    "📊": "5244762037489272490",   # график/статистика
    "🗓": "5274055917766202507",   # календарь (таймеры)
    "💵": "5197434882321567830",   # деньги (оплата)
}

# Пак MadEmoji (t.me/addemoji/MadEmoji, 160 шт). Пак мемный, поэтому взято
# только то, что совпадает с интерфейсом бота ровно по смыслу — подставлять
# «похожую» картинку в админку хуже, чем оставить обычный unicode.
_FROM_MAD: Dict[str, str] = {
    "💡": "5388906096335272835",   # подсказка
    "💰": "5389080948748858651",   # деньги / цена
    "🌈": "5307495154448351674",   # категория «Y. аой и Yu .ри»
    "⚡️": "5307513983584973446",  # быстрое действие (вариант ярче)
    "💯": "5307495098613773492",   # статистика / результат
    "💔": "5388957919410663079",   # удаление
    "🤝": "5427127139151397446",   # поддержка
}

# Пак NewsEmoji (t.me/addemoji/NewsEmoji, 100 шт) — интерфейсный, закрывает
# основную массу админских кнопок.
_FROM_NEWS: Dict[str, str] = {
    "🔗": "5271604874419647061",   # ссылки (16 вхождений — самое частое)
    "🔄": "5375338737028841420",   # обновить / пересчитать
    "🗑": "5445267414562389170",   # очистить / удалить
    "💎": "5427168083074628963",   # премиум
    "⚠️": "5447644880824181073",  # предупреждение
    "⚠": "5447644880824181073",
    "💬": "5443038326535759644",   # сообщения / взаимодействия
    "🚫": "5240241223632954241",   # блокировка
    "🆕": "5382357040008021292",   # новое
    "🔒": "5296369303661067030",   # закрытый доступ
    "🎮": "5361741454685256344",   # игры
    "✏️": "5395444784611480792",  # редактировать
    "✏": "5395444784611480792",
    "🎉": "5461151367559141950",   # успех / поздравление
    "⭐️": "5438496463044752972",  # избранное
    "⭐": "5438496463044752972",
    "📢": "5424818078833715060",   # рассылка (📣 из пака — тот же смысл)
    "📋": "5397782960512444700",   # заявки (📌 из пака)
    "🎛": "5341715473882955310",   # настройки (⚙️ из пака)
    "🔑": "5296369303661067030",   # ключ/доступ — та же иконка замка
}

# Пак FinanceEmoji (t.me/addemoji/FinanceEmoji, 60 шт) — оплата и медиа.
_FROM_FINANCE: Dict[str, str] = {
    "💳": "5445353829304387411",   # способ оплаты
    "🖼": "5262517101578443800",   # изображение рассылки
    "📸": "5262517101578443800",   # скриншот — та же картинка
    "💻": "5193177581888755275",   # техническое
    "🚀": "5195033767969839232",   # запуск
    "📝": "5197269100878907942",   # текст / заполнить (✍️ из пака)
}

# Присланы отдельно под конкретные кнопки, которых не нашлось в паках выше:
# эмодзи категорий из data/categories.json и бесплатный доступ.
_FROM_CATEGORIES: Dict[str, str] = {
    "🎌": "5431538972507522948",   # категория «Аниме / Комиксы»
    "🐾": "5789919513361256220",   # категория «Фуры тут»
    "🔞": "5296739315093619710",   # категория «Боку но аниме»
    "🌟": "5442915851248358199",   # категория «Во всех сразу»
    "🎁": "5203996991054432397",   # бесплатный доступ
}

# Порядок важен: _FROM_USER последним — его ID подтверждены явно и должны
# перекрывать совпадения из паков (например, ❌ и 🗓).
EMOJI_TO_ID: Dict[str, str] = {
    **_FROM_PACK,
    **_FROM_MAD,
    **_FROM_NEWS,
    **_FROM_FINANCE,
    **_FROM_CATEGORIES,
    **_FROM_USER,
}

# Длинные последовательности первыми: "❤️" (с variation selector) должно
# сматчиться раньше, чем "❤".
_SORTED = sorted(EMOJI_TO_ID, key=len, reverse=True)
_ALT = "|".join(re.escape(e) for e in _SORTED)
_EMOJI_RE = re.compile(_ALT)
_LEADING_EMOJI_RE = re.compile(rf"^\s*({_ALT})\s*")

# Не трогаем уже размеченное, иначе <tg-emoji> попадёт внутрь <tg-emoji>.
_ALREADY_WRAPPED_RE = re.compile(r"<tg-emoji\b", re.IGNORECASE)


# ========= 2. ЦВЕТА: смысл действия -> style =========
#
# Порядок проверки важен: danger вперёд, иначе «Отменить рассылку» уедет в
# success по слову «рассылка», а «Очистить всё» — в primary.
#
# Ключи — по подстроке в нижнем регистре, т.к. подписи в боте написаны
# по-разному («Удалить», «удалить категорию», «🗑 Очистить все»).

DANGER = (
    "удалить", "удали", "очистить", "очистка", "отклонить", "отклонён",
    "отклонен", "отмена", "отменить", "заблокировать", "блокировать",
    "разблокировать", "сбросить", "сброс", "снять", "бан", "нет, ", "нельзя",
)

SUCCESS = (
    "купить", "оплатить", "оплата", "подтвердить", "подтверждаю", "сохранить",
    "принять", "одобрить", "отправить", "начать рассылку", "да, ", "готово",
    "выдать", "выдача", "добавить", "создать", "применить", "всё сразу",
    "все сразу", "во всех сразу",
)

PRIMARY = (
    "статистик", "пересчитать", "обновить", "управление", "категори", "заявки",
    "рассылка", "история", "предпросмотр", "просмотр", "редактировать",
    "изменить", "ссылк", "настройк", "открыть", "подробнее", "далее",
    "следующ", "выбрать", "бесплатн", "доступ", "таймер", "контент", "игры",
    "способы", "иконка",
)

# «Назад» и «Главное меню» — намеренно без стиля (п. 16.6): навигация не должна
# конкурировать с основным действием на экране.
NEUTRAL = ("назад", "главное меню", "в меню", "меню бота", "закрыть")


def _pick_style(text: str) -> Optional[str]:
    """Определить style по смыслу подписи. None — оставить кнопку обычной."""
    low = text.lower()

    for word in NEUTRAL:
        if word in low:
            return None
    for word in DANGER:
        if word in low:
            return "danger"
    for word in SUCCESS:
        if word in low:
            return "success"
    for word in PRIMARY:
        if word in low:
            return "primary"
    return None


# Подписи категорий и товаров приходят из data/categories.json («🎌 Аниме /
# Комиксы»), поэтому по тексту цвет не подобрать — тут решает callback_data.
# Порядок важен: более длинный префикс первым.
_CALLBACK_STYLES: Tuple[Tuple[str, Optional[str]], ...] = (
    ("cat:all", "success"),             # «Во всех сразу» — продающее действие
    ("cat:boku_no_anime", "danger"),   # 18+ — красный акцент
    ("cat:asiatki_tyanki", None),       # нейтральная категория
    ("cat:fury_tut", None),             # нейтральная категория
    ("buyall:", "success"),
    ("buy:", "success"),
    ("cat:", "primary"),      # выбор категории — навигация
    ("item:", "primary"),
)


def _pick_style_by_callback(callback_data: Optional[str]) -> Optional[str]:
    if not callback_data:
        return None
    for prefix, style in _CALLBACK_STYLES:
        if callback_data.startswith(prefix):
            return style
    return None


# ========= 3. Состояние возможностей =========


class _State:
    """Что Telegram реально принимает у этого бота.

    Флаги гаснут при первом отказе сервера и не зажигаются до перезапуска —
    чтобы бот не долбил API заведомо неподходящим полем на каждой отправке.
    """

    def __init__(self) -> None:
        self.icons: bool = config.USE_CUSTOM_EMOJI
        self.styles: bool = config.USE_BUTTON_STYLES
        self.text: bool = getattr(config, "USE_PREMIUM_TEXT", True)

    @property
    def anything_on(self) -> bool:
        return self.icons or self.styles or self.text

    def disable_emoji(self, reason: str) -> None:
        if self.icons or self.text:
            self.icons = False
            self.text = False
            logger.warning(
                "Telegram отверг Premium-эмодзи — иконки и <tg-emoji> отключены до "
                "перезапуска. Нужен Telegram Premium у владельца бота либо username "
                "с Fragment. Причина: %s",
                reason,
            )

    def disable_styles(self, reason: str) -> None:
        if self.styles:
            self.styles = False
            logger.warning(
                "Telegram отверг style у кнопок — цвета отключены до перезапуска. "
                "Причина: %s",
                reason,
            )


STATE = _State()

_EMOJI_ERRORS = (
    "custom_emoji", "custom emoji", "premium", "tg-emoji",
    "unsupported start tag", "entity",
)
_STYLE_ERRORS = ("button_style", "style")


def _classify(message: str) -> Tuple[bool, bool]:
    """(виноваты_эмодзи, виноваты_стили) по тексту ошибки Telegram."""
    low = message.lower()
    emoji_bad = any(m in low for m in _EMOJI_ERRORS)
    style_bad = any(m in low for m in _STYLE_ERRORS)
    # 'style' — частая подстрока; если сработали оба, считаем виноватыми эмодзи.
    if emoji_bad:
        style_bad = False
    return emoji_bad, style_bad


# ========= 4. Преобразования =========


def wrap_text(text: Optional[str]) -> Optional[str]:
    """Обернуть известные эмодзи в ``<tg-emoji>`` (требует ParseMode.HTML)."""
    if not text or not STATE.text:
        return text
    if _ALREADY_WRAPPED_RE.search(text):
        return text

    def _sub(match: "re.Match[str]") -> str:
        char = match.group()
        return emoji_pack.tg_emoji(EMOJI_TO_ID[char], char)

    return _EMOJI_RE.sub(_sub, text)


def _convert_button(button: Any) -> Any:
    """Навесить на кнопку иконку и цвет. Возвращает копию.

    Исходная кнопка остаётся нетронутой — чтобы при отказе Telegram можно было
    отправить запрос ровно в первоначальном виде.
    """
    text = getattr(button, "text", None)
    if not text:
        return button

    update: Dict[str, Any] = {}

    # --- иконка из ведущего эмодзи ---
    if STATE.icons and not getattr(button, "icon_custom_emoji_id", None):
        match = _LEADING_EMOJI_RE.match(text)
        if match:
            stripped = text[match.end():].strip()
            # Telegram требует непустой text: подпись из одного эмодзи не трогаем.
            if stripped:
                update["text"] = stripped
                update["icon_custom_emoji_id"] = EMOJI_TO_ID[match.group(1)]

    # --- цвет по смыслу ---
    if STATE.styles and not getattr(button, "style", None):
        # Текст важнее: у кнопки «Отмена» с callback_data 'cat:...' решает слово.
        style = _pick_style(text) or _pick_style_by_callback(
            getattr(button, "callback_data", None)
        )
        if style:
            update["style"] = style

    if not update:
        return button
    return button.model_copy(update=update)


def convert_markup(markup: Optional[Any]) -> Optional[Any]:
    """Пересобрать клавиатуру. Не-inline разметку возвращает как есть."""
    if markup is None or not (STATE.icons or STATE.styles):
        return markup
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup

    rows = [[_convert_button(b) for b in row] for row in markup.inline_keyboard]
    return markup.model_copy(update={"inline_keyboard": rows})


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
    ``bot.default`` при сериализации. Sentinel нужно разрешить самостоятельно,
    иначе HTML ошибочно считается выключенным.
    """
    value = getattr(method, "parse_mode", None)
    if isinstance(value, Default):
        props = getattr(bot, "default", None)
        return _parse_mode_name(getattr(props, value.name, None) if props else None)
    return _parse_mode_name(value)


def _decorate(method: Any, bot: Any) -> Any:
    """Копия метода с оформлением. Тот же объект, если менять нечего."""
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
    """Session-middleware: оформляет запрос, при отказе откатывается.

    Регистрация:  ``bot.session.middleware(visual.middleware)``
    """
    if not STATE.anything_on:
        return await make_request(bot, method)

    try:
        decorated = _decorate(method, bot)
    except Exception:  # оформление не должно ломать отправку
        logger.exception("Не удалось оформить сообщение — отправляю как есть")
        return await make_request(bot, method)

    if decorated is method:
        return await make_request(bot, method)

    try:
        return await make_request(bot, decorated)
    except TelegramBadRequest as exc:
        emoji_bad, style_bad = _classify(str(exc))
        if not (emoji_bad or style_bad):
            raise  # чужие ошибки (блокировки и пр.) должны дойти до bot.py

        if emoji_bad:
            STATE.disable_emoji(str(exc))
        if style_bad:
            STATE.disable_styles(str(exc))

        # Повтор исходным методом: сообщение дойдёт, просто без оформления.
        return await make_request(bot, method)


def report() -> str:
    """Сводка для диагностики из консоли."""
    return (
        f"эмодзи в карте: {len(EMOJI_TO_ID)} | "
        f"ReactionsEmojiVK {len(_FROM_PACK)}, MadEmoji {len(_FROM_MAD)}, "
        f"NewsEmoji {len(_FROM_NEWS)}, FinanceEmoji {len(_FROM_FINANCE)}, "
        f"категории {len(_FROM_CATEGORIES)}, свои {len(_FROM_USER)} | "
        f"icons={STATE.icons} styles={STATE.styles} text={STATE.text}"
    )
