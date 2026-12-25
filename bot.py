import config
import access
import asyncio
import json
import logging
from pathlib import Path
from typing import Dict, Any, Optional, List
import time

from aiogram import Bot, Dispatcher, Router, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import StateFilter, Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, FSInputFile, CallbackQuery
from aiogram.exceptions import TelegramBadRequest

# Визуальный слой: цветные кнопки + Premium-эмодзи как иконки.
# Модуль самодостаточный: данные и БД не затрагивает, при отказе Telegram
# молча откатывается на обычное оформление.
import visual

# Учёт активности и статистика. database/analytics хранят пользователей в
# SQLite, миграция из data/users.json выполняется сама при старте и исходный
# файл не изменяет.
import analytics
import database
import middlewares
import stats_view

# Конструктор рассылки: родное форматирование Telegram (entities), кнопки,
# предпросмотр, контролируемая скорость отправки, история.
import broadcast as broadcast_mod
import broadcast_ui

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ========= CONFIG =========
BOT_TOKEN = config.get_bot_token()

# Укажите админов: по id или @username. Можно смешанно.
ADMINS = config.ADMIN_IDS | config.ADMIN_USERNAMES

# Папки и файлы
ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

REQUESTS_FILE = DATA_DIR / "requests.json"
STATS_FILE = DATA_DIR / "stats.json"
PRICES_FILE = DATA_DIR / "prices.json"
LINKS_FILE = DATA_DIR / "links.json"
GAMES_FILE = DATA_DIR / "games.json"
START_CONTENT_FILE = DATA_DIR / "start_content.json"
CATEGORY_CONTENT_FILE = DATA_DIR / "category_content.json"
FREE_ACCESS_FILE = DATA_DIR / "free_access.json"
USERS_FILE = DATA_DIR / "users.json"
BANNED_USERS_FILE = DATA_DIR / "banned_users.json"
TIMERS_FILE = DATA_DIR / "timers.json"
CATEGORIES_FILE = DATA_DIR / "categories.json"  # Новый файл для категорий
CHANNEL_IDS_FILE = DATA_DIR / "channel_ids.json"  # Новый файл для ID каналов
PAYMENT_LINKS_FILE = DATA_DIR / "payment_links.json"  # Файл для ссылок на оплату (список)
CATEGORY_PAYMENTS_FILE = DATA_DIR / "category_payments.json"  # Привязка ссылок к категориям

# Дефолтные категории (будут использоваться при первом запуске)
DEFAULT_CATEGORIES = {
	"domashka": {
		"title": "❤️То что нельзя, но здесь можно",
		"image": "domashka.jpg",
	},
	"perevody": {
		"title": "⭐️Переводы",
		"image": "perevody.jpg",
	},
	"videos": {
		"title": "📹Видосики",
		"image": "videos.jpg",
	},
	"comics": {
		"title": "🍿Те самые комиксы",
		"image": "comics.jpg",
	},
	"manhwa": {
		"title": "🍑Манхва",
		"image": "manhwa.jpg",
	},
	"all": {
		"title": "Во всех сразу",
		"image": "all.jpg",
	},
}

# Дефолтные ID каналов
DEFAULT_CHANNEL_IDS = {}

# Дефолтные данные
DEFAULT_PRICES = {
	"domashka": {"month": 800, "forever": 600},
	"perevody": {"month": 600, "forever": 600},
	"videos": {"month": 400, "forever": 600},
	"comics": {"month": 550, "forever": 600},
	"manhwa": {"month": 150, "forever": 600},
	"all": {"month": 800, "forever": 1500},
}
DEFAULT_LINKS = {}
DEFAULT_GAMES = [
	"https://store.steampowered.com/app/1",
	"https://store.steampowered.com/app/2",
	"https://store.steampowered.com/app/3",
	"https://store.steampowered.com/app/4",
	"https://store.steampowered.com/app/5",
	"https://store.steampowered.com/app/6",
]

# ========= STORAGE HELPERS =========
def _load_json(path: Path, default: Any) -> Any:
	if not path.exists():
		path.write_text(json.dumps(default, ensure_ascii=False, indent=2), encoding="utf-8")
		return default
	try:
		return json.loads(path.read_text(encoding="utf-8"))
	except Exception:
		# если битый — пересоздать
		path.write_text(json.dumps(default, ensure_ascii=False, indent=2), encoding="utf-8")
		return default


def _save_json(path: Path, data: Any) -> None:
	path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ========= CATEGORIES MANAGEMENT =========
def get_categories() -> Dict[str, Dict[str, Any]]:
	"""Получить все категории"""
	return _load_json(CATEGORIES_FILE, DEFAULT_CATEGORIES)


def set_categories(data: Dict[str, Dict[str, Any]]) -> None:
	"""Сохранить категории"""
	_save_json(CATEGORIES_FILE, data)


def get_channel_ids() -> Dict[str, str]:
	"""Получить ID каналов"""
	return _load_json(CHANNEL_IDS_FILE, DEFAULT_CHANNEL_IDS)


def set_channel_ids(data: Dict[str, str]) -> None:
	"""Сохранить ID каналов"""
	_save_json(CHANNEL_IDS_FILE, data)


def get_payment_links() -> List[Dict[str, str]]:
	"""Получить список всех ссылок на оплату"""
	default = []
	return _load_json(PAYMENT_LINKS_FILE, default)


def set_payment_links(data: List[Dict[str, str]]) -> None:
	"""Сохранить список ссылок на оплату"""
	_save_json(PAYMENT_LINKS_FILE, data)


def get_category_payments() -> Dict[str, List[str]]:
	"""Получить привязку категорий к ссылкам на оплату (category_key -> [link_id, ...])"""
	return _load_json(CATEGORY_PAYMENTS_FILE, {})


def set_category_payments(data: Dict[str, List[str]]) -> None:
	"""Сохранить привязку категорий к ссылкам"""
	_save_json(CATEGORY_PAYMENTS_FILE, data)


def get_payment_links_for_category(category_key: str) -> List[Dict[str, str]]:
	"""Получить ссылки на оплату для конкретной категории.
	Если к категории не привязаны ссылки — возвращает все ссылки."""
	all_links = get_payment_links()
	mapping = get_category_payments()
	assigned_ids = mapping.get(category_key, [])
	
	if not assigned_ids:
		# Если ничего не привязано, показываем все
		return all_links
	
	# Фильтруем по ID
	return [link for link in all_links if link.get("id") in assigned_ids]


def next_payment_link_id() -> str:
	"""Генерирует следующий ID для ссылки на оплату"""
	links = get_payment_links()
	existing_ids = {link.get("id", "") for link in links}
	i = 1
	while f"link_{i}" in existing_ids:
		i += 1
	return f"link_{i}"


def add_category(key: str, title: str, image: str = None, channel_id: str = None, 
                 month_price: int = 600, forever_price: int = 600) -> bool:
	"""Добавить новую категорию"""
	categories = get_categories()
	channel_ids = get_channel_ids()
	prices = get_prices()
	links = get_links()
	
	if key in categories:
		return False  # Категория уже существует
	
	# Добавляем категорию
	categories[key] = {
		"title": title,
		"image": image or f"{key}.jpg",
	}
	set_categories(categories)
	
	# Добавляем ID канала
	if channel_id:
		channel_ids[key] = channel_id
	else:
		channel_ids[key] = ""  # Заглушка
	set_channel_ids(channel_ids)
	
	# Добавляем цены
	prices[key] = {"month": month_price, "forever": forever_price}
	set_prices(prices)
	
	# Добавляем ссылку-заглушку
	links[key] = f"https://t.me/your_invite_{key}"
	set_links(links)
	
	logger.info(f"Added new category: {key}")
	return True


def delete_category(key: str) -> bool:
	"""Удалить категорию"""
	categories = get_categories()
	
	if key not in categories:
		return False
	
	# Не удаляем категорию "all"
	if key == "all":
		return False
	
	del categories[key]
	set_categories(categories)
	
	# Удаляем связанные данные
	channel_ids = get_channel_ids()
	if key in channel_ids:
		del channel_ids[key]
		set_channel_ids(channel_ids)
	
	prices = get_prices()
	if key in prices:
		del prices[key]
		set_prices(prices)
	
	links = get_links()
	if key in links:
		del links[key]
		set_links(links)
	
	logger.info(f"Deleted category: {key}")
	return True


# Глобальные переменные для категорий и каналов (кэшируются при запуске)
CATEGORIES = get_categories()
CHANNEL_IDS = get_channel_ids()


def get_banned_users() -> Dict[str, list]:
	return _load_json(BANNED_USERS_FILE, {})


def set_banned_users(data: Dict[str, list]) -> None:
	_save_json(BANNED_USERS_FILE, data)


def get_timers() -> Dict[str, Any]:
	return _load_json(TIMERS_FILE, {})


def set_timers(data: Dict[str, Any]) -> None:
	_save_json(TIMERS_FILE, data)


def ban_user_from_category(user_id: int, category: str) -> None:
	"""Заблокировать пользователя от повторного получения бесплатного доступа к категории"""
	banned = get_banned_users()
	if category not in banned:
		banned[category] = []
	if user_id not in banned[category]:
		banned[category].append(user_id)
	set_banned_users(banned)
	logger.info(f"Banned user {user_id} from category {category}")


def is_user_banned_from_category(user_id: int, category: str) -> bool:
	"""Проверить, заблокирован ли пользователь от категории"""
	banned = get_banned_users()
	return category in banned and user_id in banned[category]


def get_prices() -> Dict[str, Dict[str, int]]:
	return _load_json(PRICES_FILE, DEFAULT_PRICES)


def set_prices(data: Dict[str, Dict[str, int]]) -> None:
	_save_json(PRICES_FILE, data)


def get_links() -> Dict[str, str]:
	return _load_json(LINKS_FILE, DEFAULT_LINKS)


def set_links(data: Dict[str, str]) -> None:
	_save_json(LINKS_FILE, data)


def get_games() -> list:
	return _load_json(GAMES_FILE, DEFAULT_GAMES)


def get_stats() -> Dict[str, int]:
	return _load_json(STATS_FILE, {"pending": 0, "approved": 0, "denied": 0})


def set_stats(stats: Dict[str, int]) -> None:
	_save_json(STATS_FILE, stats)


def recalculate_stats() -> Dict[str, int]:
	"""Пересчитать статистику на основе реальных заявок"""
	data = get_requests()
	stats = {"pending": 0, "approved": 0, "denied": 0}
	
	for req_id, req in data.items():
		status = req.get("status", "pending")
		if status in stats:
			stats[status] += 1
	
	set_stats(stats)
	logger.info(f"Recalculated stats: {stats}")
	return stats


def clear_all_stats() -> None:
	"""Очистить всю статистику и заявки"""
	set_stats({"pending": 0, "approved": 0, "denied": 0})
	set_requests({})
	logger.info("Cleared all stats and requests")


def get_requests() -> Dict[str, Any]:
	return _load_json(REQUESTS_FILE, {})  # id -> request


def set_requests(data: Dict[str, Any]) -> None:
	_save_json(REQUESTS_FILE, data)


def clear_requests_by_status(status: str) -> int:
	"""Очистить все заявки с указанным статусом. Возвращает количество удалённых заявок."""
	data = get_requests()
	count = 0
	to_remove = []
	
	for req_id, req in data.items():
		if req.get("status") == status:
			to_remove.append(req_id)
			count += 1
	
	for req_id in to_remove:
		del data[req_id]
	
	if count > 0:
		set_requests(data)
		# Пересчитываем статистику после очистки
		recalculate_stats()
	
	return count


def get_start_content() -> Dict[str, Any]:
	return _load_json(START_CONTENT_FILE, {"text": "", "image_file_id": ""})


def set_start_content(data: Dict[str, Any]) -> None:
	_save_json(START_CONTENT_FILE, data)


def get_category_content() -> Dict[str, Dict[str, Any]]:
	return _load_json(CATEGORY_CONTENT_FILE, {})


def set_category_content(data: Dict[str, Dict[str, Any]]) -> None:
	_save_json(CATEGORY_CONTENT_FILE, data)


def get_free_access_content() -> Dict[str, Any]:
	return _load_json(FREE_ACCESS_FILE, {"text": "", "games": []})


def set_free_access_content(data: Dict[str, Any]) -> None:
	_save_json(FREE_ACCESS_FILE, data)


def get_users() -> Dict[str, Dict[str, Any]]:
    return _load_json(USERS_FILE, {})


def set_users(data: Dict[str, Dict[str, Any]]) -> None:
    _save_json(USERS_FILE, data)


def next_request_id() -> str:
	data = get_requests()
	# простой автонумератор
	base = len(data) + 1
	rid = f"req_{base}"
	while rid in data:
		base += 1
		rid = f"req_{base}"
	return rid


def is_admin(user: types.User) -> bool:
	if user.is_bot:
		return False
	if user.username and f"@{user.username}".lower() in ADMINS:
		logger.debug(f"User {user.id} ({user.username}) is admin by username")
		return True
	int_admins = {aid for aid in ADMINS if isinstance(aid, int)}
	if user.id in int_admins:
		logger.debug(f"User {user.id} is admin by ID")
		return True
	logger.debug(f"User {user.id} ({user.username}) is not admin. ADMINS: {ADMINS}, int_admins: {int_admins}")
	return False


async def add_user_to_channel_with_timer(user_id: int, category: str):
	"""Добавить пользователя в канал(ы) на 7 дней"""
	# Обновляем кэш каналов
	channel_ids = get_channel_ids()
	categories = get_categories()
	
	try:
		# Определяем список каналов для добавления
		if category == "all":
			# Для категории "all" добавляем во все каналы кроме "all"
			channels_to_add = []
			for cat_key, channel_id in channel_ids.items():
				if cat_key != "all" and channel_id and channel_id != "":
					channels_to_add.append((cat_key, channel_id))
		else:
			# Для конкретной категории добавляем только в один канал
			channel_id = channel_ids.get(category, "")
			if not channel_id or channel_id == "":
				logger.error(f"No valid channel ID for category {category}")
				return
			channels_to_add = [(category, channel_id)]
		
		if not channels_to_add:
			logger.error(f"No valid channels found for category {category}")
			await bot.send_message(
				user_id,
				f"❌ Ошибка: не найдены настроенные каналы для категории '{category}'.\n"
				f"Обратитесь к администратору."
			)
			return
		
		successful_links = []
		failed_channels = []
		
		# Обрабатываем каждый канал
		for cat_key, channel_id in channels_to_add:
			try:
				# Сначала разбаниваем пользователя (если он был забанен)
				try:
					await bot.unban_chat_member(channel_id, user_id, only_if_banned=True)
				except Exception as e:
					logger.warning(f"Could not unban user {user_id} from {cat_key}: {e}")
				
				# Проверяем, не находится ли пользователь уже в канале
				already_member = False
				try:
					member = await bot.get_chat_member(channel_id, user_id)
					if member.status in ['member', 'administrator', 'creator']:
						already_member = True
						logger.info(f"User {user_id} is already a member of channel {cat_key}")
				except Exception as check_error:
					logger.info(f"User {user_id} is not in channel {cat_key} yet, creating invite link")
				
				# Создаем персональную ссылку-приглашение для пользователя
				invite_link = await bot.create_chat_invite_link(
					chat_id=channel_id,
					member_limit=1,  # Ссылка для одного пользователя
					expire_date=int(time.time()) + (7 * 24 * 60 * 60)  # 7 дней
				)
				
				# Получаем название канала
				try:
					chat = await bot.get_chat(channel_id)
					channel_title = chat.title
				except:
					channel_title = categories.get(cat_key, {}).get("title", cat_key)
				
				successful_links.append({
					"title": channel_title,
					"link": invite_link.invite_link,
					"already_member": already_member
				})
				
				logger.info(f"Created invite link for user {user_id} to channel {cat_key}")
				
			except Exception as e:
				error_msg = str(e)
				logger.error(f"Failed to create invite link for user {user_id} to channel {cat_key}: {error_msg}")
				failed_channels.append(cat_key)
		
		# Отправляем результат пользователю
		if successful_links:
			if category == "all":
				message_text = f"🎉 Поздравляем! Вы получили бесплатный доступ ко всем каналам на 7 дней!\n\n"
			else:
				message_text = f"🎉 Поздравляем! Вы получили бесплатный доступ к каналу на 7 дней!\n\n"
			
			message_text += f"🔗 Ссылки для входа:\n\n"
			
			for link_info in successful_links:
				status_emoji = "✅" if link_info["already_member"] else "🔗"
				status_text = " (уже в канале)" if link_info["already_member"] else ""
				message_text += f"{status_emoji} {link_info['title']}{status_text}\n{link_info['link']}\n\n"
			
			message_text += f"⏰ Доступ действует 7 дней\n"
			message_text += f"❌ Повторное получение бесплатного доступа невозможно\n\n"
			message_text += f"💡 Нажмите на ссылки выше, чтобы присоединиться к каналам"
			
			await bot.send_message(user_id, message_text)
		
		# Если были ошибки, отправляем дополнительное сообщение
		if failed_channels:
			error_text = f"⚠️ Не удалось создать ссылки для некоторых каналов: {', '.join(failed_channels)}\n"
			error_text += f"Обратитесь к администратору для решения проблемы."
			await bot.send_message(user_id, error_text)
		
		# Записываем таймеры для каждого успешного канала
		timers = get_timers()
		current_time = int(time.time())
		
		for cat_key, channel_id in channels_to_add:
			if cat_key not in failed_channels:
				timer_id = f"{user_id}_{cat_key}_{current_time}"
				timers[timer_id] = {
					"user_id": user_id,
					"category": cat_key,
					"channel_id": channel_id,
					"expires_at": current_time + (7 * 24 * 60 * 60)  # 7 дней
				}
		
		set_timers(timers)
		
		logger.info(f"Added user {user_id} to {len(successful_links)} channels for 7 days")
		
	except Exception as e:
		logger.error(f"Failed to add user {user_id} to channels for category {category}: {e}")
		await bot.send_message(
			user_id,
			f"❌ Произошла критическая ошибка при создании приглашений.\n"
			f"Обратитесь к администратору для решения проблемы."
		)


async def check_and_remove_expired_timers():
	"""Проверить и удалить пользователей с истекшими таймерами"""
	try:
		timers = get_timers()
		current_time = int(time.time())
		expired_timers = []
		
		for timer_id, timer_data in timers.items():
			if timer_data["expires_at"] <= current_time:
				expired_timers.append(timer_id)
				
				# Удаляем пользователя из канала
				try:
					await bot.ban_chat_member(timer_data["channel_id"], timer_data["user_id"])
					await bot.send_message(timer_data["user_id"], 
						f"⏰ Ваш бесплатный доступ к категории {timer_data['category']} истек (7 дней прошло).")
					logger.info(f"Removed user {timer_data['user_id']} from channel {timer_data['category']}")
				except Exception as e:
					logger.error(f"Failed to remove user from channel: {e}")
		
		# Удаляем истекшие таймеры
		for timer_id in expired_timers:
			del timers[timer_id]
		
		if expired_timers:
			set_timers(timers)
			logger.info(f"Processed {len(expired_timers)} expired timers")
		
	except Exception as e:
		logger.error(f"Error in check_and_remove_expired_timers: {e}")


async def timer_checker():
	"""Периодическая проверка таймеров"""
	while True:
		try:
			await check_and_remove_expired_timers()
			await asyncio.sleep(3600)  # Проверяем каждый час
		except Exception as e:
			logger.error(f"Error in timer_checker: {e}")
			await asyncio.sleep(3600)


# Глобальное хранилище для медиагрупп (временное)
media_groups = {}
# Глобальное хранилище для медиагрупп рассылки
broadcast_media_groups = {}


def cleanup_user_media_groups(user_id: int) -> int:
	"""Очистить все активные медиагруппы пользователя и вернуть количество очищенных групп"""
	groups_to_remove = []
	for group_id, group_data in media_groups.items():
		if group_data['user_id'] == user_id:
			# Отменяем таймер если он активен
			if group_data.get('timer') and not group_data['timer'].cancelled():
				try:
					group_data['timer'].cancel()
					logger.debug(f"Cancelled timer for media group {group_id}")
				except Exception as e:
					logger.warning(f"Failed to cancel timer for media group {group_id}: {e}")
			groups_to_remove.append(group_id)

	# Удаляем группы пользователя
	for group_id in groups_to_remove:
		if group_id in media_groups:
			del media_groups[group_id]

	return len(groups_to_remove)


def cleanup_broadcast_media_groups(user_id: int) -> int:
	"""Очистить медиагруппы рассылки пользователя.

	Осталось от старого мастера рассылки: свои медиагруппы конструктор
	(broadcast_ui.py) хранит в черновике, поэтому словарь всегда пуст и вызов
	ничего не делает. Функция сохранена, т.к. вызывается из пяти мест сброса
	состояния — убирать их отдельно смысла нет.
	"""
	groups_to_remove = []
	for group_id, group_data in broadcast_media_groups.items():
		if group_data['user_id'] == user_id:
			if group_data.get('timer') and not group_data['timer'].cancelled():
				try:
					group_data['timer'].cancel()
				except Exception as e:
					logger.warning(f"Failed to cancel broadcast timer: {e}")
			groups_to_remove.append(group_id)

	for group_id in groups_to_remove:
		if group_id in broadcast_media_groups:
			del broadcast_media_groups[group_id]

	return len(groups_to_remove)


# ========= FSM =========
class FreeAccessStates(StatesGroup):
	waiting_for_screenshot = State()


class SetLinkStates(StatesGroup):
	choosing_category = State()
	waiting_for_url = State()


class EditStartStates(StatesGroup):
	choosing_edit_type = State()
	waiting_for_text = State()
	waiting_for_image = State()


class EditCategoryStates(StatesGroup):
	choosing_category = State()
	choosing_edit_type = State()
	waiting_for_text = State()
	waiting_for_image = State()


class EditFreeAccessStates(StatesGroup):
	choosing_edit_type = State()
	waiting_for_text = State()
	waiting_for_game_url = State()
	waiting_for_game_number = State()


class AddCategoryStates(StatesGroup):
	waiting_for_key = State()
	waiting_for_title = State()
	waiting_for_channel_id = State()
	waiting_for_prices = State()


class SetPaymentLinkStates(StatesGroup):
	waiting_for_link = State()  # Добавление/редактирование ссылки (формат: текст | url)
	choosing_link_to_edit = State()
	choosing_link_to_delete = State()
	choosing_category_for_assign = State()
	choosing_links_for_category = State()


# ========= BOT =========
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

# Оформление исходящих сообщений централизовано в visual.py: цвет кнопки по
# смыслу действия + Premium-эмодзи как иконка. Если Telegram отвергнет новые
# поля, запрос повторяется исходным, а оформление гаснет до перезапуска.
bot.session.middleware(visual.middleware)

storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()

# Роутер конструктора рассылки регистрируется ПЕРЕД основным: в bot.py есть
# обработчик всех "adm:*" (см. cb_admin_actions), который иначе перехватил бы
# "adm:broadcast" и конструктор не открылся бы.
dp.include_router(broadcast_ui.router)
dp.include_router(router)

# Настройка меню бота
async def set_bot_menu():
	"""Установить меню бота с командами"""
	from aiogram.types import BotCommand
	
	commands = [
		BotCommand(command="start", description="🚀 Запуск бота"),
		BotCommand(command="support", description="💬 Связь с админом")
	]
	
	await bot.set_my_commands(commands)


# ========= KEYBOARDS =========
def start_kb() -> InlineKeyboardMarkup:
	"""Динамическая клавиатура с категориями"""
	categories = get_categories()
	buttons = []
	
	# Получаем список главных категорий (те, у которых есть items)
	main_categories = []
	simple_categories = []
	
	for k, v in categories.items():
		if k == "all":
			continue  # Обрабатываем отдельно
		if "items" in v:
			main_categories.append((k, v))
		else:
			simple_categories.append((k, v))
	
	# Добавляем главные категории
	for i in range(0, len(main_categories), 2):
		row = [InlineKeyboardButton(text=main_categories[i][1]["title"], callback_data=f"cat:{main_categories[i][0]}")]
		if i + 1 < len(main_categories):
			row.append(InlineKeyboardButton(text=main_categories[i+1][1]["title"], callback_data=f"cat:{main_categories[i+1][0]}"))
		buttons.append(row)
	
	# Добавляем простые категории (для обратной совместимости)
	for i in range(0, len(simple_categories), 2):
		row = [InlineKeyboardButton(text=simple_categories[i][1]["title"], callback_data=f"cat:{simple_categories[i][0]}")]
		if i + 1 < len(simple_categories):
			row.append(InlineKeyboardButton(text=simple_categories[i+1][1]["title"], callback_data=f"cat:{simple_categories[i+1][0]}"))
		buttons.append(row)
	
	# Добавляем категорию "all" в конце
	if "all" in categories:
		buttons.append([InlineKeyboardButton(text=categories["all"]["title"], callback_data="cat:all")])
	
	return InlineKeyboardMarkup(inline_keyboard=buttons)


def back_kb() -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(text="◀️Вернуться", callback_data="back:start")
	]])


def pay_kb(category_key: str = None) -> InlineKeyboardMarkup:
	"""Клавиатура оплаты с привязанными к категории ссылками"""
	if category_key:
		links = get_payment_links_for_category(category_key)
	else:
		links = get_payment_links()
	
	buttons = []
	for link in links:
		if not link.get("url"):
			continue
		buttons.append([InlineKeyboardButton(
			text=link.get("text", "Оплатить"),
			url=link["url"]
		)])
	buttons.append([InlineKeyboardButton(text="◀️Вернуться", callback_data="back:start")])
	return InlineKeyboardMarkup(inline_keyboard=buttons)


def subscription_kb(category_key: str) -> InlineKeyboardMarkup:
	buttons = []
	# Кнопка бесплатного доступа отключена для категорий "all" и "domashka"
	if category_key not in {"all", "domashka"}:
		buttons.append([InlineKeyboardButton(text="🎁 Получить бесплатно", callback_data=f"free:{category_key}")])
	buttons.append([
		InlineKeyboardButton(text="🗓 Купить на месяц", callback_data=f"buy:month:{category_key}"),
		InlineKeyboardButton(text="◀️Вернуться", callback_data="back:start"),
	])
	return InlineKeyboardMarkup(inline_keyboard=buttons)


def free_games_kb(custom_games: list = None) -> InlineKeyboardMarkup:
	buttons = []
	
	# Используем кастомные игры если есть, иначе дефолтные
	if custom_games:
		games_to_show = custom_games
	else:
		games_to_show = get_games()
	
	for idx, url in enumerate(games_to_show, start=1):
		if url:  # Пропускаем пустые URL
			buttons.append([InlineKeyboardButton(text=f"{idx} Канал", url=url)])
	
	buttons.append([InlineKeyboardButton(text="✅ Подписался", callback_data="free:added")])
	buttons.append([InlineKeyboardButton(text="◀️Вернуться", callback_data="back:start")])
	return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_panel_kb() -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(inline_keyboard=[
		[
			InlineKeyboardButton(text="📋 Заявки (ожидают)", callback_data="adm:pending"),
			InlineKeyboardButton(text="❌ Отклонённые", callback_data="adm:denied"),
		],
		[
			InlineKeyboardButton(text="🗑 Очистить отклонённые", callback_data="adm:cleardenied"),
			InlineKeyboardButton(text="🗑 Очистить все", callback_data="adm:clearall"),
		],
		[InlineKeyboardButton(text="📊 Пересчитать статистику", callback_data="adm:recalcstats")],
		[
			InlineKeyboardButton(text="🔗 Изменить ссылки", callback_data="adm:setlinks"),
			InlineKeyboardButton(text="💳 Ссылка на оплату", callback_data="adm:setpaymentlink"),
		],
		[InlineKeyboardButton(text="✏️ Редактировать /start", callback_data="adm:editstart")],
		[InlineKeyboardButton(text="📂 Управление категориями", callback_data="adm:managecategories")],
		[InlineKeyboardButton(text="🎁 Редактировать бесплатный доступ", callback_data="adm:editfree")],
		[InlineKeyboardButton(text="📢 Рассылка", callback_data="adm:broadcast")],
		[InlineKeyboardButton(text="📊 История рассылок", callback_data="bcu:history")],
		[InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="adm:stats")],
		[InlineKeyboardButton(text="◀️ Главное меню", callback_data="adm:back")],
	])


def request_admin_kb(req_id: str) -> InlineKeyboardMarkup:
	return InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(text="✅ Принять", callback_data=f"adm:approve:{req_id}"),
		InlineKeyboardButton(text="❌ Отклонить", callback_data=f"adm:deny:{req_id}"),
	]])


# ========= HANDLERS: START =========
@router.message(StateFilter(FreeAccessStates.waiting_for_screenshot), Command("start"))
async def cmd_start_in_screenshot_state(message: types.Message, state: FSMContext):
	"""Специальный обработчик /start в состоянии ожидания скриншота"""
	try:
		logger.info(f"User {message.from_user.id} used /start while in screenshot state")
		
		# Принудительно сбрасываем состояние
		await state.clear()
		
		# Очищаем медиагруппы
		user_id = message.from_user.id
		cleaned_count = cleanup_user_media_groups(user_id)
		if cleaned_count > 0:
			logger.info(f"Cleaned up {cleaned_count} media groups for user {user_id} via /start in screenshot state")
		
		# Отправляем сообщение о сбросе
		await message.answer("✅ Состояние сброшено. Возвращаемся в главное меню.")
		
		# Вызываем обычный cmd_start
		await cmd_start(message, state)
		
	except Exception as e:
		logger.error(f"Error in cmd_start_in_screenshot_state: {e}")
		await message.answer("❌ Произошла ошибка при сбросе состояния. Попробуйте еще раз.")

async def send_main_menu_to_chat(chat_id: int):
	"""Отправить главное меню в указанный чат (используется для callback-запросов)"""
	try:
		# Обновляем кэш категорий
		categories = get_categories()
		
		# Проверяем кастомный контент
		start_content = get_start_content()
		custom_text = start_content.get("text", "")
		custom_image_id = start_content.get("image_file_id", "")

		if custom_text or custom_image_id:
			# Используем кастомный контент
			caption = custom_text or (
				"Выберите приват канал, доступ к которому хотите получить "
				"с помощью кнопок ниже 👇"
			)
			if custom_image_id:
				await bot.send_photo(chat_id, custom_image_id, caption=caption, reply_markup=start_kb())
			else:
				await bot.send_message(chat_id, caption, reply_markup=start_kb())
		else:
			# Используем дефолтный контент
			caption = (
				"Выберите приват канал, доступ к которому хотите получить "
				"с помощью кнопок ниже 👇"
			)
			photo_path = ROOT_DIR / "start.jpg"
			if photo_path.exists():
				await bot.send_photo(chat_id, FSInputFile(photo_path), caption=caption, reply_markup=start_kb())
			else:
				await bot.send_message(chat_id, caption, reply_markup=start_kb())

	except Exception as e:
		logger.error(f"Error in send_main_menu_to_chat for chat {chat_id}: {e}")
		try:
			await bot.send_message(chat_id, "Произошла ошибка. Попробуйте /start")
		except:
			pass


@router.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
	# Сбрасываем состояние пользователя при команде /start
	try:
		if state:
			await state.clear()
			logger.info(f"Reset state for user {message.from_user.id}")
	except Exception as e:
		logger.warning(f"Failed to reset state: {e}")

	# Очищаем все активные медиагруппы для этого пользователя
	user_id = message.from_user.id
	cleanup_user_media_groups(user_id)
	cleanup_broadcast_media_groups(user_id)
	
	# Запишем пользователя в базу для последующих рассылок
	try:
		users = get_users()
		uid = str(message.from_user.id)
		users[uid] = {
			"user_id": message.from_user.id,
			"username": f"@{message.from_user.username}" if message.from_user.username else "",
			"first_name": message.from_user.first_name or "",
			"last_name": message.from_user.last_name or "",
		}
		set_users(users)
		logger.info(f"User {message.from_user.id} started bot")
	except Exception as e:
		logger.warning(f"Failed to save user data: {e}")
	
	# Если пользователь - админ, показываем админ панель
	if is_admin(message.from_user):
		await cmd_admin(message)
		return
	
	# Проверяем кастомный контент
	start_content = get_start_content()
	custom_text = start_content.get("text", "")
	custom_image_id = start_content.get("image_file_id", "")
	
	if custom_text or custom_image_id:
		# Используем кастомный контент
		caption = custom_text or (
			"Выберите приват канал, доступ к которому хотите получить "
			"с помощью кнопок ниже 👇"
		)
		if custom_image_id:
			await message.answer_photo(custom_image_id, caption=caption, reply_markup=start_kb())
		else:
			await message.answer(caption, reply_markup=start_kb())
	else:
		# Используем дефолтный контент
		caption = (
			"Выберите приват канал, доступ к которому хотите получить "
			"с помощью кнопок ниже 👇"
		)
		photo_path = ROOT_DIR / "start.jpg"
		if photo_path.exists():
			await message.answer_photo(FSInputFile(photo_path), caption=caption, reply_markup=start_kb())
		else:
			await message.answer(caption, reply_markup=start_kb())


@router.message(Command("support"))
async def cmd_support(message: types.Message):
	"""Команда для связи с администратором"""
	support_text = (
		"💬 Связь с администратором\n\n"
		"Если у вас возникли вопросы или проблемы, обратитесь к администратору:\n\n"
		"👨‍💻 Поддержка: обратитесь к администратору канала\n\n"
		"📝 При обращении укажите:\n"
		"• Ваш ID: {user_id}\n"
		"• Описание проблемы\n"
		"• Скриншоты (если необходимо)\n\n"
		"⏰ Ответим в течение 24 часов"
	).format(user_id=message.from_user.id)
	
	await message.answer(support_text)


# ========= CATEGORY VIEW =========
async def show_category(chat_id: int, category_key: str):
	# Обновляем кэш
	categories = get_categories()
	category = categories.get(category_key)
	
	if not category:
		await bot.send_message(chat_id, "❌ Категория не найдена")
		return
	
	# Проверяем, является ли это главной категорией с подкатегориями
	if "items" in category:
		# Это главная категория - показываем список товаров
		await show_main_category(chat_id, category_key, category)
	else:
		# Это обычная категория/товар - показываем детали
		await show_product_category(chat_id, category_key, category)


async def show_main_category(chat_id: int, category_key: str, category: dict):
	"""Показать главную категорию с товарами"""
	category_content = get_category_content()
	custom_content = category_content.get(category_key, {})
	custom_text = custom_content.get("text", "")
	custom_image_id = custom_content.get("image_file_id", "")
	
	# Формируем текст
	text = custom_text or f"{category['title']}\n\nВыберите интересующую вас позицию:"
	
	# Формируем клавиатуру с товарами
	buttons = []
	for item in category.get("items", []):
		buttons.append([InlineKeyboardButton(
			text=f"{item['title']} - {item['price']}₽",
			callback_data=f"item:{category_key}:{item['id']}"
		)])
	
	# Добавляем кнопку "Все вместе НАВСЕГДА" если есть
	if "all_forever" in category:
		buttons.append([InlineKeyboardButton(
			text=f"💎 Все вместе НАВСЕГДА - {category['all_forever']}₽",
			callback_data=f"buyall:{category_key}"
		)])
	
	buttons.append([InlineKeyboardButton(text="◀️Вернуться", callback_data="back:start")])
	keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
	
	# Отправляем сообщение
	if custom_image_id:
		await bot.send_photo(chat_id, custom_image_id, caption=text, reply_markup=keyboard)
	else:
		image_name = category.get("image", f"{category_key}.jpg")
		image_path = ROOT_DIR / image_name
		if image_path.exists():
			await bot.send_photo(chat_id, FSInputFile(image_path), caption=text, reply_markup=keyboard)
		else:
			await bot.send_message(chat_id, text, reply_markup=keyboard)


async def show_product_category(chat_id: int, category_key: str, category: dict):
	"""Показать обычную категорию/товар"""
	# Проверяем кастомный контент для категории
	category_content = get_category_content()
	custom_content = category_content.get(category_key, {})
	custom_text = custom_content.get("text", "")
	custom_image_id = custom_content.get("image_file_id", "")
	
	if custom_text or custom_image_id:
		# Используем кастомный контент
		text = custom_text or (
			f"{category['title']}\n\n"
			f"Цена за месяц: {get_prices().get(category_key, {}).get('month', '-')} RUB (30 дней)\n"
			f"Цена навсегда: {get_prices().get(category_key, {}).get('forever', '-')} RUB\n\n"
			f"Воспользуйтесь кнопками ниже, чтобы выбрать тип подписки."
		)
		if custom_image_id:
			await bot.send_photo(chat_id, custom_image_id, caption=text, reply_markup=subscription_kb(category_key))
		else:
			await bot.send_message(chat_id, text, reply_markup=subscription_kb(category_key))
	else:
		# Используем дефолтный контент
		prices = get_prices().get(category_key, {})
		month_price = prices.get("month", "-")
		forever_price = prices.get("forever", "-")
		text = (
			f"{category['title']}\n\n"
			f"Цена за месяц: {month_price} RUB (30 дней)\n"
			f"Цена навсегда: {forever_price} RUB\n\n"
			f"Воспользуйтесь кнопками ниже, чтобы выбрать тип подписки."
		)
		image_name = category.get("image", f"{category_key}.jpg")
		image: Path = ROOT_DIR / image_name
		if image.exists():
			await bot.send_photo(chat_id, FSInputFile(image), caption=text, reply_markup=subscription_kb(category_key))
		else:
			await bot.send_message(chat_id, text, reply_markup=subscription_kb(category_key))


@router.callback_query(lambda c: c.data.startswith("cat:"))
async def cb_category(call: CallbackQuery):
	await call.answer()
	_, cat = call.data.split(":")
	await show_category(call.message.chat.id, cat)


@router.callback_query(lambda c: c.data.startswith("item:"))
async def cb_item(call: CallbackQuery):
	"""Обработчик выбора товара из главной категории"""
	await call.answer()
	parts = call.data.split(":")
	if len(parts) != 3:
		await call.message.answer("❌ Ошибка: неверный формат данных")
		return
	
	_, parent_category, item_id = parts
	
	# Показываем товар как обычную категорию
	await show_product_category(call.message.chat.id, item_id, get_categories().get(item_id, {}))


@router.callback_query(lambda c: c.data.startswith("buyall:"))
async def cb_buy_all(call: CallbackQuery):
	"""Обработчик покупки всех товаров категории навсегда"""
	await call.answer()
	_, category_key = call.data.split(":")
	
	categories = get_categories()
	category = categories.get(category_key, {})
	all_forever_price = category.get("all_forever", 0)
	
	text = (
		f"💎 Вы выбрали: Все вместе НАВСЕГДА\n"
		f"📂 Категория: {category.get('title', category_key)}\n\n"
		f"💰 Цена: {all_forever_price} RUB\n\n"
		f"Выберите удобный для вас способ оплаты с помощью кнопок ниже."
	)
	
	# Отправляем видео с инструкцией по оплате
	video_path = ROOT_DIR / "bot.mp4"
	if video_path.exists():
		try:
			await call.message.answer_video(
				FSInputFile(video_path),
				caption=text,
				reply_markup=pay_kb(category_key)
			)
		except Exception as e:
			logger.error(f"Failed to send payment video: {e}")
			await call.message.answer(text, reply_markup=pay_kb(category_key))
	else:
		await call.message.answer(text, reply_markup=pay_kb(category_key))


# Специальный обработчик для кнопки "вернуться" в состоянии ожидания скриншота
@router.callback_query(lambda c: c.data == "back:start", StateFilter(FreeAccessStates.waiting_for_screenshot))
async def cb_back_start_screenshot_state(call: CallbackQuery, state: FSMContext):
	try:
		logger.info(f"Back button pressed in screenshot state by user {call.from_user.id}")

		# Отвечаем на callback-запрос
		try:
			await call.answer()
		except Exception as e:
			logger.debug(f"Failed to answer callback for user {call.from_user.id}: {e}")

		# Очищаем все активные медиагруппы для этого пользователя
		user_id = call.from_user.id
		cleanup_user_media_groups(user_id)

		# Сбрасываем состояние
		try:
			await state.clear()
			logger.info(f"Reset state for user {call.from_user.id} in screenshot state")
		except Exception as e:
			logger.warning(f"Failed to reset state for user {call.from_user.id}: {e}")

		# Пытаемся отредактировать сообщение с кнопкой
		try:
			start_content = get_start_content()
			custom_text = start_content.get("text", "")
			custom_image_id = start_content.get("image_file_id", "")

			if custom_text or custom_image_id:
				caption = custom_text or (
					"Выберите приват канал, доступ к которому хотите получить "
					"с помощью кнопок ниже 👇"
				)
				if custom_image_id:
					# Если сообщение с фото, редактируем его
					await call.message.edit_caption(caption=caption, reply_markup=start_kb())
				else:
					# Если обычное сообщение, редактируем текст
					await call.message.edit_text(text=caption, reply_markup=start_kb())
			else:
				caption = (
					"Выберите приват канал, доступ к которому хотите получить "
					"с помощью кнопок ниже 👇"
				)
				await call.message.edit_text(text=caption, reply_markup=start_kb())

		except Exception as e:
			logger.warning(f"Failed to edit message for user {call.from_user.id}, sending new one: {e}")
			# Если не удалось отредактировать, отправляем новое сообщение
			await send_main_menu_to_chat(call.message.chat.id)

	except Exception as e:
		logger.error(f"Error in cb_back_start_screenshot_state for user {call.from_user.id}: {e}")


@router.callback_query(lambda c: c.data == "back:start")
async def cb_back_start(call: CallbackQuery, state: FSMContext):
	try:
		logger.info(f"Back button pressed by user {call.from_user.id}")

		# Сначала отвечаем на callback-запрос
		try:
			await call.answer()
		except Exception as e:
			logger.debug(f"Failed to answer callback for user {call.from_user.id}: {e}")

		# Очищаем все активные медиагруппы для этого пользователя ПЕРЕД сбросом состояния
		user_id = call.from_user.id
		cleanup_user_media_groups(user_id)
		cleanup_broadcast_media_groups(user_id)

		# Сбрасываем состояние пользователя
		try:
			current_state = await state.get_state()
			if current_state:
				logger.info(f"Current state before reset: {current_state}")
				await state.clear()
				logger.info(f"Reset state for user {call.from_user.id} via back button")
			else:
				logger.info(f"No active state for user {call.from_user.id}")
		except Exception as e:
			logger.warning(f"Failed to reset state for user {call.from_user.id}: {e}")
			# Пытаемся сбросить состояние принудительно
			try:
				await state.clear()
			except Exception as e2:
				logger.error(f"Failed to force reset state for user {call.from_user.id}: {e2}")

		# Отправляем главное меню в чат пользователя
		await send_main_menu_to_chat(call.message.chat.id)

	except Exception as e:
		logger.error(f"Error in cb_back_start for user {call.from_user.id}: {e}")


# ========= BUY =========
@router.callback_query(lambda c: c.data.startswith("buy:"))
async def cb_buy(call: CallbackQuery):
	await call.answer()
	_, plan, cat = call.data.split(":")
	prices = get_prices().get(cat, {})
	price_val = prices.get("month" if plan == "month" else "forever", "-")
	text = (
		f"👍 Вы выбрали тариф: {'Месяц (30 дней)' if plan=='month' else 'Навсегда'}\n\n"
		f"Цена: {price_val} RUB\n\n"
		f"Выберите удобный для вас способ оплаты с помощью кнопок ниже."
	)
	
	# Отправляем видео с инструкцией по оплате для всех категорий
	video_path = ROOT_DIR / "bot.mp4"
	if video_path.exists():
		try:
			await call.message.answer_video(
				FSInputFile(video_path),
				caption=text,
				reply_markup=pay_kb(cat)
			)
		except Exception as e:
			logger.error(f"Failed to send payment video: {e}")
			await call.message.edit_text(text, reply_markup=pay_kb(cat))
	else:
		logger.warning(f"Payment video not found: {video_path}")
		await call.message.edit_text(text, reply_markup=pay_kb(cat))


# ========= FREE ACCESS FLOW =========
@router.callback_query(lambda c: c.data.startswith("free:") and c.data != "free:added")
async def cb_free_entry(call: CallbackQuery, state: FSMContext):
	await call.answer()
	
	# Извлекаем категорию из callback_data
	_, category = call.data.split(":", 1)

	# Блокируем бесплатный доступ для категорий "all" и "domashka"
	if category in {"all", "domashka"}:
		await call.message.answer("❌ Бесплатный доступ для этой категории временно недоступен. Вы можете оформить подписку.")
		return
	
	# Проверяем, не заблокирован ли пользователь от этой конкретной категории
	if is_user_banned_from_category(call.from_user.id, category):
		categories = get_categories()
		await call.message.answer(f"❌ Вы уже получали бесплатный доступ к категории «{categories[category]['title']}». Повторное получение невозможно.")
		return
	
	# Сохраняем категорию в состоянии
	await state.update_data(free_category=category)
	
	# Получаем кастомный контент для бесплатного доступа
	free_content = get_free_access_content()
	custom_text = free_content.get("text", "")
	custom_games = free_content.get("games", [])
	
	if custom_text:
		rules = custom_text
	else:
		rules = (
			"Условия получения бесплатного доступа.\n\n"
			"- Внизу вы видите список игр STEAM (в виде кнопок).\n"
			"- Вам нужно добавить все эти игры себе в список желаемого, затем сделать скриншот списка, где видны все эти игры.\n"
			"- После этого, вернитесь в бота и нажмите кнопку [✅ Подписался]\n"
			"- 1 аккаунт Steam = 1 приватка (Для получения доступа сразу к нескольким приваткам вы можете использовать разные аккаунты Steam.)\n"
			"- ⏰ Бесплатный доступ предоставляется на 7 дней\n"
			"- ❌ Повторное получение бесплатного доступа к этой категории невозможно\n\n"
			"Список игр 👇"
		)
	
	await call.message.edit_text(text=rules, reply_markup=free_games_kb(custom_games))


@router.callback_query(lambda c: c.data == "free:added")
async def cb_free_added(call: CallbackQuery, state: FSMContext):
	await call.answer()
	await state.set_state(FreeAccessStates.waiting_for_screenshot)
	await call.message.answer("Пришлите скриншот подтверждающий подписку на каждый канал, минимум 6 скриншотов.")
	# отдельное сообщение, чтобы не потерять клавиатуру назад
	await call.message.answer("Нажмите «◀️Вернуться» чтобы отменить.", reply_markup=back_kb())


async def handle_media_group(message: types.Message, state: FSMContext):
	"""Обработать фото из медиагруппы"""
	group_id = message.media_group_id
	user_id = message.from_user.id
	logger.debug(f"Handling media group {group_id} for user {user_id}")

	# Проверяем, что пользователь все еще в состоянии ожидания скриншота
	try:
		current_state = await state.get_state()
		if current_state != FreeAccessStates.waiting_for_screenshot:
			logger.info(f"Ignoring media group {group_id} for user {user_id} - not in screenshot state")
			return
	except Exception as e:
		logger.warning(f"Failed to check state for media group {group_id}, user {user_id}: {e}")
		return

	# Создаем запись для группы если её нет
	if group_id not in media_groups:
		media_groups[group_id] = {
			'photos': [],
			'user_id': user_id,
			'first_message': message,
			'timer': None,
			'state': state  # Сохраняем состояние для обработки
		}

	# Добавляем фото в группу
	media_groups[group_id]['photos'].append(message.photo[-1].file_id)

	# Отменяем предыдущий таймер если он был
	if media_groups[group_id].get('timer') and not media_groups[group_id]['timer'].cancelled():
		try:
			media_groups[group_id]['timer'].cancel()
		except Exception as e:
			logger.warning(f"Failed to cancel previous timer for media group {group_id}: {e}")

	# Устанавливаем новый таймер на обработку альбома через 3 секунды
	media_groups[group_id]['timer'] = asyncio.get_running_loop().call_later(
		3.0, lambda: asyncio.create_task(process_media_group(group_id))
	)


async def process_media_group(group_id: str):
	"""Обработать собранную медиагруппу"""
	logger.debug(f"Processing media group {group_id}")
	if group_id not in media_groups:
		logger.warning(f"Media group {group_id} not found in media_groups")
		return

	group_data = media_groups[group_id]
	photos = group_data['photos']
	state = group_data['state']
	user_id = group_data['user_id']
	logger.debug(f"Media group {group_id} has {len(photos)} photos for user {user_id}")

	if not photos:
		return

	# Немедленно удаляем группу из словаря, чтобы предотвратить повторную обработку
	del media_groups[group_id]

	# Проверяем, что пользователь все еще в состоянии ожидания скриншота
	try:
		current_state = await state.get_state()
		if current_state != FreeAccessStates.waiting_for_screenshot:
			# Пользователь вышел из состояния (нажал "Вернуться"), отменяем обработку
			logger.info(f"Media group {group_id} cancelled - user exited screenshot state for user {user_id}")
			return
	except Exception as e:
		logger.warning(f"Failed to check state for media group {group_id}, user {user_id}: {e}")
		# Если не можем проверить состояние, лучше отменить обработку
		return

	# Получаем категорию из состояния
	state_data = await state.get_data()
	category = state_data.get("free_category", "all")

	# Создаем заявку с альбомом
	req_id = next_request_id()
	data = get_requests()
	data[req_id] = {
		"id": req_id,
		"user_id": user_id,
		"username": f"@{group_data['first_message'].from_user.username}" if group_data['first_message'].from_user.username else "",
		"photos": photos,  # Сохраняем как список ВСЕХ фото из альбома
		"status": "pending",
		"category": category,
	}
	set_requests(data)

	stats = get_stats()
	stats["pending"] += 1
	set_stats(stats)

	# Уведомляем пользователя с проверкой состояния
	try:
		# Повторная проверка состояния перед отправкой сообщения
		current_state = await state.get_state()
		if current_state == FreeAccessStates.waiting_for_screenshot:
			await group_data['first_message'].answer(f"✅ Альбом получен ({len(photos)} скриншотов). Заявка отправлена на проверку администратору. "
							  "Вы получите ответ в этом чате.")
		else:
			logger.info(f"Skipped user notification for media group {group_id} - user exited state")
	except Exception as e:
		logger.warning(f"Failed to notify user {user_id} about media group {group_id}: {e}")

	# Уведомляем админов
	try:
		await notify_admins_about_request(req_id, data, category, photos)
	except Exception as e:
		logger.error(f"Failed to notify admins about media group {group_id}: {e}")


async def get_admin_chat_ids() -> List[int]:
	"""Получить числовые chat_id всех админов"""
	result = []
	for admin in ADMINS:
		if isinstance(admin, int):
			result.append(admin)
		elif isinstance(admin, str) and admin.startswith("@"):
			# Для username нельзя отправлять напрямую, нужен числовой ID
			# Проверяем, есть ли этот username среди зарегистрированных пользователей
			users = get_users()
			for uid, info in users.items():
				if info.get("username", "").lower() == admin.lower():
					result.append(int(uid))
					break
	return result


async def notify_admins_about_request(req_id: str, data: dict, category: str, photos: list):
	"""Отправить уведомление админам о новой заявке (одиночное фото или альбом)"""
	categories = get_categories()
	category_title = categories.get(category, {}).get("title", category)
	admin_ids = await get_admin_chat_ids()

	if not admin_ids:
		logger.warning(f"No admin IDs found to notify about request {req_id}. "
		               f"Admins need to /start the bot first.")
		return

	for admin_id in admin_ids:
		try:
			if len(photos) == 1:
				caption = (
					f"🆕 Новая заявка #{req_id}\n"
					f"Пользователь: {data[req_id]['username'] or data[req_id]['user_id']}\n"
					f"Категория: {category_title}\n"
					f"Статус: PENDING\n"
					f"📸 Скриншот прикреплен"
				)
				await bot.send_photo(admin_id, photos[0], caption=caption, reply_markup=request_admin_kb(req_id))
			else:
				caption = (
					f"🆕 Новая заявка #{req_id} (АЛЬБОМ)\n"
					f"Пользователь: {data[req_id]['username'] or data[req_id]['user_id']}\n"
					f"Категория: {category_title}\n"
					f"Статус: PENDING\n"
					f"Фото: {len(photos)} шт."
				)
				# Отправляем альбом (максимум 10 фото)
				photos_batch = photos[:10]
				media = []
				for i, photo_file_id in enumerate(photos_batch):
					if i == 0:
						media.append(types.InputMediaPhoto(media=photo_file_id, caption=caption, parse_mode="HTML"))
					else:
						media.append(types.InputMediaPhoto(media=photo_file_id))
				await bot.send_media_group(chat_id=admin_id, media=media)

				# Кнопки управления отдельным сообщением
				await bot.send_message(
					admin_id,
					f"🎯 Заявка #{req_id} — Выберите действие:",
					reply_markup=request_admin_kb(req_id)
				)
		except Exception as e:
			logger.warning(f"Failed to notify admin {admin_id} about request {req_id}: {e}")


# Обработчик одиночных фото и медиагрупп
@router.message(lambda m: m.photo, StateFilter(FreeAccessStates.waiting_for_screenshot))
async def receive_screenshot(message: types.Message, state: FSMContext):
	# Проверяем, что пользователь все еще в правильном состоянии
	try:
		current_state = await state.get_state()
		if current_state != FreeAccessStates.waiting_for_screenshot:
			logger.info(f"User {message.from_user.id} sent photo but is not in screenshot state anymore")
			return
	except Exception as e:
		logger.warning(f"Failed to check state for user {message.from_user.id}: {e}")
		return
	
	# Проверяем, является ли фото частью альбома
	if hasattr(message, 'media_group_id') and message.media_group_id:
		# Это часть альбома, сохраняем для обработки
		await handle_media_group(message, state)
	else:
		# Одиночное фото, обрабатываем сразу
		await process_screenshot(message, state)


async def process_screenshot(message: types.Message, state: FSMContext):
	"""Обработать одиночный скриншот"""
	photo = message.photo[-1]
	req_id = next_request_id()

	# Получаем категорию из состояния
	state_data = await state.get_data()
	category = state_data.get("free_category", "all")

	# сохраняем file_id в список
	data = get_requests()
	data[req_id] = {
		"id": req_id,
		"user_id": message.from_user.id,
		"username": f"@{message.from_user.username}" if message.from_user.username else "",
		"photos": [photo.file_id],  # Сохраняем как список для единообразия
		"status": "pending",
		"category": category,
	}
	set_requests(data)
	stats = get_stats()
	stats["pending"] += 1
	set_stats(stats)

	# уведомляем пользователя
	await message.answer("✅ Скриншот получен. Заявка отправлена на проверку администратору. "
						  "Вы получите ответ в этом чате.")

	# уведомляем админов
	await notify_admins_about_request(req_id, data, category, [photo.file_id])


# ========= ADMIN PANEL =========
async def build_admin_stats_text() -> str:
	"""Текст админ-панели: статистика из БД + счётчики из JSON.

	Единая точка для `/admin`, «Обновить» и «Пересчитать» — раньше эти три
	места считали статистику по-своему и успели разойтись.

	Заявки, таймеры и блокировки по категориям остались в JSON, поэтому
	приходят сюда отдельно, а не из БД.
	"""
	requests_counts = recalculate_stats()
	timers = get_timers()
	banned = get_banned_users()

	text = await stats_view.build_stats_text(
		requests_counts=requests_counts,
		extra={
			"Активных таймеров": len(timers),
			"Заблокировано по категориям": sum(len(u) for u in banned.values()),
		},
	)
	return f"{text}\n\nВыберите действие:"


@router.message(Command("admin"))
async def cmd_admin(message: types.Message):
	try:
		if not is_admin(message.from_user):
			return
		logger.info(f"Admin panel accessed by {message.from_user.id}")

		text = await build_admin_stats_text()
		await message.answer(text, reply_markup=admin_panel_kb())
	except Exception as e:
		logger.error(f"Error in admin command: {e}")
		await message.answer("Произошла ошибка при загрузке админ панели")


@router.message(Command("checktimers"))
async def cmd_check_timers(message: types.Message):
	if not is_admin(message.from_user):
		return
	try:
		await check_and_remove_expired_timers()
		timers = get_timers()
		await message.answer(f"✅ Проверка таймеров завершена.\nАктивных таймеров: {len(timers)}")
	except Exception as e:
		logger.error(f"Error in check_timers command: {e}")
		await message.answer("❌ Ошибка при проверке таймеров")


@router.message(Command("getchannelid"))
async def cmd_get_channel_id(message: types.Message):
	"""Команда для получения ID канала (перешлите сообщение из канала)"""
	if not is_admin(message.from_user):
		return
	
	if message.forward_from_chat:
		chat_id = message.forward_from_chat.id
		chat_title = message.forward_from_chat.title
		await message.answer(
			f"📋 Информация о канале:\n"
			f"Название: {chat_title}\n"
			f"ID: {chat_id}\n\n"
			f"Скопируйте этот ID и используйте при добавлении категории"
		)
	else:
		await message.answer(
			"❌ Перешлите сообщение из канала, чтобы получить его ID.\n"
			"1. Зайдите в нужный канал\n"
			"2. Перешлите любое сообщение из канала боту\n"
			"3. Бот покажет ID канала"
		)


@router.message(Command("bannedusers"))
async def cmd_banned_users(message: types.Message):
	"""Команда для просмотра заблокированных пользователей по категориям"""
	if not is_admin(message.from_user):
		return
	
	try:
		banned = get_banned_users()
		if not banned:
			await message.answer("📋 Заблокированных пользователей нет.")
			return
		
		categories = get_categories()
		text = "📋 Заблокированные пользователи по категориям:\n\n"
		for category, user_ids in banned.items():
			if user_ids:
				category_title = categories.get(category, {}).get("title", category)
				text += f"🔒 {category_title}: {len(user_ids)} пользователей\n"
		
		await message.answer(text)
	except Exception as e:
		logger.error(f"Error in banned_users command: {e}")
		await message.answer("❌ Ошибка при получении списка заблокированных пользователей")


@router.message(Command("checkchannels"))
async def cmd_check_channels(message: types.Message):
	"""Команда для проверки конфигурации каналов и прав бота"""
	if not is_admin(message.from_user):
		return
	
	try:
		channel_ids = get_channel_ids()
		categories = get_categories()
		text = "📋 Проверка конфигурации каналов:\n\n"
		
		for category, channel_id in channel_ids.items():
			category_title = categories.get(category, {}).get("title", category)
			
			# Проверяем, не является ли ID заглушкой
			if channel_id == "":
				text += f"❌ {category_title}: ID не настроен (используется заглушка)\n"
				continue
			
			# Проверяем доступ к каналу
			try:
				chat = await bot.get_chat(channel_id)
				text += f"✅ {category_title}: {chat.title} (ID: {channel_id})\n"
				
				# Проверяем права бота в канале
				try:
					bot_member = await bot.get_chat_member(channel_id, bot.id)
					if bot_member.status in ['administrator', 'creator']:
						text += f"   ✅ Бот является администратором\n"
					else:
						text += f"   ❌ Бот НЕ является администратором (статус: {bot_member.status})\n"
				except Exception as perm_error:
					text += f"   ❌ Ошибка проверки прав: {perm_error}\n"
					
			except Exception as chat_error:
				text += f"❌ {category_title}: Ошибка доступа к каналу - {chat_error}\n"
		
		text += f"\n💡 Для настройки ID каналов используйте команду /getchannelid"
		await message.answer(text)
		
	except Exception as e:
		logger.error(f"Error in check_channels command: {e}")
		await message.answer("❌ Ошибка при проверке каналов")


# ========= BROADCAST =========
# Конструктор рассылки живёт в broadcast_ui.py, движок отправки — в
# broadcast.py. Старый мастер (asyncio.gather пачками по 10 без учёта
# лимитов Telegram, потеря форматирования, отсутствие предпросмотра)
# удалён целиком: его заменяют bcu:*-обработчики.

# ========= ADD CATEGORY =========
@router.callback_query(lambda c: c.data == "adm:addcategory")
async def cb_add_category_start(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	
	await call.answer()
	await state.set_state(AddCategoryStates.waiting_for_key)
	
	kb = InlineKeyboardMarkup(inline_keyboard=[
		[InlineKeyboardButton(text="❌ Отмена", callback_data="adm:back")]
	])
	
	await call.message.answer(
		"➕ <b>Добавление новой категории</b>\n\n"
		"Шаг 1/4: Введите ключ категории (латинские буквы, без пробелов).\n"
		"Например: <code>new_category</code>\n\n"
		"Этот ключ используется для внутренней идентификации.",
		parse_mode="HTML",
		reply_markup=kb
	)


@router.message(StateFilter(AddCategoryStates.waiting_for_key))
async def add_category_key(message: types.Message, state: FSMContext):
	if not is_admin(message.from_user):
		return
	
	key = message.text.strip().lower()
	
	# Проверяем формат ключа
	if not key.replace("_", "").replace("-", "").isalnum():
		await message.answer("❌ Ключ может содержать только латинские буквы, цифры, подчёркивание и дефис. Попробуйте снова:")
		return
	
	# Проверяем на существование
	categories = get_categories()
	if key in categories:
		await message.answer(f"❌ Категория с ключом '{key}' уже существует. Введите другой ключ:")
		return
	
	await state.update_data(category_key=key)
	await state.set_state(AddCategoryStates.waiting_for_title)
	
	await message.answer(
		f"✅ Ключ: <code>{key}</code>\n\n"
		"Шаг 2/4: Введите название категории (с эмодзи).\n"
		"Например: <code>🔥 Новая категория</code>",
		parse_mode="HTML"
	)


@router.message(StateFilter(AddCategoryStates.waiting_for_title))
async def add_category_title(message: types.Message, state: FSMContext):
	if not is_admin(message.from_user):
		return
	
	title = message.text.strip()
	
	if len(title) < 2:
		await message.answer("❌ Название слишком короткое. Попробуйте снова:")
		return
	
	await state.update_data(category_title=title)
	await state.set_state(AddCategoryStates.waiting_for_channel_id)
	
	kb = InlineKeyboardMarkup(inline_keyboard=[
		[InlineKeyboardButton(text="⏭ Пропустить", callback_data="addcat:skip_channel")]
	])
	
	await message.answer(
		f"✅ Название: {title}\n\n"
		"Шаг 3/4: Введите ID канала для этой категории.\n\n"
		"💡 Чтобы получить ID канала:\n"
		"1. Перешлите сообщение из канала боту с командой /getchannelid\n"
		"2. Скопируйте полученный ID\n\n"
		"Или нажмите 'Пропустить' для настройки позже.",
		reply_markup=kb
	)


@router.callback_query(lambda c: c.data == "addcat:skip_channel", StateFilter(AddCategoryStates.waiting_for_channel_id))
async def cb_add_category_skip_channel(call: CallbackQuery, state: FSMContext):
	await call.answer()
	await state.update_data(channel_id=None)
	await state.set_state(AddCategoryStates.waiting_for_prices)
	
	await call.message.answer(
		"⏭ ID канала пропущен (можно настроить позже)\n\n"
		"Шаг 4/4: Введите цены для категории в формате:\n"
		"<code>месяц навсегда</code>\n\n"
		"Например: <code>500 1000</code>\n"
		"• 500 - цена за месяц\n"
		"• 1000 - цена навсегда",
		parse_mode="HTML"
	)


@router.message(StateFilter(AddCategoryStates.waiting_for_channel_id))
async def add_category_channel_id(message: types.Message, state: FSMContext):
	if not is_admin(message.from_user):
		return
	
	channel_id = message.text.strip()
	
	# Проверяем формат ID (должен начинаться с -100)
	if not channel_id.startswith("-100"):
		await message.answer("❌ ID канала должен начинаться с -100. Попробуйте снова или используйте команду /getchannelid:")
		return
	
	await state.update_data(channel_id=channel_id)
	await state.set_state(AddCategoryStates.waiting_for_prices)
	
	await message.answer(
		f"✅ ID канала: <code>{channel_id}</code>\n\n"
		"Шаг 4/4: Введите цены для категории в формате:\n"
		"<code>месяц навсегда</code>\n\n"
		"Например: <code>500 1000</code>\n"
		"• 500 - цена за месяц\n"
		"• 1000 - цена навсегда",
		parse_mode="HTML"
	)


@router.message(StateFilter(AddCategoryStates.waiting_for_prices))
async def add_category_prices(message: types.Message, state: FSMContext):
	if not is_admin(message.from_user):
		return
	
	try:
		parts = message.text.strip().split()
		if len(parts) != 2:
			raise ValueError("Нужно ровно 2 числа")
		
		month_price = int(parts[0])
		forever_price = int(parts[1])
		
		if month_price < 0 or forever_price < 0:
			raise ValueError("Цены не могут быть отрицательными")
		
	except (ValueError, IndexError) as e:
		await message.answer("❌ Неверный формат. Введите два числа через пробел:\n<code>500 1000</code>", parse_mode="HTML")
		return
	
	# Получаем все данные из состояния
	data = await state.get_data()
	key = data.get("category_key")
	title = data.get("category_title")
	channel_id = data.get("channel_id")
	
	# Добавляем категорию
	success = add_category(
		key=key,
		title=title,
		channel_id=channel_id,
		month_price=month_price,
		forever_price=forever_price
	)
	
	await state.clear()
	
	if success:
		# Обновляем глобальные переменные
		global CATEGORIES, CHANNEL_IDS
		CATEGORIES = get_categories()
		CHANNEL_IDS = get_channel_ids()
		
		await message.answer(
			f"✅ <b>Категория успешно добавлена!</b>\n\n"
			f"🔑 Ключ: <code>{key}</code>\n"
			f"📝 Название: {title}\n"
			f"💰 Цена за месяц: {month_price} RUB\n"
			f"💎 Цена навсегда: {forever_price} RUB\n"
			f"📢 ID канала: {channel_id or 'не настроен'}",
			parse_mode="HTML"
		)
	else:
		await message.answer("❌ Ошибка при добавлении категории. Возможно, она уже существует.")


# ========= DELETE CATEGORY =========
@router.callback_query(lambda c: c.data == "adm:deletecategory")
async def cb_delete_category_list(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	
	await call.answer()
	
	categories = get_categories()
	buttons = []
	
	for key, cat_data in categories.items():
		if key != "all":  # Нельзя удалить категорию "all"
			buttons.append([InlineKeyboardButton(text=cat_data["title"], callback_data=f"delcat:{key}")])
	
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")])
	
	if len(buttons) <= 1:
		await call.message.answer("❌ Нет категорий для удаления (категорию 'all' удалить нельзя).")
		return
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	await call.message.answer("🗑 Выберите категорию для удаления:", reply_markup=kb)


@router.callback_query(lambda c: c.data.startswith("delcat:"))
async def cb_delete_category_confirm(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	
	key = call.data.split(":")[1]
	categories = get_categories()
	
	if key not in categories:
		await call.answer("Категория не найдена", show_alert=True)
		return
	
	title = categories[key]["title"]
	
	kb = InlineKeyboardMarkup(inline_keyboard=[
		[
			InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"delcatconfirm:{key}"),
			InlineKeyboardButton(text="❌ Отмена", callback_data="adm:back")
		]
	])
	
	await call.message.answer(
		f"⚠️ <b>Подтверждение удаления</b>\n\n"
		f"Вы уверены, что хотите удалить категорию:\n"
		f"«{title}»\n\n"
		f"❗️ Это действие нельзя отменить!",
		parse_mode="HTML",
		reply_markup=kb
	)


@router.callback_query(lambda c: c.data.startswith("delcatconfirm:"))
async def cb_delete_category_execute(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	
	key = call.data.split(":")[1]
	
	success = delete_category(key)
	
	if success:
		# Обновляем глобальные переменные
		global CATEGORIES, CHANNEL_IDS
		CATEGORIES = get_categories()
		CHANNEL_IDS = get_channel_ids()
		
		await call.message.answer(f"✅ Категория '{key}' успешно удалена.")
	else:
		await call.message.answer(f"❌ Не удалось удалить категорию '{key}'.")
	
	await call.answer()


@router.callback_query(lambda c: c.data == "cancel_action")
async def cb_cancel_action(call: CallbackQuery, state: FSMContext):
	try:
		# Очищаем медиагруппы для всех пользователей
		user_id = call.from_user.id
		cleanup_user_media_groups(user_id)
		cleanup_broadcast_media_groups(user_id)
		
		await state.clear()
		await call.answer("❌ Действие отменено")
		
		if is_admin(call.from_user):
			await call.message.edit_text(text="Действие отменено. Используйте /admin для входа в админ панель.")
			logger.info(f"Admin {call.from_user.id} cancelled action")
		else:
			await call.message.edit_text(text="Действие отменено. Используйте /start для возврата в главное меню.")
			logger.info(f"User {call.from_user.id} cancelled action")
		
	except Exception as e:
		logger.error(f"Error in cancel action: {e}")
		await call.answer("Произошла ошибка", show_alert=True)

@router.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
	try:
		# Очищаем медиагруппы для всех пользователей
		user_id = message.from_user.id
		cleanup_user_media_groups(user_id)
		cleanup_broadcast_media_groups(user_id)
		
		await state.clear()
		await message.answer("❌ Действие отменено.")
		
		if is_admin(message.from_user):
			logger.info(f"Admin {message.from_user.id} cancelled via command")
		else:
			logger.info(f"User {message.from_user.id} cancelled via command")
		
	except Exception as e:
		logger.error(f"Error in cancel command: {e}")
		await message.answer("Произошла ошибка при отмене")


@router.callback_query(lambda c: c.data.startswith("adm:") and c.data != "adm:back")
async def cb_admin(call: CallbackQuery, state: FSMContext):
	try:
		if not is_admin(call.from_user):
			await call.answer("Нет доступа", show_alert=True)
			return

		parts = call.data.split(":")
		action = parts[1]
		logger.info(f"Admin action: {action} by user {call.from_user.id}")
		
		categories = get_categories()
		channel_ids = get_channel_ids()

		if action == "pending":
			await call.answer()
			await send_requests_list(call.message.chat.id, status="pending")
		elif action == "denied":
			await call.answer()
			await send_requests_list(call.message.chat.id, status="denied", offer_review=True)
		elif action == "approve":
			await call.answer()
			req_id = parts[2]
			await admin_decide(req_id, approve=True, chat_id=call.message.chat.id)
		elif action == "deny":
			await call.answer()
			req_id = parts[2]
			await admin_decide(req_id, approve=False, chat_id=call.message.chat.id)
		elif action == "stats":
			await call.answer()
			text = await build_admin_stats_text()
			# Обновляем сообщение на месте, а не плодим новые: у админа при
			# каждом «Обновить» иначе растёт лента одинаковых простыней.
			try:
				await call.message.edit_text(text, reply_markup=admin_panel_kb())
			except TelegramBadRequest as exc:
				# «message is not modified» — статистика не изменилась с прошлого
				# нажатия. Это не ошибка, просто сообщаем во всплывашке.
				if "not modified" in str(exc).lower():
					await call.answer("Данные не изменились", show_alert=False)
				else:
					raise
		elif action == "recalcstats":
			await call.answer("Пересчитываю…")
			text = await build_admin_stats_text()
			try:
				await call.message.edit_text(text, reply_markup=admin_panel_kb())
			except TelegramBadRequest as exc:
				if "not modified" not in str(exc).lower():
					raise
		elif action == "setlinks":
			await call.answer()
			await state.set_state(SetLinkStates.choosing_category)
			buttons = []
			category_items = list(categories.items())
			# Organize into rows of 2
			for i in range(0, len(category_items), 2):
				row = [InlineKeyboardButton(text=category_items[i][1]["title"], callback_data=f"setlink:{category_items[i][0]}")]
				if i + 1 < len(category_items):
					row.append(InlineKeyboardButton(text=category_items[i+1][1]["title"], callback_data=f"setlink:{category_items[i+1][0]}"))
				buttons.append(row)
			buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")])
			kb = InlineKeyboardMarkup(inline_keyboard=buttons)
			await call.message.answer("Выберите приватку для изменения ссылки:", reply_markup=kb)
		elif action == "editstart":
			await call.answer()
			await state.set_state(EditStartStates.choosing_edit_type)
			kb = InlineKeyboardMarkup(inline_keyboard=[
				[InlineKeyboardButton(text="📝 Изменить текст", callback_data="editstart:text")],
				[InlineKeyboardButton(text="🖼 Изменить картинку", callback_data="editstart:image")],
				[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")]
			])
			await call.message.answer("Что хотите изменить в /start сообщении?", reply_markup=kb)
		elif action == "editcategory":
			await call.answer()
			await state.set_state(EditCategoryStates.choosing_category)
			buttons = []
			category_items = list(categories.items())
			# Organize into rows of 2
			for i in range(0, len(category_items), 2):
				row = [InlineKeyboardButton(text=category_items[i][1]["title"], callback_data=f"editcat:{category_items[i][0]}")]
				if i + 1 < len(category_items):
					row.append(InlineKeyboardButton(text=category_items[i+1][1]["title"], callback_data=f"editcat:{category_items[i+1][0]}"))
				buttons.append(row)
			buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")])
			kb = InlineKeyboardMarkup(inline_keyboard=buttons)
			await call.message.answer("Выберите категорию для редактирования:", reply_markup=kb)
		elif action == "editfree":
			await call.answer()
			await state.set_state(EditFreeAccessStates.choosing_edit_type)
			kb = InlineKeyboardMarkup(inline_keyboard=[
				[InlineKeyboardButton(text="📝 Изменить текст", callback_data="editfree:text")],
				[InlineKeyboardButton(text="🎮 Добавить/изменить игру", callback_data="editfree:game")],
				[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")]
			])
			await call.message.answer("Что хотите изменить в разделе бесплатного доступа?", reply_markup=kb)
		elif action == "managecategories":
			await call.answer()
			# Показываем меню управления категориями
			text = "📂 Управление категориями\n\nВыберите действие:"
			kb = InlineKeyboardMarkup(inline_keyboard=[
				[InlineKeyboardButton(text="📝 Редактировать категории", callback_data="adm:editcategory")],
				[InlineKeyboardButton(text="➕ Добавить категорию", callback_data="adm:addcategory")],
				[InlineKeyboardButton(text="➖ Удалить категорию", callback_data="adm:deletecategory")],
				[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")]
			])
			await call.message.answer(text, reply_markup=kb)
		elif action == "setpaymentlink":
			await call.answer()
			# Показываем меню управления ссылками на оплату
			links = get_payment_links()
			text = "💳 <b>Управление ссылками на оплату</b>\n\n"
			if links:
				text += "📋 Текущие ссылки:\n"
				for i, link in enumerate(links, 1):
					text += f"{i}. <b>{link.get('text', '—')}</b>\n   {link.get('url', '—')}\n   ID: <code>{link.get('id', '—')}</code>\n\n"
			else:
				text += "Ссылок пока нет.\n\n"
			text += "Выберите действие:"
			
			kb = InlineKeyboardMarkup(inline_keyboard=[
				[InlineKeyboardButton(text="➕ Добавить ссылку", callback_data="paylinks:add")],
				[InlineKeyboardButton(text="✏️ Редактировать ссылку", callback_data="paylinks:edit")],
				[InlineKeyboardButton(text="🗑 Удалить ссылку", callback_data="paylinks:delete")],
				[InlineKeyboardButton(text="🔗 Привязать к категории", callback_data="paylinks:assign")],
				[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:back")]
			])
			await call.message.answer(text, reply_markup=kb)
		elif action == "cleardenied":
			await call.answer()
			count = clear_requests_by_status("denied")
			await call.message.answer(f"✅ Удалено отклонённых заявок: {count}")
			logger.info(f"Admin {call.from_user.id} cleared {count} denied requests")
		elif action == "clearall":
			await call.answer()
			clear_all_stats()
			await call.message.answer("✅ Все заявки и статистика очищены.")
			logger.info(f"Admin {call.from_user.id} cleared all requests and stats")
		# Обработка "back" вынесена в отдельный обработчик cb_global_back (не обрабатываем здесь)
			
	except Exception as e:
		logger.error(f"Error in admin callback: {e}")
		await call.answer("Произошла ошибка", show_alert=True)


@router.callback_query(lambda c: c.data.startswith("setlink:"), StateFilter(SetLinkStates.choosing_category))
async def cb_setlink_choose(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		return
	_, cat = call.data.split(":")
	categories = get_categories()
	await state.update_data(cat=cat)
	await state.set_state(SetLinkStates.waiting_for_url)
	await call.message.answer(f"Пришлите новую ссылку приглашения для «{categories[cat]['title']}» одним сообщением.")


@router.message(StateFilter(SetLinkStates.waiting_for_url))
async def setlink_url(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		# Проверяем на команду отмены
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено. Используйте /admin для входа в админ панель.")
			return
		
		data = await state.get_data()
		cat = data.get("cat")
		url = message.text.strip()
		links = get_links()
		links[cat] = url
		_save_json(LINKS_FILE, links)
		categories = get_categories()
		await message.answer(f"Ссылка для «{categories[cat]['title']}» обновлена:\n{url}")
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated link for {cat}")
		
	except Exception as e:
		logger.error(f"Error in setlink_url: {e}")
		await message.answer("Произошла ошибка при обновлении ссылки")


@router.message(StateFilter(SetPaymentLinkStates.waiting_for_link))
async def set_payment_link_handler(message: types.Message, state: FSMContext):
	"""Обработчик ввода новой/редактируемой ссылки на оплату"""
	try:
		if not is_admin(message.from_user):
			return
		
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено.")
			return
		
		text = message.text.strip()
		
		if "|" not in text:
			await message.answer(
				"❌ Неверный формат. Используйте:\n"
				"<code>текст кнопки | URL</code>\n\n"
				"Например:\n<code>Оплатить картой | https://t.me/YourBot</code>",
				parse_mode="HTML"
			)
			return
		
		parts = text.split("|", 1)
		button_text = parts[0].strip()
		url = parts[1].strip()
		
		if not button_text or not url:
			await message.answer("❌ Текст и URL не могут быть пустыми. Попробуйте снова:")
			return
		
		data = await state.get_data()
		edit_link_id = data.get("edit_link_id")  # Если редактируем существующую
		
		links = get_payment_links()
		
		if edit_link_id:
			# Редактируем существующую ссылку
			for link in links:
				if link.get("id") == edit_link_id:
					link["text"] = button_text
					link["url"] = url
					break
			await message.answer(
				f"✅ Ссылка обновлена:\n"
				f"Текст: {button_text}\n"
				f"URL: {url}"
			)
		else:
			# Добавляем новую ссылку
			new_id = next_payment_link_id()
			links.append({"id": new_id, "text": button_text, "url": url})
			await message.answer(
				f"✅ Ссылка добавлена:\n"
				f"ID: <code>{new_id}</code>\n"
				f"Текст: {button_text}\n"
				f"URL: {url}",
				parse_mode="HTML"
			)
		
		set_payment_links(links)
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated payment links")
		
	except Exception as e:
		logger.error(f"Error in set_payment_link_handler: {e}")
		await message.answer("Произошла ошибка при обновлении ссылки на оплату")


# ========= PAYMENT LINKS CALLBACKS =========
@router.callback_query(lambda c: c.data == "paylinks:add")
async def cb_paylinks_add(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	await state.set_state(SetPaymentLinkStates.waiting_for_link)
	await state.update_data(edit_link_id=None)
	
	kb = InlineKeyboardMarkup(inline_keyboard=[
		[InlineKeyboardButton(text="◀️ Отмена", callback_data="adm:setpaymentlink")]
	])
	await call.message.answer(
		"➕ <b>Добавление новой ссылки на оплату</b>\n\n"
		"Отправьте ссылку в формате:\n"
		"<code>текст кнопки | URL</code>\n\n"
		"Примеры:\n"
		"<code>Оплатить картой RUB | https://t.me/YourBot</code>\n"
		"<code>Оплатить крипто USDT | https://t.me/CryptoBot</code>",
		parse_mode="HTML",
		reply_markup=kb
	)


@router.callback_query(lambda c: c.data == "paylinks:edit")
async def cb_paylinks_edit(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	
	links = get_payment_links()
	if not links:
		await call.message.answer("❌ Нет ссылок для редактирования.")
		return
	
	buttons = []
	for link in links:
		if not link.get("url"):
			continue
		buttons.append([InlineKeyboardButton(
			text=f"✏️ {link.get('text', '—')}",
			callback_data=f"paylinkedit:{link.get('id')}"
		)])
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm:setpaymentlink")])
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	await call.message.answer("Выберите ссылку для редактирования:", reply_markup=kb)


@router.callback_query(lambda c: c.data.startswith("paylinkedit:"))
async def cb_paylinks_edit_choose(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	
	link_id = call.data.split(":")[1]
	await state.set_state(SetPaymentLinkStates.waiting_for_link)
	await state.update_data(edit_link_id=link_id)
	
	# Показываем текущие данные ссылки
	links = get_payment_links()
	current = next((l for l in links if l.get("id") == link_id), None)
	current_text = current.get("text", "—") if current else "—"
	current_url = current.get("url", "—") if current else "—"
	
	kb = InlineKeyboardMarkup(inline_keyboard=[
		[InlineKeyboardButton(text="◀️ Отмена", callback_data="adm:setpaymentlink")]
	])
	await call.message.answer(
		f"✏️ <b>Редактирование ссылки</b>\n\n"
		f"Текущий текст: {current_text}\n"
		f"Текущий URL: {current_url}\n\n"
		f"Отправьте новые данные в формате:\n"
		f"<code>текст кнопки | URL</code>",
		parse_mode="HTML",
		reply_markup=kb
	)


@router.callback_query(lambda c: c.data == "paylinks:delete")
async def cb_paylinks_delete(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	
	links = get_payment_links()
	if not links:
		await call.message.answer("❌ Нет ссылок для удаления.")
		return
	
	if len(links) == 1:
		await call.message.answer("❌ Нельзя удалить единственную ссылку. Добавьте новую перед удалением.")
		return
	
	buttons = []
	for link in links:
		if not link.get("url"):
			continue
		buttons.append([InlineKeyboardButton(
			text=f"🗑 {link.get('text', '—')}",
			callback_data=f"paylinkdel:{link.get('id')}"
		)])
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm:setpaymentlink")])
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	await call.message.answer("Выберите ссылку для удаления:", reply_markup=kb)


@router.callback_query(lambda c: c.data.startswith("paylinkdel:"))
async def cb_paylinks_delete_confirm(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	
	link_id = call.data.split(":")[1]
	links = get_payment_links()
	
	# Удаляем ссылку
	links = [l for l in links if l.get("id") != link_id]
	set_payment_links(links)
	
	# Убираем ссылку из всех привязок
	mapping = get_category_payments()
	for cat_key in mapping:
		if link_id in mapping[cat_key]:
			mapping[cat_key].remove(link_id)
	set_category_payments(mapping)
	
	await call.message.answer(f"✅ Ссылка удалена.")
	logger.info(f"Admin {call.from_user.id} deleted payment link {link_id}")


@router.callback_query(lambda c: c.data == "paylinks:assign")
async def cb_paylinks_assign(call: CallbackQuery, state: FSMContext):
	"""Выбор категории для привязки ссылок оплаты"""
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	
	categories = get_categories()
	mapping = get_category_payments()
	all_links = get_payment_links()
	
	buttons = []
	for key, cat_data in categories.items():
		assigned = mapping.get(key, [])
		count = len(assigned) if assigned else len(all_links)
		label = f"{'✅' if assigned else '🔄'} {cat_data['title']} ({count} ссылок)"
		buttons.append([InlineKeyboardButton(text=label, callback_data=f"payassign:{key}")])
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm:setpaymentlink")])
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	await call.message.answer(
		"🔗 <b>Привязка ссылок к категориям</b>\n\n"
		"✅ — привязаны конкретные ссылки\n"
		"🔄 — показываются все ссылки (по умолчанию)\n\n"
		"Выберите категорию:",
		parse_mode="HTML",
		reply_markup=kb
	)


@router.callback_query(lambda c: c.data.startswith("payassign:"))
async def cb_paylinks_assign_category(call: CallbackQuery, state: FSMContext):
	"""Показать список ссылок для привязки к выбранной категории"""
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	await call.answer()
	
	category_key = call.data.split(":")[1]
	categories = get_categories()
	category_title = categories.get(category_key, {}).get("title", category_key)
	
	all_links = get_payment_links()
	mapping = get_category_payments()
	assigned = mapping.get(category_key, [])
	
	buttons = []
	for link in all_links:
		link_id = link.get("id")
		is_assigned = link_id in assigned
		emoji = "✅" if is_assigned else "⬜"
		buttons.append([InlineKeyboardButton(
			text=f"{emoji} {link.get('text', '—')}",
			callback_data=f"paytoggle:{category_key}:{link_id}"
		)])
	
	buttons.append([InlineKeyboardButton(text="🔄 Сбросить (все ссылки)", callback_data=f"payreset:{category_key}")])
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="paylinks:assign")])
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	await call.message.answer(
		f"🔗 Категория: <b>{category_title}</b>\n\n"
		f"Отметьте ссылки, которые будут показываться при оплате этой категории.\n"
		f"Если ничего не выбрано — показываются все ссылки.",
		parse_mode="HTML",
		reply_markup=kb
	)


@router.callback_query(lambda c: c.data.startswith("paytoggle:"))
async def cb_paylinks_toggle(call: CallbackQuery, state: FSMContext):
	"""Переключить привязку ссылки к категории"""
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	
	parts = call.data.split(":")
	category_key = parts[1]
	link_id = parts[2]
	
	mapping = get_category_payments()
	assigned = mapping.get(category_key, [])
	
	if link_id in assigned:
		assigned.remove(link_id)
	else:
		assigned.append(link_id)
	
	mapping[category_key] = assigned
	set_category_payments(mapping)
	
	await call.answer("Обновлено!")
	
	# Перерисовываем клавиатуру
	categories = get_categories()
	category_title = categories.get(category_key, {}).get("title", category_key)
	all_links = get_payment_links()
	
	buttons = []
	for link in all_links:
		lid = link.get("id")
		is_assigned = lid in assigned
		emoji = "✅" if is_assigned else "⬜"
		buttons.append([InlineKeyboardButton(
			text=f"{emoji} {link.get('text', '—')}",
			callback_data=f"paytoggle:{category_key}:{lid}"
		)])
	
	buttons.append([InlineKeyboardButton(text="🔄 Сбросить (все ссылки)", callback_data=f"payreset:{category_key}")])
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="paylinks:assign")])
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	try:
		await call.message.edit_text(
			f"🔗 Категория: <b>{category_title}</b>\n\n"
			f"Отметьте ссылки, которые будут показываться при оплате этой категории.\n"
			f"Если ничего не выбрано — показываются все ссылки.",
			parse_mode="HTML",
			reply_markup=kb
		)
	except Exception:
		pass


@router.callback_query(lambda c: c.data.startswith("payreset:"))
async def cb_paylinks_reset(call: CallbackQuery, state: FSMContext):
	"""Сбросить привязку — категория будет показывать все ссылки"""
	if not is_admin(call.from_user):
		await call.answer("Нет доступа", show_alert=True)
		return
	
	category_key = call.data.split(":")[1]
	
	mapping = get_category_payments()
	if category_key in mapping:
		del mapping[category_key]
		set_category_payments(mapping)
	
	await call.answer("Сброшено! Будут показываться все ссылки.")
	
	# Перерисовываем
	categories = get_categories()
	category_title = categories.get(category_key, {}).get("title", category_key)
	all_links = get_payment_links()
	
	buttons = []
	for link in all_links:
		buttons.append([InlineKeyboardButton(
			text=f"⬜ {link.get('text', '—')}",
			callback_data=f"paytoggle:{category_key}:{link.get('id')}"
		)])
	
	buttons.append([InlineKeyboardButton(text="🔄 Сбросить (все ссылки)", callback_data=f"payreset:{category_key}")])
	buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="paylinks:assign")])
	
	kb = InlineKeyboardMarkup(inline_keyboard=buttons)
	try:
		await call.message.edit_text(
			f"🔗 Категория: <b>{category_title}</b>\n\n"
			f"Отметьте ссылки, которые будут показываться при оплате этой категории.\n"
			f"Если ничего не выбрано — показываются все ссылки.",
			parse_mode="HTML",
			reply_markup=kb
		)
	except Exception:
		pass


# ========= EDIT START MESSAGE HANDLERS =========
@router.callback_query(lambda c: c.data.startswith("editstart:"), StateFilter(EditStartStates.choosing_edit_type))
async def cb_editstart_type(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		return
	_, edit_type = call.data.split(":")
	await state.update_data(edit_type=edit_type)
	
	if edit_type == "text":
		await state.set_state(EditStartStates.waiting_for_text)
		await call.message.answer("Пришлите новый текст для /start сообщения:")
	elif edit_type == "image":
		await state.set_state(EditStartStates.waiting_for_image)
		await call.message.answer("Пришлите новую картинку для /start сообщения:")


@router.message(StateFilter(EditStartStates.waiting_for_text))
async def editstart_text(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		# Проверяем на команду отмены
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено. Используйте /admin для входа в админ панель.")
			return
		
		text = message.text.strip()
		start_content = get_start_content()
		start_content["text"] = text
		set_start_content(start_content)
		await message.answer(f"✅ Текст /start сообщения обновлен:\n{text}")
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated start text")
		
	except Exception as e:
		logger.error(f"Error in editstart_text: {e}")
		await message.answer("Произошла ошибка при обновлении текста")


@router.message(lambda m: m.photo, StateFilter(EditStartStates.waiting_for_image))
async def editstart_image(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		photo = message.photo[-1]
		start_content = get_start_content()
		start_content["image_file_id"] = photo.file_id
		set_start_content(start_content)
		await message.answer("✅ Картинка /start сообщения обновлена")
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated start image")
		
	except Exception as e:
		logger.error(f"Error in editstart_image: {e}")
		await message.answer("Произошла ошибка при обновлении картинки")


# ========= EDIT CATEGORY MESSAGE HANDLERS =========
@router.callback_query(lambda c: c.data.startswith("editcat:"), StateFilter(EditCategoryStates.choosing_category))
async def cb_editcategory_choose(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		return
	_, cat = call.data.split(":")
	await state.update_data(cat=cat)
	await state.set_state(EditCategoryStates.choosing_edit_type)
	
	categories = get_categories()
	kb = InlineKeyboardMarkup(inline_keyboard=[
		[InlineKeyboardButton(text="📝 Изменить текст", callback_data="editcattype:text")],
		[InlineKeyboardButton(text="🖼 Изменить картинку", callback_data="editcattype:image")],
		[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:editcategory")]
	])
	await call.message.answer(f"Что хотите изменить в категории «{categories[cat]['title']}»?", reply_markup=kb)


@router.callback_query(lambda c: c.data.startswith("editcattype:"), StateFilter(EditCategoryStates.choosing_edit_type))
async def cb_editcategory_type(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		return
	_, edit_type = call.data.split(":")
	await state.update_data(edit_type=edit_type)
	
	if edit_type == "text":
		await state.set_state(EditCategoryStates.waiting_for_text)
		await call.message.answer("Пришлите новый текст для категории:")
	elif edit_type == "image":
		await state.set_state(EditCategoryStates.waiting_for_image)
		await call.message.answer("Пришлите новую картинку для категории:")


@router.message(StateFilter(EditCategoryStates.waiting_for_text))
async def editcategory_text(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		# Проверяем на команду отмены
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено. Используйте /admin для входа в админ панель.")
			return
		
		text = message.text.strip()
		data = await state.get_data()
		cat = data.get("cat")
		
		category_content = get_category_content()
		if cat not in category_content:
			category_content[cat] = {}
		category_content[cat]["text"] = text
		set_category_content(category_content)
		
		categories = get_categories()
		await message.answer(f"✅ Текст категории «{categories[cat]['title']}» обновлен:\n{text}")
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated category text for {cat}")
		
	except Exception as e:
		logger.error(f"Error in editcategory_text: {e}")
		await message.answer("Произошла ошибка при обновлении текста категории")


@router.message(lambda m: m.photo, StateFilter(EditCategoryStates.waiting_for_image))
async def editcategory_image(message: types.Message, state: FSMContext):
	if not is_admin(message.from_user):
		return
	photo = message.photo[-1]
	data = await state.get_data()
	cat = data.get("cat")
	
	category_content = get_category_content()
	if cat not in category_content:
		category_content[cat] = {}
	category_content[cat]["image_file_id"] = photo.file_id
	set_category_content(category_content)
	
	categories = get_categories()
	await message.answer(f"✅ Картинка категории «{categories[cat]['title']}» обновлена")
	await state.clear()


# ========= EDIT FREE ACCESS HANDLERS =========
@router.callback_query(lambda c: c.data.startswith("editfree:"), StateFilter(EditFreeAccessStates.choosing_edit_type))
async def cb_editfree_type(call: CallbackQuery, state: FSMContext):
	if not is_admin(call.from_user):
		return
	_, edit_type = call.data.split(":")
	await state.update_data(edit_type=edit_type)
	
	if edit_type == "text":
		await state.set_state(EditFreeAccessStates.waiting_for_text)
		kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:editfree")]])
		await call.message.answer("Пришлите новый текст для раздела бесплатного доступа:", reply_markup=kb)
	elif edit_type == "game":
		await state.set_state(EditFreeAccessStates.waiting_for_game_number)
		kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:editfree")]])
		await call.message.answer("Введите номер игры (1, 2, 3...) или 'new' для добавления новой:", reply_markup=kb)


@router.message(StateFilter(EditFreeAccessStates.waiting_for_text))
async def editfree_text(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		# Проверяем на команду отмены
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено. Используйте /admin для входа в админ панель.")
			return
		
		text = message.text.strip()
		free_content = get_free_access_content()
		free_content["text"] = text
		set_free_access_content(free_content)
		await message.answer(f"✅ Текст раздела бесплатного доступа обновлен:\n{text}")
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated free access text")
		
	except Exception as e:
		logger.error(f"Error in editfree_text: {e}")
		await message.answer("Произошла ошибка при обновлении текста")


@router.message(StateFilter(EditFreeAccessStates.waiting_for_game_number))
async def editfree_game_number(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		# Проверяем на команду отмены
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено. Используйте /admin для входа в админ панель.")
			return
		
		game_input = message.text.strip().lower()
		
		if game_input == "new":
			await state.update_data(game_number="new")
			await state.set_state(EditFreeAccessStates.waiting_for_game_url)
			kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:editfree")]])
			await message.answer("Введите URL новой игры:", reply_markup=kb)
		else:
			try:
				game_num = int(game_input)
				if game_num < 1:
					await message.answer("Номер игры должен быть больше 0. Попробуйте снова:")
					return
				await state.update_data(game_number=game_num)
				await state.set_state(EditFreeAccessStates.waiting_for_game_url)
				kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm:editfree")]])
				await message.answer(f"Введите URL для игры #{game_num}:", reply_markup=kb)
			except ValueError:
				await message.answer("Введите корректный номер игры (1, 2, 3...) или 'new':")
			
	except Exception as e:
		logger.error(f"Error in editfree_game_number: {e}")
		await message.answer("Произошла ошибка при обработке номера игры")


@router.message(StateFilter(EditFreeAccessStates.waiting_for_game_url))
async def editfree_game_url(message: types.Message, state: FSMContext):
	try:
		if not is_admin(message.from_user):
			return
		
		# Проверяем на команду отмены
		if message.text and message.text.strip().lower() in {"отмена", "cancel", "назад"}:
			await state.clear()
			await message.answer("❌ Действие отменено. Используйте /admin для входа в админ панель.")
			return
		
		url = message.text.strip()
		data = await state.get_data()
		game_number = data.get("game_number")
		
		free_content = get_free_access_content()
		games = free_content.get("games", [])
		
		if game_number == "new":
			games.append(url)
			await message.answer(f"✅ Добавлена новая игра #{len(games)}: {url}")
		else:
			# Увеличиваем список до нужного размера
			while len(games) < game_number:
				games.append("")
			games[game_number - 1] = url
			await message.answer(f"✅ Игра #{game_number} обновлена: {url}")
		
		free_content["games"] = games
		set_free_access_content(free_content)
		await state.clear()
		logger.info(f"Admin {message.from_user.id} updated game {game_number}")
		
	except Exception as e:
		logger.error(f"Error in editfree_game_url: {e}")
		await message.answer("Произошла ошибка при обновлении игры")


async def send_requests_list(chat_id: int, status: str, offer_review: bool = False):
	data = get_requests()
	categories = get_categories()
	any_sent = False
	for rid, req in data.items():
		if req.get("status") != status:
			continue
		any_sent = True
		category = req.get("category", "all")
		category_title = categories.get(category, {}).get("title", category)
		photos = req.get("photos", [])
		photo_count = len(photos)

		caption = (
			f"Заявка #{rid}\n"
			f"Пользователь: {req.get('username') or req.get('user_id')}\n"
			f"Категория: {category_title}\n"
			f"Статус: {status.upper()}\n"
			f"Фото: {photo_count} шт."
		)
		kb = request_admin_kb(rid) if status == "pending" else None

		try:
			if not photos:
				await bot.send_message(chat_id, caption + "\n\n⚠️ Фото в заявке отсутствуют", reply_markup=kb)
			elif len(photos) == 1:
				await bot.send_photo(chat_id, photos[0], caption=caption, reply_markup=kb)
			else:
				# Отправляем альбом (максимум 10 фото на группу)
				for batch_start in range(0, len(photos), 10):
					batch = photos[batch_start:batch_start + 10]
					media = []
					for i, photo_file_id in enumerate(batch):
						if batch_start == 0 and i == 0:
							media.append(types.InputMediaPhoto(media=photo_file_id, caption=caption, parse_mode="HTML"))
						else:
							media.append(types.InputMediaPhoto(media=photo_file_id))
					await bot.send_media_group(chat_id=chat_id, media=media)

				# Кнопки управления отдельным сообщением
				if kb:
					await bot.send_message(chat_id, f"🎯 Заявка #{rid} — Выберите действие:", reply_markup=kb)
		except Exception as e:
			logger.error(f"Failed to send request {rid} to admin {chat_id}: {e}")
			try:
				await bot.send_message(chat_id, caption + "\n\n⚠️ Ошибка при отправке фото", reply_markup=kb)
			except Exception:
				pass

	if not any_sent:
		await bot.send_message(chat_id, "Заявок с таким статусом нет.")


async def admin_decide(req_id: str, approve: bool, chat_id: Optional[int] = None):
	try:
		logger.info(f"Processing request {req_id}: {'approve' if approve else 'deny'}")
		data = get_requests()
		req = data.get(req_id)
		if not req:
			if chat_id:
				await bot.send_message(chat_id, f"Заявка {req_id} не найдена.")
			return

		if approve:
			data[req_id]["status"] = "approved"
			# Получаем категорию из заявки
			category = req.get("category", "all")
			
			# Заблокируем пользователя от повторного получения бесплатного доступа к этой категории
			ban_user_from_category(req["user_id"], category)
			
			# Добавляем пользователя в канал на 7 дней
			await add_user_to_channel_with_timer(req["user_id"], category)
		else:
			data[req_id]["status"] = "denied"
		set_requests(data)

		# Пересчитываем статистику
		recalculate_stats()

		# уведомление пользователю
		try:
			if not approve:
				await bot.send_message(req["user_id"], "❌ Ваша заявка отклонена. Проверьте условия и попробуйте снова.")
		except Exception as e:
			logger.warning(f"Failed to notify user {req.get('user_id')}: {e}")

		# подтверждение админу
		if chat_id:
			await bot.send_message(
				chat_id,
				f"Заявка {req_id} {'принята' if approve else 'отклонена'}."
			)
			
	except Exception as e:
		logger.error(f"Error in admin_decide: {e}")
		if chat_id:
			try:
				await bot.send_message(chat_id, "Произошла ошибка при обработке заявки")
			except:
				pass


# ========= GLOBAL BACK HANDLER =========
@router.callback_query(lambda c: c.data == "adm:back")
async def cb_global_back(call: CallbackQuery, state: FSMContext):
	try:
		if not is_admin(call.from_user):
			await call.answer("Нет доступа", show_alert=True)
			return
		
		# Сбрасываем состояние
		await state.clear()
		logger.info(f"Admin {call.from_user.id} returned to main menu")
		
		# Пересчитываем статистику для актуальности
		stats = recalculate_stats()
		timers = get_timers()
		banned = get_banned_users()
		
		text = (
			"🎛 Админ-панель\n\n"
			f"📊 Статистика:\n"
			f"• Ожидают: {stats.get('pending', 0)}\n"
			f"• Приняты: {stats.get('approved', 0)}\n"
			f"• Отклонены: {stats.get('denied', 0)}\n\n"
			f"⏰ Активных таймеров: {len(timers)}\n"
			f"🚫 Заблокированных пользователей: {sum(len(users) for users in banned.values())}\n\n"
			"Выберите действие:"
		)
		try:
			await call.message.edit_text(text=text, reply_markup=admin_panel_kb())
		except Exception as e:
			# Если не удалось отредактировать, отправляем новое сообщение
			logger.warning(f"Failed to edit message, sending new one: {e}")
			await call.message.answer(text=text, reply_markup=admin_panel_kb())
		await call.answer()
		
	except Exception as e:
		logger.error(f"Error in global back handler: {e}")
		await call.answer("Произошла ошибка", show_alert=True)

# ========= FALLBACK TEXT/BACK =========
@router.message(lambda m: m.text)
async def fallback(message: types.Message, state: FSMContext):
	try:
		# Сбрасываем состояние при команде "назад"
		if message.text and message.text.strip().lower() in {"назад", "вернуться", "отмена", "cancel"}:
			if state:
				await state.clear()
				logger.info(f"Reset state for user {message.from_user.id}")
			
			# Дополнительная очистка медиагрупп при команде "назад"
			user_id = message.from_user.id
			cleanup_user_media_groups(user_id)
			cleanup_broadcast_media_groups(user_id)
			
			await cmd_start(message, state)
			return
		
		# Если пользователь в состоянии ожидания скриншота, показываем специальное сообщение
		current_state = await state.get_state()
		if current_state:
			if current_state == FreeAccessStates.waiting_for_screenshot:
				# Для состояния ожидания скриншота показываем кнопку "Вернуться"
				kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️Вернуться", callback_data="back:start")]])
				await message.answer("Отправьте скриншот подтверждающий подписку на каждый канал (минимум 6 скриншотов) или нажмите кнопку ниже для отмены.", reply_markup=kb)
				return
			elif current_state:
				# Для других состояний показываем кнопку "Отменить"
				kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отменить", callback_data="cancel_action")]])
				await message.answer("Вы находитесь в процессе редактирования. Нажмите кнопку ниже для отмены или отправьте /start для выхода.", reply_markup=kb)
				return
		
		await message.answer("Выберите опцию из меню /start")
		
	except Exception as e:
		logger.error(f"Error in fallback handler: {e}")
		await message.answer("Произошла ошибка. Попробуйте /start")


# ========= MAIN =========
if __name__ == "__main__":
	# убедимся, что файлы-данные существуют
	_load_json(PRICES_FILE, DEFAULT_PRICES)
	_load_json(LINKS_FILE, DEFAULT_LINKS)
	_load_json(GAMES_FILE, DEFAULT_GAMES)
	_load_json(REQUESTS_FILE, {})
	_load_json(STATS_FILE, {"pending": 0, "approved": 0, "denied": 0})
	_load_json(START_CONTENT_FILE, {"text": "", "image_file_id": ""})
	_load_json(CATEGORY_CONTENT_FILE, {})
	_load_json(FREE_ACCESS_FILE, {"text": "", "games": []})
	_load_json(USERS_FILE, {})
	_load_json(BANNED_USERS_FILE, {})
	_load_json(TIMERS_FILE, {})
	_load_json(CATEGORIES_FILE, DEFAULT_CATEGORIES)
	_load_json(CHANNEL_IDS_FILE, DEFAULT_CHANNEL_IDS)

	# Инициализируем глобальные переменные
	CATEGORIES = get_categories()
	CHANNEL_IDS = get_channel_ids()

	# Запускаем бота
	async def main():
		# БД пользователей и статистики. Миграция data/users.json выполняется
		# внутри init_db: она идемпотентна и исходный файл не изменяет.
		await database.init_db(users_file=USERS_FILE)

		# Учёт активности — outer-middleware на dp.update: ровно один вызов на
		# апдейт, поэтому повторная доставка не удваивает счётчики.
		dp.update.outer_middleware(middlewares.ActivityMiddleware())
		# Реакция на блокировку/разблокировку бота (my_chat_member).
		dp.include_router(middlewares.activity_router)

		# Рассылки, помеченные «running» на момент падения бота, висели бы в
		# истории вечно — закрываем их как прерванные.
		try:
			recovered = await broadcast_mod.recover_stuck_broadcasts()
			if recovered:
				logger.info("Восстановлено зависших рассылок: %d", recovered)
		except Exception:
			logger.exception("Не удалось восстановить зависшие рассылки")

		# Устанавливаем меню бота
		await set_bot_menu()

		# Запускаем таймер в фоне
		timer_task = asyncio.create_task(timer_checker())
		schedule_task = asyncio.create_task(broadcast_mod.scheduled_worker(bot))

		logger.info("Bot started with category management and broadcast features enabled")
		try:
			# allowed_updates не задаём: aiogram сам вычислит нужные типы через
			# resolve_used_update_types(), и my_chat_member попадёт в список,
			# т.к. activity_router его обрабатывает. Без этого блокировки не
			# приходили бы и рассылочная база не чистилась.
			await dp.start_polling(bot, skip_updates=True, close_bot_session=False)
		finally:
			# Корректное завершение: гасим таймер, закрываем БД и HTTP-сессию.
			timer_task.cancel()
			schedule_task.cancel()
			await asyncio.gather(timer_task, schedule_task, return_exceptions=True)
			await database.get_db().close()
			await bot.session.close()
	
	asyncio.run(main())