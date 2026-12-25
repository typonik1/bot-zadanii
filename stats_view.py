"""Рендер статистики для админ-панели.

Отдельный модуль по одной причине: в bot.py статистика была продублирована
трижды (`/admin`, `adm:stats`, `adm:recalcstats`) и три копии успели
разойтись. Здесь один рендер — правка в одном месте видна везде.

Данные берутся из analytics.collect_stats(), то есть считаются из БД при
каждом вызове. Ничего не кэшируется, поэтому «Обновить» работает без
перезапуска бота.

Разделение понятий (по заданию, п. 1):
  новый        — впервые появился в боте в этот день;
  активный     — уникальный пользователь, сделавший хотя бы одно действие;
  взаимодействия — общее число действий.
Один человек, нажавший 20 кнопок, даёт +1 активного и +20 взаимодействий.
"""

from __future__ import annotations

import logging
from typing import Dict, Optional

import analytics
import ui
from analytics import BotStats, PeriodMetric
from emoji_pack import Emo

logger = logging.getLogger(__name__)


def _period_lines(metric: PeriodMetric, *, with_month: bool = True) -> list[str]:
    """Строки одного показателя по стандартным окнам."""
    lines = [
        ui.kv("Сегодня", metric.today),
        ui.kv("Вчера", metric.yesterday),
        ui.kv("За 7 дней", metric.last_7d),
    ]
    if with_month:
        lines.append(ui.kv("За 30 дней", metric.last_30d))
    return lines


def render_stats_text(
    stats: BotStats,
    *,
    extra: Optional[Dict[str, int]] = None,
) -> str:
    """Собрать текст статистики (HTML, ParseMode.HTML у бота включён глобально).

    ``extra`` — дополнительные строки блока «Прочее» (активные таймеры,
    блокировки по категориям): они живут в JSON, а не в БД, поэтому приходят
    снаружи.
    """
    blocks: list[str] = [ui.title("Статистика бота", Emo.STATS, "📊"), ""]

    # --- Пользователи ---
    users_lines = [ui.kv("Всего пользователей", stats.total_users)]
    if stats.legacy_users:
        # Честно показываем, сколько из них импортировано без даты регистрации:
        # иначе «Всего» выглядит несопоставимо с суммой «новых за 30 дней».
        users_lines.append(ui.kv("Из них импортировано ранее", stats.legacy_users))
    blocks.append(ui.section(ui.title("Пользователи", Emo.PROFILE, "👥"), users_lines))
    blocks.append("")

    # --- Новые ---
    blocks.append(ui.section(ui.title("Новые", Emo.CELEBRATE, "🆕"), _period_lines(stats.new_users)))
    blocks.append("")

    # --- Активность ---
    blocks.append(ui.section(ui.title("Активные", Emo.FAST, "⚡️"), _period_lines(stats.active_users)))
    blocks.append("")

    # --- Взаимодействия ---
    # За 30 дней здесь не показываем: число большое и мало о чём говорит,
    # а таблица становится громоздкой.
    blocks.append(
        ui.section(
            ui.title("Взаимодействия", Emo.WOW, "💬"),
            _period_lines(stats.interactions, with_month=False),
        )
    )
    blocks.append("")

    # --- Рассылочная база ---
    blocks.append(
        ui.section(
            ui.title("Рассылочная база", Emo.SUPPORT, "📨"),
            [
                ui.kv("Доступно для рассылки", stats.reachable),
                ui.kv("Заблокировали бота", stats.blocked),
            ],
        )
    )
    blocks.append("")

    # --- Заявки ---
    req = stats.requests or {}
    blocks.append(
        ui.section(
            ui.title("Заявки", Emo.PREVIEW, "📋"),
            [
                ui.kv("Ожидают", int(req.get("pending", 0))),
                ui.kv("Одобрено", int(req.get("approved", 0))),
                ui.kv("Отклонено", int(req.get("denied", 0))),
            ],
        )
    )

    # --- Прочее (из JSON) ---
    if extra:
        blocks.append("")
        blocks.append(
            ui.section(
                ui.title("Прочее", Emo.OK, "⚙️"),
                [ui.kv(label, value) for label, value in extra.items()],
            )
        )

    if stats.generated_at_local:
        blocks.append("")
        blocks.append(f"<i>Обновлено: {stats.generated_at_local}</i>")

    return "\n".join(blocks)


async def build_stats_text(
    *,
    requests_counts: Optional[Dict[str, int]] = None,
    extra: Optional[Dict[str, int]] = None,
) -> str:
    """Посчитать и отрендерить статистику. Единственная точка для админки.

    При ошибке БД возвращает понятное сообщение, а не роняет админ-панель:
    остальные кнопки должны продолжать работать.
    """
    try:
        stats = await analytics.collect_stats(requests_counts=requests_counts)
    except Exception:
        logger.exception("Не удалось собрать статистику")
        return (
            f"{ui.title('Статистика недоступна', Emo.WARNING, '⚠️')}\n\n"
            "Не удалось прочитать базу. Подробности в логе бота.\n"
            "Остальные функции админ-панели работают."
        )

    return render_stats_text(stats, extra=extra)
