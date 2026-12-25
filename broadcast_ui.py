"""Конструктор рассылки: обработчики Telegram поверх broadcast.py.

Разделение ответственности:
  * ``broadcast.py`` — данные и логика: черновик, entities, валидация URL,
    движок отправки с rate-limit, история в БД;
  * этот модуль — только диалог с администратором (меню, FSM, превью).

Так сделано, чтобы движок отправки можно было тестировать без Telegram,
а UI менять без риска для логики доставки 5000+ сообщений.

Что закрывает по заданию:
  п.2  меню конструктора и родное форматирование Telegram (entities);
  п.3  картинка + подпись, замена картинки, альбом как доп. возможность;
  п.4  конструктор inline-кнопок: добавить/изменить/удалить/переставить;
  п.5  обязательный предпросмотр и подтверждение перед отправкой;
  п.6  массовая отправка через BroadcastSender (очередь, лимиты, retry);
  п.7  история рассылок;
  п.8  черновик как сущность, сброс после отправки/отмены.

Черновик живёт в FSM администратора, а его копия — в БД (``save_draft``),
чтобы перезапуск бота во время создания не терял работу.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from html import escape
from secrets import token_hex
from typing import Any, Dict, List, Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
)

import access
import analytics
import broadcast as bc
import config
import emoji_pack
import ui
from emoji_pack import Emo

logger = logging.getLogger(__name__)

router = Router(name="broadcast_ui")

# Ключ черновика в FSM. Хранится как dict, чтобы FSM-storage мог его
# сериализовать (BroadcastDraft — dataclass, не JSON-совместим напрямую).
DRAFT_KEY = "broadcast_draft"
_PLAN_CONFIRM_LOCK = asyncio.Lock()


class BroadcastUI(StatesGroup):
    """Состояния конструктора.

    ``menu`` — не «ожидание ввода», а признак того, что у администратора
    открыт активный черновик: по нему фильтруются кнопки конструктора.
    """

    menu = State()
    waiting_text = State()
    waiting_media = State()
    waiting_button_text = State()
    waiting_button_url = State()
    waiting_button_icon = State()
    waiting_template_name = State()
    waiting_schedule = State()


# ========= работа с черновиком в FSM =========


async def _get_draft(state: FSMContext) -> bc.BroadcastDraft:
    data = await state.get_data()
    return bc.BroadcastDraft.from_state(data.get(DRAFT_KEY))


async def _put_draft(state: FSMContext, draft: bc.BroadcastDraft) -> None:
    """Сохранить черновик в FSM и продублировать в БД.

    Ошибка записи в БД не должна ломать работу администратора: черновик в FSM
    уже обновлён, а восстановление после перезапуска — приятный бонус, а не
    критичный путь.
    """
    await state.update_data(**{DRAFT_KEY: draft.to_state()}, bcu_send_confirm=None, bcu_plan=None)
    try:
        await bc.save_draft(draft)
    except Exception:
        logger.exception("Не удалось сохранить черновик рассылки в БД")


async def _drop_draft(state: FSMContext, admin_id: int) -> None:
    await state.update_data(**{DRAFT_KEY: None}, bcu_send_confirm=None, bcu_plan=None)
    await state.set_state(None)
    try:
        await bc.delete_draft(admin_id)
    except Exception:
        logger.exception("Не удалось удалить черновик рассылки из БД")


# ========= меню конструктора =========


def _menu_markup(draft: bc.BroadcastDraft) -> InlineKeyboardMarkup:
    """Клавиатура конструктора. Состав зависит от наполнения черновика."""
    rows = [
        [
            ui.btn(
                "Изменить текст" if draft.text else "Добавить текст",
                callback_data="bcu:text",
                style=ui.PRIMARY,
                icon=Emo.SAVE if draft.text else None,
            )
        ],
        [
            ui.btn(
                "Заменить фото/видео" if draft.media else "Добавить фото/видео",
                callback_data="bcu:photo",
                style=ui.PRIMARY,
            )
        ],
        [ui.btn("Кнопки", callback_data="bcu:buttons", style=ui.PRIMARY)],
    ]

    if draft.media:
        rows.append([ui.btn("Убрать фото/видео", callback_data="bcu:photo_clear", style=ui.DANGER)])

    if draft.has_content:
        rows.append(
            [ui.btn("Предпросмотр", callback_data="bcu:preview", style=ui.PRIMARY, icon=Emo.PREVIEW)]
        )
        rows.append(
            [ui.btn("Начать рассылку", callback_data="bcu:send", style=ui.SUCCESS, icon=Emo.FIRE)]
        )
        rows.append([ui.btn("Запланировать", callback_data="bcu:plan", style=ui.PRIMARY),
                     ui.btn("Сохранить шаблон", callback_data="bcu:save_template", style=ui.PRIMARY)])

    rows.append([ui.btn("История рассылок", callback_data="bcu:history", style=ui.PRIMARY)])
    rows.append([ui.btn("Шаблоны", callback_data="bcu:templates"),
                 ui.btn("Запланированные", callback_data="bcu:scheduled")])
    rows.append([ui.btn("Отмена", callback_data="bcu:cancel", style=ui.DANGER)])
    return ui.kb(*rows)


def _menu_text(draft: bc.BroadcastDraft) -> str:
    header = ui.title("Новая рассылка", Emo.FIRE, "📢")
    hint = (
        "Отправьте текст обычным сообщением — форматирование Telegram "
        "(<b>жирный</b>, <i>курсив</i>, ссылки, Premium-эмодзи) сохранится."
    )
    warn = ""
    if draft.is_album:
        warn = (
            f"\n\n{ui.title('Внимание', Emo.WARNING, '⚠️')}\n"
            "У медиагрупп Telegram не поддерживает inline-кнопки — "
            "при отправке альбома кнопки не уйдут."
        )
    return f"{header}\n\n{draft.summary()}\n\n{hint}{warn}"


async def _show_menu(
    target: Message | CallbackQuery,
    draft: bc.BroadcastDraft,
    *,
    edit: bool = True,
) -> None:
    """Показать меню конструктора, по возможности заменив прошлое сообщение."""
    text = _menu_text(draft)
    markup = _menu_markup(draft)

    if isinstance(target, CallbackQuery) and edit and target.message:
        try:
            await target.message.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            low = str(exc).lower()
            if "not modified" in low:
                return
            # Сообщение с фото нельзя превратить в текстовое через edit_text —
            # в этом случае просто отправляем новое.
            if "no text in the message" not in low and "message can't be edited" not in low:
                raise

    message = target.message if isinstance(target, CallbackQuery) else target
    if message:
        await message.answer(text, reply_markup=markup)


# ========= вход =========


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return
    await _start_constructor(message, state, message.from_user)


async def _start_constructor(target: Message | CallbackQuery, state: FSMContext, user: Any) -> None:
    """Открыть конструктор: продолжить сохранённый черновик или начать новый."""
    draft = await _get_draft(state)

    if not draft.has_content and not draft.buttons:
        # В FSM пусто — возможно, бот перезапускался. Пробуем поднять из БД.
        try:
            restored = await bc.load_draft(user.id)
        except Exception:
            logger.exception("Не удалось загрузить черновик рассылки из БД")
            restored = None
        if restored is not None and (restored.has_content or restored.buttons):
            draft = restored
            logger.info("Черновик рассылки восстановлен для админа %s", user.id)

    draft.author_id = user.id
    draft.author_username = user.username

    await state.set_state(BroadcastUI.menu)
    await _put_draft(state, draft)
    await _show_menu(target, draft, edit=isinstance(target, CallbackQuery))


@router.callback_query(F.data == "adm:broadcast")
async def cb_open_constructor(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    await call.answer()
    await _start_constructor(call, state, call.from_user)


# ========= текст =========


@router.callback_query(F.data == "bcu:text", StateFilter(BroadcastUI.menu))
async def cb_ask_text(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    await call.answer()
    await state.set_state(BroadcastUI.waiting_text)
    await call.message.answer(
        f"{ui.title('Текст рассылки', Emo.SAVE, '📝')}\n\n"
        "Пришлите сообщение так, как его должны увидеть подписчики.\n"
        "Выделяйте текст средствами Telegram — <b>жирный</b>, <i>курсив</i>, "
        "<s>зачёркнутый</s>, <span class=\"tg-spoiler\">спойлер</span>, "
        "<code>код</code>, цитаты, ссылки и Premium-эмодзи сохранятся.\n\n"
        "Чтобы вернуться, нажмите «Отмена».",
        reply_markup=ui.kb([ui.btn("Отмена", callback_data="bcu:back", style=ui.DANGER)]),
    )


@router.message(StateFilter(BroadcastUI.waiting_text))
async def collect_text(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return

    draft = await _get_draft(state)
    # set_from_message сам разберётся, текст это или фото с подписью, и
    # сохранит entities как есть — без ручного HTML.
    draft.set_from_message(message)

    if not draft.text:
        await message.answer(
            "Не вижу текста. Пришлите текстовое сообщение или фото с подписью."
        )
        return

    await state.set_state(BroadcastUI.menu)
    await _put_draft(state, draft)
    await _show_menu(message, draft, edit=False)


# ========= фото и видео =========


@router.callback_query(F.data == "bcu:photo", StateFilter(BroadcastUI.menu))
async def cb_ask_photo(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    await call.answer()
    await state.set_state(BroadcastUI.waiting_media)
    await call.message.answer(
        f"{ui.title('Фото или видео', Emo.PREVIEW, '🖼')}\n\n"
        "Пришлите одну картинку или видео — оно уйдёт вместе с текстом и кнопками.\n\n"
        "Видео отправляйте именно видео, а не файлом: тогда получатели увидят "
        "проигрыватель. Можно отправить и несколько файлов (альбом, фото и видео "
        "вперемешку), но тогда Telegram не разрешит прикрепить кнопки. Подпись "
        "заменит текст рассылки, если он был.",
        reply_markup=ui.kb([ui.btn("Отмена", callback_data="bcu:back", style=ui.DANGER)]),
    )


@router.message(F.photo | F.video, StateFilter(BroadcastUI.waiting_media))
async def collect_media(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return

    draft = await _get_draft(state)
    if message.video:
        file_id, kind = message.video.file_id, bc.MEDIA_VIDEO
    else:
        file_id, kind = message.photo[-1].file_id, bc.MEDIA_PHOTO

    if message.media_group_id:
        # Часть альбома: элементы накапливаем, а не перезаписываем — иначе
        # второй альбом молча затирал бы первый.
        if not draft.add_media(file_id, kind):
            await message.answer(
                f"Достигнут лимит Telegram — {bc.MAX_ALBUM_PHOTOS} файлов в альбоме. "
                "Остальные не добавлены."
            )
    else:
        draft.set_media(file_id, kind)

    # Подпись к медиа — тоже контент: забираем вместе с caption_entities.
    if message.caption:
        draft.set_from_message(message)

    await _put_draft(state, draft)

    if message.media_group_id:
        # У альбома каждый файл приходит отдельным апдейтом. Меню покажем один
        # раз — по первому, иначе админ получит 10 одинаковых сообщений.
        if len(draft.media) > 1:
            return

    await state.set_state(BroadcastUI.menu)
    await _show_menu(message, draft, edit=False)


@router.message(F.document | F.animation, StateFilter(BroadcastUI.waiting_media))
async def reject_media_as_file(message: Message, state: FSMContext) -> None:
    """Видео, отправленное файлом, Telegram отдаёт как document — подсказываем."""
    if not access.is_admin(message.from_user):
        return
    await message.answer(
        "Это вложение пришло как файл. Отправьте фото или видео обычным медиа "
        "(без галочки «Отправить как файл»), чтобы у подписчиков был проигрыватель."
    )


@router.callback_query(F.data == "bcu:photo_clear", StateFilter(BroadcastUI.menu))
async def cb_clear_photo(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    draft = await _get_draft(state)
    draft.clear_media()
    await _put_draft(state, draft)
    await call.answer("Фото/видео убрано")
    await _show_menu(call, draft)


# ========= кнопки =========


def _buttons_markup(draft: bc.BroadcastDraft) -> InlineKeyboardMarkup:
    """Меню управления кнопками рассылки."""
    rows: List[List[Any]] = []

    for index, button in enumerate(draft.buttons):
        # Ряд на кнопку: сама подпись + перемещение + удаление.
        controls = [ui.btn(f"{index + 1}. {button.text}", callback_data=f"bcu:btn_edit:{index}")]
        if index > 0:
            controls.append(ui.btn("↑", callback_data=f"bcu:btn_up:{index}"))
        if index < len(draft.buttons) - 1:
            controls.append(ui.btn("↓", callback_data=f"bcu:btn_down:{index}"))
        controls.append(ui.btn("✕", callback_data=f"bcu:btn_del:{index}", style=ui.DANGER))
        rows.append(controls)

    if len(draft.buttons) < config.BROADCAST_MAX_BUTTONS:
        rows.append([ui.btn("Добавить кнопку", callback_data="bcu:btn_add", style=ui.SUCCESS)])

    if draft.buttons:
        per_row = 2 if draft.buttons_per_row == 1 else 1
        rows.append(
            [
                ui.btn(
                    f"В строке: {draft.buttons_per_row} → {per_row}",
                    callback_data="bcu:btn_layout",
                    style=ui.PRIMARY,
                )
            ]
        )

    rows.append([ui.btn("Назад", callback_data="bcu:back")])
    return ui.kb(*rows)


def _buttons_text(draft: bc.BroadcastDraft) -> str:
    header = ui.title("Кнопки рассылки", Emo.FAST, "🔘")
    if not draft.buttons:
        body = "Кнопок пока нет. Каждая кнопка — подпись и ссылка."
    else:
        lines = []
        for i, b in enumerate(draft.buttons, 1):
            icon = " (с иконкой)" if b.icon_custom_emoji_id else ""
            lines.append(f"{i}. <b>{b.text}</b>{icon}\n    {b.url}")
        body = "\n".join(lines)

    limit = f"\n\nМаксимум {config.BROADCAST_MAX_BUTTONS} кнопок."
    album = ""
    if draft.is_album:
        album = (
            f"\n\n{ui.title('Внимание', Emo.WARNING, '⚠️')}\n"
            "Сейчас в черновике альбом — Telegram не отправит кнопки вместе с ним."
        )
    return f"{header}\n\n{body}{limit}{album}"


async def _show_buttons(call: CallbackQuery, draft: bc.BroadcastDraft) -> None:
    try:
        await call.message.edit_text(_buttons_text(draft), reply_markup=_buttons_markup(draft))
    except TelegramBadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        await call.message.answer(_buttons_text(draft), reply_markup=_buttons_markup(draft))


@router.callback_query(F.data == "bcu:buttons", StateFilter(BroadcastUI.menu))
async def cb_buttons(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    await call.answer()
    await _show_buttons(call, await _get_draft(state))


@router.callback_query(F.data == "bcu:btn_add", StateFilter(BroadcastUI.menu))
async def cb_button_add(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    draft = await _get_draft(state)
    if len(draft.buttons) >= config.BROADCAST_MAX_BUTTONS:
        await call.answer(f"Максимум {config.BROADCAST_MAX_BUTTONS} кнопок", show_alert=True)
        return

    await call.answer()
    # Индекс редактируемой кнопки: None — создаём новую.
    await state.update_data(bcu_button_index=None)
    await state.set_state(BroadcastUI.waiting_button_text)
    await call.message.answer(
        f"{ui.title('Название кнопки', Emo.SAVE, '🔘')}\n\n"
        "Например: <code>🔥 Купить доступ</code>\n\n"
        "Эмодзи в начале подписи бот сам превратит в Premium-иконку, если она есть в наборе.",
        reply_markup=ui.kb([ui.btn("Отмена", callback_data="bcu:buttons", style=ui.DANGER)]),
    )


@router.message(StateFilter(BroadcastUI.waiting_button_text))
async def collect_button_text(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Подпись не может быть пустой. Пришлите текст кнопки.")
        return
    if len(text) > 64:
        await message.answer("Слишком длинная подпись — максимум 64 символа.")
        return

    await state.update_data(bcu_button_text=text)
    await state.set_state(BroadcastUI.waiting_button_url)
    await message.answer(
        f"{ui.title('Ссылка кнопки', Emo.FAST, '🔗')}\n\n"
        "Например: <code>https://t.me/example</code>\n\n"
        "Допустимы <code>https://</code>, <code>http://</code> и <code>tg://</code>.",
        reply_markup=ui.kb([ui.btn("Отмена", callback_data="bcu:buttons", style=ui.DANGER)]),
    )


@router.message(StateFilter(BroadcastUI.waiting_button_url))
async def collect_button_url(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return

    ok, result = bc.validate_button_url(message.text or "")
    if not ok:
        # Остаёмся в этом же состоянии: админ может исправить ссылку сразу.
        await message.answer(f"{result}\n\nПришлите корректную ссылку.")
        return

    data = await state.get_data()
    draft = await _get_draft(state)
    index = data.get("bcu_button_index")
    button = bc.BroadcastButton(text=data.get("bcu_button_text", ""), url=result)

    if index is None:
        if not draft.add_button(button):
            await message.answer(f"Достигнут лимит {config.BROADCAST_MAX_BUTTONS} кнопок.")
            await state.set_state(BroadcastUI.menu)
            await _show_menu(message, draft, edit=False)
            return
        index = len(draft.buttons) - 1
    else:
        # Редактирование: сохраняем ранее выбранную иконку и стиль.
        old = draft.buttons[index]
        button.style = old.style
        button.icon_custom_emoji_id = old.icon_custom_emoji_id
        draft.buttons[index] = button

    await _put_draft(state, draft)
    await state.update_data(bcu_button_index=index)
    await state.set_state(BroadcastUI.waiting_button_icon)

    # Предлагаем иконку — п.16.9. Пропустить можно одной кнопкой.
    icon_rows: List[List[Any]] = []
    row: List[Any] = []
    for label, fallback, emoji_id in emoji_pack.BROADCAST_ICON_CHOICES:
        row.append(ui.btn(label, callback_data=f"bcu:icon:{emoji_id}", icon=emoji_id))
        if len(row) == 3:
            icon_rows.append(row)
            row = []
    if row:
        icon_rows.append(row)
    icon_rows.append([ui.btn("Без иконки", callback_data="bcu:icon:none")])

    await message.answer(
        f"{ui.title('Иконка кнопки', Emo.PREVIEW, '🎨')}\n\n"
        "Выберите Premium-эмодзи для кнопки или пропустите этот шаг.",
        reply_markup=ui.kb(*icon_rows),
    )


@router.callback_query(F.data.startswith("bcu:icon:"), StateFilter(BroadcastUI.waiting_button_icon))
async def cb_button_icon(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    raw = call.data.split(":", 2)[2]
    data = await state.get_data()
    index = data.get("bcu_button_index")
    draft = await _get_draft(state)

    if index is not None and 0 <= index < len(draft.buttons):
        if raw == "none":
            draft.buttons[index].icon_custom_emoji_id = None
        elif emoji_pack.is_known_id(raw):
            draft.buttons[index].icon_custom_emoji_id = raw
        else:
            # ID не из нашего набора — не доверяем и не подставляем.
            await call.answer("Неизвестный эмодзи", show_alert=True)
            return
        await _put_draft(state, draft)

    await call.answer("Кнопка сохранена")
    await state.set_state(BroadcastUI.menu)
    await _show_buttons(call, draft)


@router.callback_query(F.data.startswith("bcu:btn_edit:"), StateFilter(BroadcastUI.menu))
async def cb_button_edit(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    index = int(call.data.rsplit(":", 1)[1])
    draft = await _get_draft(state)
    if not (0 <= index < len(draft.buttons)):
        await call.answer("Кнопка не найдена", show_alert=True)
        return

    await call.answer()
    await state.update_data(bcu_button_index=index)
    await state.set_state(BroadcastUI.waiting_button_text)
    current = draft.buttons[index]
    await call.message.answer(
        f"{ui.title('Изменение кнопки', Emo.SAVE, '✏️')}\n\n"
        f"Сейчас: <b>{current.text}</b>\n{current.url}\n\n"
        "Пришлите новую подпись кнопки.",
        reply_markup=ui.kb([ui.btn("Отмена", callback_data="bcu:buttons", style=ui.DANGER)]),
    )


@router.callback_query(F.data.startswith("bcu:btn_del:"), StateFilter(BroadcastUI.menu))
async def cb_button_delete(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    index = int(call.data.rsplit(":", 1)[1])
    draft = await _get_draft(state)
    removed = draft.remove_button(index)
    if removed is None:
        await call.answer("Кнопка не найдена", show_alert=True)
        return

    await _put_draft(state, draft)
    await call.answer(f"Удалено: {removed.text}")
    await _show_buttons(call, draft)


@router.callback_query(F.data.startswith(("bcu:btn_up:", "bcu:btn_down:")), StateFilter(BroadcastUI.menu))
async def cb_button_move(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    index = int(call.data.rsplit(":", 1)[1])
    delta = -1 if ":btn_up:" in call.data else 1
    draft = await _get_draft(state)
    if not draft.move_button(index, delta):
        await call.answer("Не получилось переставить", show_alert=True)
        return

    await _put_draft(state, draft)
    await call.answer()
    await _show_buttons(call, draft)


@router.callback_query(F.data == "bcu:btn_layout", StateFilter(BroadcastUI.menu))
async def cb_button_layout(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    draft = await _get_draft(state)
    draft.buttons_per_row = 2 if draft.buttons_per_row == 1 else 1
    await _put_draft(state, draft)
    await call.answer(f"{draft.buttons_per_row} в строке")
    await _show_buttons(call, draft)


# ========= предпросмотр =========


async def _send_preview(chat_id: int, draft: bc.BroadcastDraft, bot: Any) -> None:
    """Отправить администратору ровно то, что получат подписчики.

    parse_mode=None намеренно: содержимое несёт entities, а не HTML. Если
    передать parse_mode, Telegram попытается разобрать текст ещё раз и
    форматирование поедет.
    """
    media = draft.media
    markup = draft.build_markup()

    if len(media) > 1:
        await bot.send_media_group(chat_id, bc.build_album(media, draft.text, draft.entities))
        return

    if media:
        item = media[0]
        sender = bot.send_video if item.is_video else bot.send_photo
        kwargs = {"video" if item.is_video else "photo": item.file_id}
        await sender(
            chat_id,
            caption=draft.text,
            caption_entities=draft.entities,
            parse_mode=None,
            reply_markup=markup,
            **kwargs,
        )
        return

    await bot.send_message(
        chat_id,
        draft.text or "",
        entities=draft.entities,
        parse_mode=None,
        reply_markup=markup,
    )


@router.callback_query(F.data == "bcu:preview", StateFilter(BroadcastUI.menu))
async def cb_preview(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    draft = await _get_draft(state)
    if not draft.has_content:
        await call.answer("Черновик пуст", show_alert=True)
        return

    await call.answer()
    try:
        await _send_preview(call.message.chat.id, draft, call.bot)
    except TelegramBadRequest as exc:
        logger.warning("Предпросмотр не отправлен: %s", exc)
        await call.message.answer(
            f"{ui.title('Не удалось показать предпросмотр', Emo.WARNING, '⚠️')}\n\n"
            f"<code>{exc}</code>\n\nПроверьте текст и ссылки кнопок."
        )
        return

    await call.message.answer(
        "Так сообщение увидят подписчики.",
        reply_markup=ui.kb(
            [ui.btn("Изменить", callback_data="bcu:back", style=ui.PRIMARY)],
            [ui.btn("Начать рассылку", callback_data="bcu:send", style=ui.SUCCESS, icon=Emo.FIRE)],
            [ui.btn("Отмена", callback_data="bcu:cancel", style=ui.DANGER)],
        ),
    )


# ========= подтверждение и отправка =========


@router.callback_query(F.data == "bcu:send", StateFilter(BroadcastUI.menu))
async def cb_confirm(call: CallbackQuery, state: FSMContext) -> None:
    """Спросить подтверждение с реальным числом получателей (п.5)."""
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    draft = await _get_draft(state)
    if not draft.has_content:
        await call.answer("Черновик пуст", show_alert=True)
        return

    await call.answer()
    try:
        recipients = await analytics.get_active_user_ids()
    except Exception:
        logger.exception("Не удалось получить список получателей")
        await call.message.answer(
            f"{ui.title('Не удалось прочитать базу получателей', Emo.WARNING, '⚠️')}\n\n"
            "Рассылка не начата. Подробности в логе."
        )
        return

    if not recipients:
        await call.message.answer(
            f"{ui.title('Некому отправлять', Emo.WARNING, '⚠️')}\n\n"
            "В базе нет доступных получателей."
        )
        return

    warn = ""
    if draft.is_album and draft.buttons:
        warn = "\n\nКнопки не будут отправлены: у альбомов Telegram их не поддерживает."

    token = token_hex(8)
    await state.update_data(bcu_send_confirm=[token, draft.to_state()])
    await call.message.answer(
        f"{ui.title('Подтверждение', Emo.WARNING, '⚠️')}\n\n"
        f"Рассылка будет отправлена <b>{ui.nbsp_number(len(recipients))}</b> "
        f"получателям.{warn}",
        reply_markup=ui.kb(
            [ui.btn("Да, отправить", callback_data=f"bcu:send_go:{token}", style=ui.SUCCESS, icon=Emo.SUCCESS)],
            [ui.btn("Нет", callback_data="bcu:back", style=ui.DANGER)],
        ),
    )


@router.callback_query(F.data.startswith("bcu:send_go:"), StateFilter(BroadcastUI.menu))
async def cb_send(call: CallbackQuery, state: FSMContext) -> None:
    """Запустить рассылку через BroadcastSender."""
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    if bc.SEND_LOCK.locked():
        await call.answer("Другая рассылка уже идёт. Повторите позже.", show_alert=True)
        return
    async with bc.SEND_LOCK:
        await _send_now(call, state)


async def _send_now(call: CallbackQuery, state: FSMContext) -> None:
    if await state.get_state() != BroadcastUI.menu.state:
        await call.answer("Это подтверждение устарело.", show_alert=True)
        return
    draft = await _get_draft(state)
    if not draft.has_content:
        await call.answer("Черновик пуст", show_alert=True)
        return

    pending = (await state.get_data()).get("bcu_send_confirm")
    if pending != [call.data.rsplit(":", 1)[1], draft.to_state()]:
        await call.answer("Это подтверждение устарело.", show_alert=True)
        return
    await state.update_data(bcu_send_confirm=None)
    await call.answer("Запускаю")

    try:
        recipients = await analytics.get_active_user_ids()
    except Exception:
        logger.exception("Не удалось получить список получателей")
        await call.message.answer("Не удалось прочитать базу получателей. Рассылка не начата.")
        return

    if not recipients:
        await call.message.answer("В базе нет доступных получателей.")
        return

    try:
        broadcast_id = await bc.create_broadcast_record(draft, len(recipients))
    except Exception:
        logger.exception("Не удалось создать запись истории рассылки")
        await call.message.answer("Не удалось сохранить рассылку. Отправка не началась.")
        return

    status = None
    try:
        status = await call.message.answer(
            f"{ui.title('Рассылка запущена', Emo.FIRE, '🚀')}\n\n"
            f"Получателей: <b>{ui.nbsp_number(len(recipients))}</b>\nОтправлено: 0"
        )
    except Exception:
        logger.exception("Не удалось показать администратору статус рассылки #%s", broadcast_id)

    # Черновик сбрасываем сразу: сообщение уже уходит, повторный запуск той же
    # рассылки по кнопке из старого меню недопустим.
    await _drop_draft(state, call.from_user.id)

    sender = bc.BroadcastSender(call.bot, draft)

    async def on_progress(result: bc.BroadcastResult) -> None:
        if status is None:
            return
        try:
            await status.edit_text(
                f"{ui.title('Рассылка идёт', Emo.FIRE, '🚀')}\n\n"
                f"Получателей: <b>{ui.nbsp_number(result.total)}</b>\n"
                f"Обработано: <b>{ui.nbsp_number(result.processed)}</b>\n"
                f"Успешно: <b>{ui.nbsp_number(result.sent_ok)}</b>"
            )
        except TelegramBadRequest:
            # «not modified» или сообщение удалили — прогресс не критичен.
            pass

    try:
        result = await sender.run(
            recipients, broadcast_id=broadcast_id, progress_callback=on_progress
        )
    except Exception as exc:
        logger.exception("Рассылка прервана с ошибкой")
        if broadcast_id:
            try:
                await bc.mark_broadcast_failed(broadcast_id)
            except Exception:
                logger.exception("Не удалось отметить рассылку как неуспешную")
        await call.message.answer(
            f"{ui.title('Рассылка прервана', Emo.WARNING, '⚠️')}\n\n<code>{exc}</code>"
        )
        return

    await call.message.answer(
        f"{ui.title('Рассылка завершена', Emo.DONE, '✅')}\n\n"
        f"{ui.kv('Получателей', result.total)}\n"
        f"{ui.kv('Успешно', result.sent_ok)}\n"
        f"{ui.kv('Заблокировали бота', result.blocked)}\n"
        f"{ui.kv('Другие ошибки', result.failed)}\n\n"
        f"Время выполнения: <b>{result.elapsed_human()}</b>",
        reply_markup=ui.kb(
            [ui.btn("Новая рассылка", callback_data="adm:broadcast", style=ui.PRIMARY)],
        ),
    )


# ========= история =========


_LIBRARY_PAGE_SIZE = 8
_INT64_MAX = 2**63 - 1
_STATUS = {
    "completed": "Завершена", "running": "Идёт отправка", "failed": "Ошибка",
    "cancelled": "Отменена", "interrupted": "Прервана", "scheduled": "Запланирована",
}


def _local_time(timestamp: int) -> str:
    local = config.to_local(datetime.fromtimestamp(timestamp, timezone.utc))
    return f"{local:%d.%m.%Y %H:%M} ({escape(config.TIMEZONE_NAME)}, UTC{local:%z})"


def _record_label(record: dict) -> str:
    text = " ".join((record.get("text") or "").split())
    return text[:35] + ("…" if len(text) > 35 else "") if text else "Фото / видео"


def _page_number(raw: str) -> int:
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 16:
        return 0
    return int(raw)


@router.callback_query(F.data.regexp(r"^bcu:(history|templates|scheduled)(:[0-9]+)?$"))
async def cb_history(call: CallbackQuery) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    await call.answer()
    _, section, *args = call.data.split(":")
    page = _page_number(args[0]) if args else 0
    limit = _LIBRARY_PAGE_SIZE
    offset = page * limit
    if section == "templates":
        records = await bc.list_templates(limit + 1, offset)
        items = [(r["id"], r["name"]) for r in records]
        title, action = "Шаблоны рассылок", "tpl"
    elif section == "scheduled":
        records = await bc.list_scheduled(limit + 1, offset)
        items = [(r["id"], f"{_local_time(r['scheduled_at'])[:16]} · {_record_label(r)}")
                 for r in records]
        title, action = "Запланированные рассылки", "rec"
    else:
        records = await bc.get_broadcast_history(limit + 1, offset=offset)
        items = [(r["id"], f"#{r['id']} · {_record_label(r)}") for r in records]
        title, action = "История рассылок", "rec"

    rows = [[ui.btn(label, callback_data=f"bcu:open:{action}:{item_id}")]
            for item_id, label in items[:limit]]
    navigation = []
    if page:
        navigation.append(ui.btn("Предыдущая", callback_data=f"bcu:{section}:{page-1}"))
    if len(items) > limit:
        navigation.append(ui.btn("Следующая", callback_data=f"bcu:{section}:{page+1}"))
    if navigation:
        rows.append(navigation)
    rows.append([ui.btn("К конструктору", callback_data="adm:broadcast")])
    body = "Выберите рассылку, чтобы увидеть содержимое." if items else "Здесь пока пусто."
    await call.message.answer(f"<b>{title}</b>\n\n{body}", reply_markup=ui.kb(*rows))


@router.callback_query(F.data.regexp(r"^bcu:(open|copy|replace):(tpl|rec):[0-9]{1,19}$"))
async def cb_library_open(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    _, action, source, raw_id = call.data.split(":")
    item_id = int(raw_id)
    if item_id > _INT64_MAX:
        await call.answer("Запись не найдена.", show_alert=True)
        return
    record = None
    if source == "tpl":
        template = await bc.get_template(item_id)
        if not template:
            await call.answer("Шаблон не найден.", show_alert=True)
            return
        title, draft = template
        section = "templates"
    else:
        record = await bc.get_broadcast(item_id)
        if not record:
            await call.answer("Рассылка не найдена.", show_alert=True)
            return
        draft = bc.draft_from_record(record)
        title = f"Рассылка #{item_id}"
        section = "scheduled" if record["status"] == "scheduled" else "history"

    if action in ("copy", "replace"):
        data = await state.get_data()
        pending = data.get("bcu_copy_confirm")
        current = await _get_draft(state)
        if not current.has_content and not current.buttons:
            current = await bc.load_draft(call.from_user.id) or current
        confirmation = [source, item_id, current.to_state()]
        if action == "replace" and pending != confirmation:
            await call.answer("Черновик изменился. Откройте копию ещё раз.", show_alert=True)
            return
        if action == "copy" and (current.has_content or current.buttons):
            await state.update_data(bcu_copy_confirm=confirmation)
            await call.answer()
            await call.message.answer(
                "У вас есть черновик. Заменить его копией этой рассылки?",
                reply_markup=ui.kb(
                    [ui.btn("Заменить черновик", callback_data=f"bcu:replace:{source}:{item_id}",
                            style=ui.DANGER)],
                    [ui.btn("Назад", callback_data=f"bcu:open:{source}:{item_id}")],
                ),
            )
            return
        draft.author_id = call.from_user.id
        draft.author_username = call.from_user.username
        draft.created_at = config.utc_timestamp()
        await state.update_data(bcu_copy_confirm=None, bcu_send_confirm=None)
        await state.set_state(BroadcastUI.menu)
        await _put_draft(state, draft)
        await call.answer("Копия открыта")
        await _show_menu(call, draft, edit=False)
        return

    await state.update_data(bcu_copy_confirm=None)
    await call.answer()
    lines = [f"<b>{escape(title)}</b>"]
    rows = [[ui.btn("Скопировать в конструктор", callback_data=f"bcu:copy:{source}:{item_id}",
                    style=ui.PRIMARY)]]
    if record:
        status = record["status"]
        lines.append(_STATUS.get(status, "Статус неизвестен"))
        if record.get("scheduled_at"):
            lines.append(f"Время по плану: {_local_time(record['scheduled_at'])}")
        if record.get("started_at"):
            lines.append(f"Начало: {_local_time(record['started_at'])}")
        if status != "scheduled":
            lines.append(f"Отправлено: {record['sent_ok']} из {record['total_recipients']}")
        else:
            rows.append([ui.btn("Отменить отправку", callback_data=f"bcu:unschedule:{item_id}",
                                style=ui.DANGER)])
    rows.append([ui.btn("К списку", callback_data=f"bcu:{section}")])
    await call.message.answer("\n".join(lines), reply_markup=ui.kb(*rows))
    if draft.has_content:
        try:
            await _send_preview(call.message.chat.id, draft, call.bot)
        except TelegramBadRequest:
            logger.warning("Не удалось показать предпросмотр сохранённой рассылки", exc_info=True)
            await call.message.answer("Telegram не смог показать оригинал. Копию можно открыть и исправить.")
    else:
        await call.message.answer("Содержимое этой записи не сохранилось.")


@router.callback_query(F.data.regexp(r"^bcu:unschedule:[0-9]{1,19}$"))
async def cb_unschedule(call: CallbackQuery) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    item_id = int(call.data.rsplit(":", 1)[1])
    if item_id <= _INT64_MAX and await bc.cancel_scheduled(item_id):
        await call.answer("Отправка отменена")
        await call.message.answer("Рассылка снята с очереди. Её копия осталась в истории.")
    else:
        await call.answer("Рассылка уже запущена или снята с очереди.", show_alert=True)


@router.callback_query(
    F.data.in_({"bcu:save_template", "bcu:plan"}), StateFilter(BroadcastUI.menu),
)
async def cb_library_input(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    if not (await _get_draft(state)).has_content:
        await call.answer("Черновик пуст.", show_alert=True)
        return
    await call.answer()
    if call.data == "bcu:plan":
        await state.set_state(BroadcastUI.waiting_schedule)
        example = config.now_local().strftime("%d.%m.%Y")
        prompt = (
            "Введите дату и время отправки в формате ДД.ММ.ГГГГ ЧЧ:ММ.\n"
            f"Часовой пояс: {escape(config.TIMEZONE_NAME)}. Пример формата: <code>{example} 18:30</code>.\n"
            "Следующий шаг — подтверждение; до него рассылка не запланирована."
        )
    else:
        await state.set_state(BroadcastUI.waiting_template_name)
        prompt = "Введите название шаблона (до 40 символов)."
    await call.message.answer(prompt, reply_markup=ui.kb([ui.btn("Назад", callback_data="bcu:back")]))


@router.message(StateFilter(BroadcastUI.waiting_template_name))
async def collect_template_name(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return
    draft = await _get_draft(state)
    try:
        await bc.save_template(message.text or "", draft)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.set_state(BroadcastUI.menu)
    await message.answer("Шаблон сохранён. Его можно открыть в разделе «Шаблоны».")
    await _show_menu(message, draft)


@router.message(StateFilter(BroadcastUI.waiting_schedule))
async def collect_schedule(message: Message, state: FSMContext) -> None:
    if not access.is_admin(message.from_user):
        return
    try:
        when = bc.scheduled_timestamp(message.text or "")
    except ValueError:
        await message.answer("Введите однозначное время в будущем: ДД.ММ.ГГГГ ЧЧ:ММ.")
        return
    draft = await _get_draft(state)
    token = token_hex(8)
    await state.update_data(bcu_plan=[token, when, draft.to_state()])
    await message.answer(
        f"Запланировать рассылку на <b>{_local_time(when)}</b>?\n"
        "Получатели определятся в момент отправки.",
        reply_markup=ui.kb(
            [ui.btn("Подтвердить", callback_data=f"bcu:plan_go:{token}", style=ui.SUCCESS)],
            [ui.btn("Назад", callback_data="bcu:back")],
        ),
    )


@router.callback_query(
    F.data.startswith("bcu:plan_go:"), StateFilter(BroadcastUI.waiting_schedule),
)
async def cb_schedule_save(call: CallbackQuery, state: FSMContext) -> None:
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    async with _PLAN_CONFIRM_LOCK:
        data = await state.get_data()
        pending = data.get("bcu_plan")
        if (await state.get_state() != BroadcastUI.waiting_schedule.state
                or not pending or pending[0] != call.data.rsplit(":", 1)[1]
                or pending[2] != data.get(DRAFT_KEY)):
            pending = None
        else:
            await state.update_data(bcu_plan=None)
    if not pending:
        await call.answer("Это подтверждение устарело.", show_alert=True)
        return
    _, when, payload = pending
    draft = bc.BroadcastDraft.from_state(payload)
    try:
        broadcast_id = await bc.create_broadcast_record(draft, 0, scheduled_at=when)
    except ValueError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception("Не удалось записать расписание")
        await call.answer("Рассылка не запланирована. Повторите ввод времени.", show_alert=True)
        return
    await state.set_state(BroadcastUI.menu)
    await call.answer("Рассылка запланирована")
    await call.message.answer(
        f"Рассылка <b>#{broadcast_id}</b> запланирована на <b>{_local_time(when)}</b>.",
        reply_markup=ui.kb(
            [ui.btn("Запланированные", callback_data="bcu:scheduled")],
            [ui.btn("К конструктору", callback_data="adm:broadcast")],
        ),
    )


# ========= навигация =========


@router.callback_query(F.data == "bcu:back")
async def cb_back(call: CallbackQuery, state: FSMContext) -> None:
    """Вернуться в меню конструктора из любого подраздела."""
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    await call.answer()
    await state.set_state(BroadcastUI.menu)
    await _show_menu(call, await _get_draft(state), edit=False)


@router.callback_query(F.data == "bcu:cancel")
async def cb_cancel(call: CallbackQuery, state: FSMContext) -> None:
    """Отменить рассылку и удалить черновик (п.8).

    Проверка прав здесь обязательна: раньше устаревшую кнопку мог нажать любой
    пользователь и сбросить себе состояние.
    """
    if not access.is_admin(call.from_user):
        await call.answer("Недостаточно прав", show_alert=True)
        return

    await _drop_draft(state, call.from_user.id)
    await call.answer("Черновик удалён")
    try:
        await call.message.edit_text(
            f"{ui.title('Рассылка отменена', Emo.CANCEL, '❌')}\n\nЧерновик удалён."
        )
    except TelegramBadRequest:
        await call.message.answer("Рассылка отменена, черновик удалён.")
