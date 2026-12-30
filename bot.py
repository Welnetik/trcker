import asyncio
import os
import time
import html
import logging
import sys
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List

import aiosqlite

from aiogram import Bot, Dispatcher, Router, types, F, BaseMiddleware
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramRetryAfter,
    TelegramForbiddenError,
    TelegramBadRequest,
    TelegramAPIError,
    TelegramNetworkError,
)
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import load_config, AppConfig
from database import Database
from models import (
    LotItem,
    Subscriber,
    Order,
    format_datetime_msk,
    format_time_remaining,
    get_upgrade_filter_title,
)
from payments import CurrencyConverter, PaymentVerifier, generate_order_comment, TransferItem
from admin import admin_router
from promo import PromoManager

if sys.platform == "win32":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [BOT] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("bot")
logging.getLogger("aiogram").setLevel(logging.WARNING)
logging.getLogger("aiogram.event").setLevel(logging.WARNING)

from aiogram.client.session.aiohttp import AiohttpSession

router = Router()
converter = CurrencyConverter()
promo_manager: Optional[PromoManager] = None

REQUIRED_GROUP_ID = -1005836595362
GROUP_INVITE_LINK = "https://t.me/+jlQZpph_0pM1ZWNh"

TRIAL_CHAT_ID = -1005601492415
TRIAL_HOURS = 6

PAY_LINK_USD = "https://t.me/crazyfuckin"
PAY_LINK_STARS = "https://t.me/crazyfuckin"

SUBSCRIPTION_LABEL = "Подписка на всё"
STARS_PER_USD = 100

TARIFFS = [
    ("1d",      "1 день",   2.5),
    ("7d",      "7 дней",   8),
    ("14d",     "14 дней",  12),
    ("forever", "Навсегда", 20),
]
DURATION_TITLES = {k: label for k, label, _ in TARIFFS}


async def check_group_member(bot: Bot, user_id: int, chat_id: int = None) -> bool:
    target = chat_id if chat_id is not None else REQUIRED_GROUP_ID
    if not target:
        return False
    try:
        member = await bot.get_chat_member(chat_id=target, user_id=user_id)
        return (
            member.status in ("member", "administrator", "creator")
            or (member.status == "restricted" and getattr(member, "is_member", False))
        )
    except Exception:
        logger.exception(f"Не удалось проверить участника чата {target}")
        return False


async def _revoke_user_links(bot: Bot, user_id: int) -> int:
    """Отзывает все активные ссылки пользователя trial_{uid}_* / promo_{uid}_*."""
    if not TRIAL_CHAT_ID or bot is None:
        return 0
    revoked = 0
    try:
        links = await bot.get_chat_invite_links(
            chat_id=TRIAL_CHAT_ID, revoked=False, admin_id=bot.id,
        )
        for lnk in getattr(links, "invite_links", []) or []:
            nm = getattr(lnk, "name", "") or ""
            if not (nm.startswith(f"trial_{user_id}_") or nm.startswith(f"promo_{user_id}_")):
                continue
            link_val = getattr(lnk, "invite_link", None) or getattr(lnk, "link", None)
            if not link_val:
                continue
            try:
                await bot.revoke_chat_invite_link(chat_id=TRIAL_CHAT_ID, invite_link=link_val)
                revoked += 1
            except Exception as e:
                logger.debug(f"revoke fail {nm}: {e}")
    except Exception as e:
        logger.debug(f"_revoke_user_links error: {e}")
    return revoked


class ResilientAiohttpSession(AiohttpSession):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if hasattr(self, "_connector_init") and isinstance(self._connector_init, dict):
            self._connector_init["ttl_dns_cache"] = 10

    async def make_request(self, bot: Bot, method: Any, timeout: Optional[int] = None) -> Any:
        try:
            return await super().make_request(bot, method, timeout=timeout)
        except Exception:
            self._should_reset_connector = True
            raise


class ConsoleLoggingMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: types.TelegramObject, data: Dict[str, Any]) -> Any:
        if isinstance(event, types.Message):
            u = event.from_user
            user_str = f"@{u.username}" if (u and u.username) else (u.full_name if u else str(event.chat.id))
            logger.info(f"📩 [ВХОДЯЩЕЕ] от {user_str} (ID: {event.chat.id}): {event.text or '<служебное/медиа>'}")
        elif isinstance(event, types.CallbackQuery):
            u = event.from_user
            user_str = f"@{u.username}" if (u and u.username) else (u.full_name if u else str(u.id if u else 'none'))
            logger.info(f"🔘 [КНОПКА] от {user_str}: {event.data}")
        try:
            return await handler(event, data)
        except TelegramBadRequest as e:
            if "query is too old" in str(e).lower() or "query id is invalid" in str(e).lower():
                logger.debug(f"Игнорирован устаревший callback_query: {e}")
                return None
            raise


def get_main_menu_text(sub: Subscriber, trial_msg: str = "") -> str:
    status_icon = "🟢 Включены" if sub.active else "🔴 Приостановлены"
    return (
        "<b>Ghost Track</b> — удобный трекер подарков.\n"
        f"{trial_msg}\n"
        "<b>Выберите нужный раздел:</b>"
    )


class CustomTemplateState(StatesGroup):
    waiting_for_template = State()


class PromoState(StatesGroup):
    waiting_code = State()


def get_main_menu_keyboard(sub: Optional[Subscriber] = None, config: Optional[AppConfig] = None) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="ℹ️ Информация", callback_data="menu:help")
    builder.button(text="👤 Профиль", callback_data="menu:profile")
    builder.button(text="🎁 Промокоды", callback_data="promo:menu")
    builder.button(text="💎 Подписка", callback_data="menu:tariffs")
    builder.button(text="🎁 Пробная на 6ч", callback_data="trial:activate")
    builder.adjust(2, 2, 1)
    return builder.as_markup()


async def send_main_menu_message(target: types.Message, sub: Subscriber, config: Optional[AppConfig] = None, trial_msg: str = "") -> None:
    text = get_main_menu_text(sub, trial_msg)
    kb = get_main_menu_keyboard(sub, config)
    banner_path = getattr(config, "banner_image_path", None) if config else None
    if banner_path and os.path.exists(banner_path):
        try:
            await target.answer_photo(photo=types.FSInputFile(banner_path), caption=text, reply_markup=kb)
            return
        except Exception as e:
            logger.warning(f"Не удалось отправить баннер '{banner_path}': {e}")
    await target.answer(text, reply_markup=kb)


def _is_craft_lot(lot: LotItem) -> bool:
    title = (getattr(lot, "title", "") or "").lower()
    model = (getattr(lot, "model", "") or "").lower()
    text = f"{title} {model}"
    craft_markers = (
        "craft", "крафт", "bundle", "набор", "комплект",
        "gift set", "gift box", "mystery box", "loot box",
        "collection set", "starter pack", "value pack",
    )
    return any(m in text for m in craft_markers)


async def resolve_log_topic_id(lot: LotItem, config: AppConfig) -> Optional[int]:
    if getattr(lot, "event_type", "market") == "upgrade" and getattr(config, "topic_upgrade_id", None):
        return config.topic_upgrade_id
    if _is_craft_lot(lot) and getattr(config, "topic_craft_id", None):
        return config.topic_craft_id
    backdrop_low = (getattr(lot, "backdrop", None) or "").strip().lower()
    is_black = any(t in backdrop_low for t in ("black", "оникс", "onyx", "чёрн", "черн"))
    if is_black and getattr(config, "topic_black_id", None):
        return config.topic_black_id
    price = int(getattr(lot, "price_stars", 0) or 0)
    if price <= 1000 and getattr(config, "topic_cheap_id", None):
        return config.topic_cheap_id
    if price <= 2000 and getattr(config, "topic_medium_id", None):
        return config.topic_medium_id
    if price <= 3000 and getattr(config, "topic_3000_id", None):
        return config.topic_3000_id
    if price <= 4000 and getattr(config, "topic_4000_id", None):
        return config.topic_4000_id
    if price <= 5000 and getattr(config, "topic_5000_id", None):
        return config.topic_5000_id
    if getattr(config, "topic_other_id", None):
        return config.topic_other_id
    return None


def get_template_text(sub: Subscriber, default_tpl: str) -> str:
    cur_tpl = sub.custom_template or default_tpl
    status_badge = "🟢 Индивидуальный" if sub.custom_template else "⚪ Стандартный (по умолчанию)"
    return (
        "📝 <b>Настройка шаблона сообщения продавцу</b>\n\n"
        f"Текущий статус: <b>{status_badge}</b>\n\n"
        "<b>Ваш текущий текст сообщения:</b>\n"
        f"<code>{html.escape(cur_tpl)}</code>\n\n"
        "Этот текст открывается в диалоге при нажатии кнопки <b>«✉️ Написать продавцу»</b> после того, как вы заняли лот.\n\n"
        "<b>Доступные переменные (подставляются автоматически):</b>\n"
        "• <code>{title}</code> — название подарка\n"
        "• <code>{num}</code> — номер подарка\n"
        "• <code>{offer}</code> — предложенная цена со скидкой в Stars\n"
        "• <code>{discount}</code> — скидка в Stars\n\n"
        "<i>Нажмите кнопку ниже, чтобы ввести новый текст или сбросить на стандартный:</i>"
    )


def get_template_keyboard(has_custom: bool) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✏️ Изменить шаблон", callback_data="template:set")
    if has_custom:
        builder.button(text="🔄 Сбросить на стандартный", callback_data="template:reset")
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


def get_price_keyboard(sub: Subscriber) -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="0 – 500 ★", callback_data="price_set:0:500")
    builder.button(text="0 – 1 000 ★", callback_data="price_set:0:1000")
    builder.button(text="0 – 2 500 ★", callback_data="price_set:0:2500")
    builder.button(text="0 – 5 000 ★", callback_data="price_set:0:5000")
    builder.button(text="Все лоты (0 – 100k ★)", callback_data="price_set:0:100000")
    builder.button(text="-100 мин", callback_data="price_adj:min:-100")
    builder.button(text="+100 мин", callback_data="price_adj:min:100")
    builder.button(text="-200 макс", callback_data="price_adj:max:-200")
    builder.button(text="+200 макс", callback_data="price_adj:max:200")
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(2, 2, 1, 2, 2, 1)
    return builder.as_markup()


def get_price_text(sub: Subscriber) -> str:
    return (
        "⚙️ <b>Ваш текущий диапазон цен:</b>\n"
        f"От <b>{sub.min_price}</b> до <b>{sub.max_price} ★</b>\n\n"
        "• Выберите готовый пресет или используйте кнопки точной подстройки.\n"
        "• Либо просто отправьте сообщение в чат с двумя числами (например: <code>100 800</code>)."
    )


def get_tariffs_text() -> str:
    lines = [
        f"💎 <b>{SUBSCRIPTION_LABEL}</b>\n",
        "Мониторинг всех подарков: маркет + апгрейды.\n",
        "<b>Цены:</b>",
    ]
    for _, label, usd in TARIFFS:
        stars = usd * STARS_PER_USD
        lines.append(f"• {label} — <b>{usd}$</b> / <b>{stars} ★</b>")
    lines.append("")
    lines.append("<i>Оплата: $ — по ссылке, ★ — через @crazyfuckin</i>")
    return "\n".join(lines)


def get_tariffs_keyboard() -> types.InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="💳 Купить подписку", callback_data="sub:buy")
    builder.button(text="◀️ Назад", callback_data="menu:main")
    builder.adjust(1)
    return builder.as_markup()


@router.message(CommandStart())
async def handle_start(message: types.Message, db: Database, config: Optional[AppConfig] = None) -> None:
    if message.chat.type != "private":
        return
    user = message.from_user
    if not user:
        return
    chat_id = user.id
    sub = await db.upsert_subscriber(
        chat_id=chat_id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
    )
    if not await check_group_member(message.bot, user.id):
        builder = InlineKeyboardBuilder()
        builder.button(text="🔒 Вступить в группу", url=GROUP_INVITE_LINK)
        builder.button(text="🔄 Проверить подписку", callback_data="group:check")
        builder.adjust(1)
        await message.answer(
            "<b>Привет!</b>\n\n"
            "Чтобы пользоваться трекером подпишись на канал\n"
            "Вернитесь в бота и отправьте /start ещё раз.",
            reply_markup=builder.as_markup()
        )
        return

    await send_main_menu_message(target=message, sub=sub, config=config)
    logger.info(f"Пользователь {chat_id} запустил бота (/start).")


@router.callback_query(F.data == "group:check")
async def handle_group_check(callback: types.CallbackQuery, db: Database, config: Optional[AppConfig] = None) -> None:
    user_id = callback.from_user.id
    if not await check_group_member(callback.bot, user_id):
        await callback.answer("❌ Ты ещё не вступил в группу. Вступи и попробуй снова.", show_alert=True)
        return
    await callback.answer("✅ Подписка подтверждена!")
    if not isinstance(callback.message, types.Message):
        return
    chat_id = user_id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(
            chat_id=chat_id,
            username=callback.from_user.username,
            first_name=callback.from_user.first_name,
            last_name=callback.from_user.last_name,
        )
    await callback.message.answer(get_main_menu_text(sub), reply_markup=get_main_menu_keyboard(sub, config))


@router.callback_query(F.data == "trial:activate")
async def handle_trial_activate(
    callback: types.CallbackQuery,
    db: Database,
    config: Optional[AppConfig] = None,
    bot: Bot = None,
) -> None:
    user = callback.from_user
    if not user:
        return
    chat_id = user.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(
            chat_id=chat_id,
            username=user.username,
            first_name=user.first_name,
            last_name=user.last_name,
        )
    if getattr(sub, "has_used_trial", False):
        await callback.answer("❌ Вы уже использовали пробную подписку.", show_alert=True)
        return

    success, until_date = await db.activate_trial(chat_id, TRIAL_HOURS)
    if not success:
        await callback.answer("❌ Не удалось активировать пробную подписку.", show_alert=True)
        return

    until_msk = format_datetime_msk(until_date)

    already_in_chat = False
    if bot is not None and TRIAL_CHAT_ID:
        already_in_chat = await check_group_member(bot, chat_id, chat_id=TRIAL_CHAT_ID)

    invite_link = None
    if bot is not None and TRIAL_CHAT_ID and not already_in_chat:
        try:
            await _revoke_user_links(bot, chat_id)
        except Exception:
            pass
        try:
            expire_ts = int((datetime.now(timezone.utc) + timedelta(hours=24)).timestamp())
            link_obj = await bot.create_chat_invite_link(
                chat_id=TRIAL_CHAT_ID,
                member_limit=1,
                expire_date=expire_ts,
                name=f"trial_{chat_id}_{int(time.time())}",
            )
            invite_link = link_obj.invite_link
        except Exception as e:
            logger.warning(f"Не удалось создать одноразовую ссылку для {chat_id}: {e}")

    await callback.answer("🎁 Пробная подписка активирована на 6 часов!", show_alert=True)

    if callback.message:
        if already_in_chat:
            text = (
                f"🎁 Пробная подписка активирована на 6 часов!\n\n"
                f"Вы уже состоите в беседе с листингами.\n\n"
                f"Доступ открыт до: {until_msk}."
            )
        elif invite_link:
            text = (
                f"🎁 Пробная подписка активирована на 6 часов!\n\n"
                f'Ссылка на беседу с листингами — <a href="{invite_link}">вступить</a>\n\n'
                f"<i>Ссылка одноразовая, действует 24 часа.</i>\n\n"
                f"Доступ открыт до: {until_msk}."
            )
        else:
            text = (
                f"🎁 Пробная подписка активирована на 6 часов!\n\n"
                f"Доступ открыт до: {until_msk}."
            )

        builder = InlineKeyboardBuilder()
        if invite_link:
            builder.button(text="🚀 Вступить в беседу с листингами", url=invite_link)
        builder.button(text="◀️ Главное меню", callback_data="menu:main")
        builder.adjust(1)

        try:
            await callback.message.edit_text(
                text,
                reply_markup=builder.as_markup(),
                disable_web_page_preview=False,
            )
        except Exception:
            pass


@router.message(Command("stop"))
async def handle_stop(message: types.Message, db: Database) -> None:
    chat_id = message.chat.id
    await db.deactivate_subscriber(chat_id)
    sub = await db.get_subscriber(chat_id) or Subscriber(chat_id=chat_id, active=False)
    builder = InlineKeyboardBuilder()
    builder.button(text="▶️ Возобновить уведомления", callback_data="menu:toggle_active")
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    await message.answer(
        "🔕 <b>Уведомления отключены.</b>\n\nВы больше не будете получать оповещения о новых лотах.\n"
        "Чтобы включить их снова, нажмите кнопку ниже:",
        reply_markup=builder.as_markup(),
    )


@router.message(Command("help"))
async def handle_help(message: types.Message) -> None:
    help_text = (
        "📖 <b>Справка по сервису мониторинга подарков:</b>\n\n"
        "• 📦 <b>Мониторинг Маркета</b> — бот отслеживает появление выгодных листингов подарков за Telegram Stars.\n"
        "• 💎 <b>Мониторинг Улучшений</b> — отслеживание только что улучшенных подарков со всех коллекций, "
        "строго на фонах <b>Black</b> и <b>Оникс Black</b>.\n"
        "• 🔒 <b>Система бронирования лотов</b> — при поступлении лота нажмите <b>[Занять]</b>. "
        "Вы получите прямую ссылку для торга с продавцом, а у остальных подписчиков лот будет помечен как занятый вами.\n"
        "• 💳 <b>Оплата подписки</b> — доступна в криптовалюте TON и USDT сети TON с автоматической проверкой платежей.\n\n"
        "<i>Всё управление ботом осуществляется исключительно с помощью интерактивных кнопок.</i>"
    )
    builder = InlineKeyboardBuilder()
    builder.button(text="💎 Тарифы и подписка", callback_data="menu:tariffs")
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    await message.answer(help_text, reply_markup=builder.as_markup())


@router.message(Command("tariffs"))
@router.message(Command("sub"))
async def handle_tariffs_command(message: types.Message, db: Database, config: AppConfig) -> None:
    await message.answer(get_tariffs_text(), reply_markup=get_tariffs_keyboard())


@router.callback_query(F.data == "menu:tariffs")
async def handle_menu_tariffs_callback(callback: types.CallbackQuery) -> None:
    if callback.message:
        await callback.message.edit_text(get_tariffs_text(), reply_markup=get_tariffs_keyboard())
    await callback.answer()


@router.callback_query(F.data == "sub:buy")
async def handle_sub_buy(callback: types.CallbackQuery) -> None:
    builder = InlineKeyboardBuilder()
    for key, label, usd in TARIFFS:
        stars = usd * STARS_PER_USD
        builder.button(
            text=f"{label} — {usd}$ / {stars} ★",
            callback_data=f"sub:pay:{key}",
        )
    builder.button(text="◀️ Назад", callback_data="menu:tariffs")
    builder.adjust(1)
    text = f"💎 <b>{SUBSCRIPTION_LABEL}</b>\n\nВыберите срок подписки:"
    if callback.message:
        await callback.message.edit_text(text, reply_markup=builder.as_markup())
    await callback.answer()


@router.callback_query(lambda c: bool(c.data and c.data.startswith("sub:pay:")))
async def handle_sub_pay(callback: types.CallbackQuery) -> None:
    key = callback.data.split(":")[2]
    tariff = next((t for t in TARIFFS if t[0] == key), None)
    if not tariff:
        await callback.answer("Тариф не найден", show_alert=True)
        return
    _, label, usd = tariff
    stars = usd * STARS_PER_USD
    text = (
        f"💎 <b>{SUBSCRIPTION_LABEL}</b>\n\n"
        f"• Срок: <b>{label}</b>\n"
        f"• Цена: <b>{usd}$</b> / <b>{stars} ★</b>\n\n"
        "Выберите способ оплаты:"
    )
    builder = InlineKeyboardBuilder()
    builder.button(text=f"💵 Оплатить {usd}$", url=PAY_LINK_USD)
    builder.button(text=f"⭐ Оплатить {stars} ★", url=PAY_LINK_STARS)
    builder.button(text="◀️ Назад", callback_data="sub:buy")
    builder.adjust(1)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=builder.as_markup())
    await callback.answer()


@router.message(Command("price"))
async def handle_price(message: types.Message, command: CommandObject, db: Database) -> None:
    chat_id = message.chat.id
    args = command.args
    if not args or not args.strip():
        sub = await db.get_subscriber(chat_id)
        if not sub:
            sub = await db.upsert_subscriber(chat_id)
        await message.answer(get_price_text(sub), reply_markup=get_price_keyboard(sub))
        return
    parts = args.strip().split()
    if len(parts) != 2:
        await message.answer(
            "❌ <b>Неверный формат команды!</b>\n\n"
            "Необходимо указать ровно два числа через пробел: минимальную и максимальную цену.\n\n"
            "Пример: <code>/price 100 800</code>"
        )
        return
    min_str, max_str = parts[0], parts[1]
    try:
        min_price = int(min_str)
        max_price = int(max_str)
    except ValueError:
        await message.answer("❌ <b>Оба значения должны быть целыми числами!</b>\n\nПример:\n<code>/price 100 800</code>")
        return
    if min_price < 0 or max_price <= min_price:
        await message.answer(
            "❌ <b>Ошибка валидации цен!</b>\n\n"
            "• Минимальная цена должна быть <b>>= 0</b>\n"
            "• Максимальная цена должна быть <b>строго больше минимальной</b>\n\n"
            "Пример: <code>/price 100 800</code>"
        )
        return
    await db.update_subscriber_price(chat_id, min_price, max_price)
    builder = InlineKeyboardBuilder()
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    await message.answer(
        f"✅ <b>Диапазон цен успешно обновлён!</b>\n\n"
        f"Теперь вы будете получать уведомления только о лотах стоимостью от <b>{min_price}</b> "
        f"до <b>{max_price} ★</b>.",
        reply_markup=builder.as_markup(),
    )


@router.message(Command("stats"))
async def handle_stats(message: types.Message, db: Database, config: AppConfig) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not config.owner_chat_id or user_id != config.owner_chat_id:
        logger.warning(f"Попытка вызова /stats неавторизованным пользователем: {user_id}")
        return
    stats = await db.get_stats()
    stats_text = (
        "📊 <b>Статистика сервиса мониторинга:</b>\n\n"
        f"👥 Активных подписчиков: <b>{stats['active_subscribers']}</b>\n"
        f"👥 Всего подписчиков в базе: <b>{stats['total_subscribers']}</b>\n"
        f"📦 Лотов в очереди outbox (pending): <b>{stats['pending_outbox']}</b>\n"
        f"🏷️ Всего обнаружено уникальных лотов: <b>{stats['seen_lots']}</b>\n"
        f"💎 Автоматически зафиксировано апгрейдов: <b>{stats.get('scanned_upgrades', 0)}</b>"
    )
    await message.answer(stats_text)


@router.message(Command("my"))
async def handle_my_claimed(message: types.Message, db: Database, config: AppConfig) -> None:
    user = message.from_user
    if not user:
        return
    items = await db.get_user_claimed_lots(user.id, limit=10)
    if not items:
        await message.answer(
            "📭 <b>У вас пока нет занятых лотов.</b>\n\n"
            "Когда в ленте появится новый лот, нажмите кнопку <b>[Занять]</b>, "
            "чтобы забронировать его за собой и сразу получить ссылку на диалог с продавцом."
        )
        return
    await message.answer(f"📋 <b>Ваши последние занятые лоты ({len(items)}):</b>")
    for meta, lot in items:
        event_type = getattr(lot, "event_type", "market")
        if event_type == "upgrade":
            offer_url = lot.get_upgrade_offer_url(config.upgrade_message_template)
        else:
            offer_url = lot.get_offer_url(discount=config.offer_discount, template=config.message_template)
        card_text = (
            f"🎁 <b>{html.escape(str(lot.title))} #{lot.num}</b>\n"
            f"💰 Цена: <b>{lot.price_stars} ★</b>\n"
            f"👤 Продавец: @{html.escape(lot.username) if lot.username else 'без_юзернейма'}\n"
            f"🕒 Занято: <code>{format_datetime_msk(meta.get('claimed_at', ''), with_seconds=True)}</code>"
        )
        builder = InlineKeyboardBuilder()
        if offer_url:
            builder.button(text="✉️ Написать продавцу", url=offer_url)
        if lot.slug:
            builder.button(text="🔗 Маркет", url=f"https://t.me/nft/{lot.slug}")
        builder.adjust(1)
        await message.answer(card_text, reply_markup=builder.as_markup())


@router.callback_query(lambda c: bool(c.data and c.data.startswith("claim:")))
async def handle_claim_lot(callback: types.CallbackQuery, db: Database, config: AppConfig, bot: Bot) -> None:
    user = callback.from_user
    if not user or not callback.data:
        return
    try:
        outbox_id = int(callback.data.split(":")[1])
    except (IndexError, ValueError):
        await callback.answer("❌ Ошибка данных лота", show_alert=True)
        return
    lot = await db.get_outbox_lot(outbox_id)
    if not lot:
        await callback.answer("❌ Лот не найден в базе данных.", show_alert=True)
        return
    user_name = html.escape(user.full_name or user.first_name or f"User {user.id}")
    user_mention = f"@{html.escape(user.username)}" if user.username else user_name
    success, claim_info = await db.claim_lot(
        outbox_id=outbox_id, lot_key=lot.lot_key, user_id=user.id,
        username=user.username, name=user_name,
    )
    if success:
        try:
            await callback.answer("🎉 Вы успешно заняли этот лот!", show_alert=False)
        except TelegramBadRequest:
            pass
        claimed_text = (
            f"✅ <b>ЛОТ ЗАНЯТ</b> {user_mention}\n\n"
            f"🎁 {html.escape(str(lot.title))} #{lot.num}\n"
            f"💰 {lot.price_stars} ★\n"
            f"🕒 {html.escape(str(lot.detected_at))}"
        )
        claimed_kb = InlineKeyboardBuilder()
        claimed_kb.button(text=f"✅ Занято: {user_mention}", callback_data="claimed_taken")
        claimed_kb.adjust(1)
        try:
            if callback.message:
                await callback.message.edit_text(claimed_text, reply_markup=claimed_kb.as_markup(), parse_mode="HTML")
        except Exception as e:
            logger.debug(f"Не удалось обновить сообщение в группе: {e}")
        custom_tpl = await db.get_subscriber_template(user.id)
        effective_tpl = custom_tpl or (
            config.upgrade_message_template
            if getattr(lot, "event_type", "market") == "upgrade"
            else config.message_template
        )
        if getattr(lot, "event_type", "market") == "upgrade":
            offer_url = lot.get_upgrade_offer_url(effective_tpl)
        else:
            offer_url = lot.get_offer_url(discount=config.offer_discount, template=effective_tpl)
        dm_kb = InlineKeyboardBuilder()
        if offer_url:
            dm_kb.button(text="✉️ Написать продавцу", url=offer_url)
        if lot.slug:
            dm_kb.button(text="🔗 Открыть на маркете", url=f"https://t.me/nft/{lot.slug}")
        dm_kb.adjust(1)
        dm_text = (
            f"✅ <b>Вы заняли этот лот!</b>\n\n"
            f"{lot.format_notification_html()}\n\n"
            f"👤 Продавец: @{html.escape(lot.username) if lot.username else 'без_юзернейма'}\n"
            f"🕒 Занято: <code>{html.escape(str(lot.detected_at))}</code>"
        )
        try:
            await bot.send_message(
                chat_id=user.id, text=dm_text, reply_markup=dm_kb.as_markup(),
                parse_mode="HTML", disable_web_page_preview=True,
            )
        except Exception as e:
            logger.warning(f"Не удалось отправить ЛС пользователю {user.id}: {e}")
    else:
        claimed_username = claim_info.get("username")
        mention = f"@{html.escape(str(claimed_username))}" if claimed_username else html.escape(str(claim_info.get("name") or "другим пользователем"))
        try:
            await callback.answer(f"⚠️ Этот лот уже занял {mention}!", show_alert=True)
        except TelegramBadRequest:
            pass
        taken_kb = InlineKeyboardBuilder()
        taken_kb.button(text=f"❌ Занято: {mention}", callback_data="claimed_taken")
        taken_kb.adjust(1)
        try:
            if callback.message:
                await callback.message.edit_reply_markup(reply_markup=taken_kb.as_markup())
        except Exception:
            pass


@router.callback_query(lambda c: c.data in ("claimed_self", "claimed_taken"))
async def handle_claimed_status(callback: types.CallbackQuery) -> None:
    if callback.data == "claimed_self":
        await callback.answer("✅ Этот лот закреплен за вами!", show_alert=False)
    else:
        await callback.answer("❌ Этот лот уже занят другим подписчиком.", show_alert=False)


@router.callback_query(F.data == "menu:main")
async def handle_menu_main_callback(callback: types.CallbackQuery, db: Database) -> None:
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(chat_id)
    text = get_main_menu_text(sub)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=get_main_menu_keyboard(sub))
        except Exception:
            await callback.message.answer(text, reply_markup=get_main_menu_keyboard(sub))
    await callback.answer()


@router.callback_query(F.data == "menu:profile")
async def handle_menu_profile_callback(callback: types.CallbackQuery, db: Database, config: AppConfig) -> None:
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(chat_id)
    username = html.escape(sub.username or "без_юзернейма")
    if sub.market_until and sub.market_until != "forever":
        try:
            exp = datetime.fromisoformat(str(sub.market_until))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            left = exp - now
            secs = int(left.total_seconds())
            if secs <= 0:
                sub_line = "❌ Не активна"
            elif secs < 3600:
                mins = max(1, secs // 60)
                sub_line = f"✅ Осталось {mins} мин."
            else:
                days = secs // 86400
                hours = (secs % 86400) // 3600
                mins = (secs % 3600) // 60
                if days > 0:
                    sub_line = f"✅ Осталось {days} д. {hours} ч."
                elif hours > 0:
                    sub_line = f"✅ Осталось {hours} ч. {mins} мин."
                else:
                    sub_line = f"✅ Осталось {mins} мин."
        except Exception:
            sub_line = "❌ Не активна"
    elif sub.market_until == "forever":
        sub_line = "♾️ Навсегда"
    else:
        sub_line = "❌ Не активна"
    text = (
        f"👤 @{username} · <code>{chat_id}</code>\n"
        f"💎 {SUBSCRIPTION_LABEL}: <b>{sub_line}</b>"
    )
    builder = InlineKeyboardBuilder()
    builder.button(text="◀️ Назад", callback_data="menu:main")
    builder.adjust(1)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=builder.as_markup())
    await callback.answer()


@router.callback_query(F.data == "menu:help")
async def handle_menu_help_callback(callback: types.CallbackQuery) -> None:
    text = (
        "📖 <b>Справка по сервису мониторинга подарков:</b>\n\n"
        "• 📦 <b>Мониторинг Маркета</b> — бот отслеживает появление выгодных листингов подарков за Telegram Stars.\n"
        "• 💎 <b>Мониторинг Улучшений</b> — отслеживание только что улучшенных подарков со всех коллекций, "
        "строго на фонах <b>Black</b> и <b>Оникс Black</b>.\n"
        "• 🔒 <b>Система бронирования лотов</b> — при получении алерта нажмите кнопку <b>[Занять]</b>. "
        "Лот будет закреплён за вами, а вам откроется прямая ссылка на диалог с продавцом для торга.\n"
        "• 💳 <b>Оплата подписки</b> — доступна в криптовалюте TON и USDT сети TON с автоматической проверкой платежей.\n\n"
        "<i>Всё управление ботом осуществляется исключительно с помощью интерактивных кнопок.</i>"
    )
    builder = InlineKeyboardBuilder()
    builder.button(text="💎 Подписка", callback_data="menu:tariffs")
    builder.button(text="← Назад", callback_data="menu:main")
    builder.adjust(1)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=builder.as_markup())
        except Exception:
            await callback.message.answer(text, reply_markup=builder.as_markup())
    await callback.answer()


@router.callback_query(F.data == "menu:price")
async def handle_menu_price_callback(callback: types.CallbackQuery, db: Database) -> None:
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(chat_id)
    text = get_price_text(sub)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=get_price_keyboard(sub))
    await callback.answer()


@router.callback_query(lambda c: bool(c.data and c.data.startswith("price_set:")))
async def handle_price_set_callback(callback: types.CallbackQuery, db: Database) -> None:
    _, min_str, max_str = callback.data.split(":")
    min_p, max_p = int(min_str), int(max_str)
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    await db.update_subscriber_price(chat_id, min_p, max_p)
    sub = await db.get_subscriber(chat_id)
    await callback.answer(f"✅ Установлен диапазон: {min_p} – {max_p} ★")
    if callback.message and sub:
        try:
            await callback.message.edit_text(get_price_text(sub), reply_markup=get_price_keyboard(sub))
        except Exception:
            pass


@router.callback_query(lambda c: bool(c.data and c.data.startswith("price_adj:")))
async def handle_price_adj_callback(callback: types.CallbackQuery, db: Database) -> None:
    _, field, delta_str = callback.data.split(":")
    delta = int(delta_str)
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(chat_id)
    new_min = sub.min_price
    new_max = sub.max_price
    if field == "min":
        new_min = max(0, new_min + delta)
        if new_min >= new_max:
            new_max = new_min + 100
    else:
        new_max = max(new_min + 50, new_max + delta)
    await db.update_subscriber_price(chat_id, new_min, new_max)
    sub.min_price = new_min
    sub.max_price = new_max
    await callback.answer(f"✅ Обновлено: {new_min} – {new_max} ★")
    if callback.message:
        try:
            await callback.message.edit_text(get_price_text(sub), reply_markup=get_price_keyboard(sub))
        except Exception:
            pass


@router.callback_query(F.data == "menu:toggle_active")
async def handle_menu_toggle_active_callback(callback: types.CallbackQuery, db: Database) -> None:
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        sub = await db.upsert_subscriber(chat_id)
    new_active = not sub.active
    if new_active:
        await db.upsert_subscriber(chat_id)
        sub.active = True
        msg = "Уведомления включены! ✅"
    else:
        await db.deactivate_subscriber(chat_id)
        sub.active = False
        msg = "Уведомления приостановлены. ⏸️"
    await callback.answer(msg)
    if callback.message:
        try:
            await callback.message.edit_text(get_main_menu_text(sub), reply_markup=get_main_menu_keyboard(sub))
        except Exception:
            pass


@router.callback_query(F.data == "menu:my")
async def handle_menu_my_callback(callback: types.CallbackQuery, db: Database, config: AppConfig) -> None:
    chat_id = callback.from_user.id
    items = await db.get_user_claimed_lots(chat_id, limit=10)
    builder = InlineKeyboardBuilder()
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    if not items:
        text = (
            "📭 <b>У вас пока нет занятых лотов.</b>\n\n"
            "Когда в ленте появится новый лот, нажмите кнопку <b>[Занять]</b>, "
            "чтобы забронировать его за собой и сразу получить ссылку на диалог с продавцом."
        )
        if callback.message:
            await callback.message.edit_text(text, reply_markup=builder.as_markup())
        await callback.answer()
        return
    text = f"📋 <b>Ваши последние занятые лоты ({len(items)}):</b>\n\n"
    for idx, (meta, lot) in enumerate(items, 1):
        event_type = getattr(lot, "event_type", "market")
        ev_title = "💎 Улучшение" if event_type == "upgrade" else "📦 Маркет"
        text += (
            f"<b>{idx}. {html.escape(str(lot.title))} #{lot.num}</b> ({ev_title})\n"
            f"• Цена: <b>{lot.price_stars} ★</b>\n"
            f"• Продавец: @{html.escape(lot.username) if lot.username else 'без_юзернейма'}\n"
            f"• Занято: <code>{format_datetime_msk(meta.get('claimed_at', ''), with_seconds=True)}</code>\n"
        )
        if lot.slug:
            text += f"• Ссылка: https://t.me/nft/{lot.slug}\n"
        text += "\n"
    if callback.message:
        await callback.message.edit_text(text, reply_markup=builder.as_markup(), disable_web_page_preview=True)
    await callback.answer()


@router.message(CustomTemplateState.waiting_for_template, F.text)
async def handle_custom_template_input(message: types.Message, db: Database, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if text.startswith("/"):
        if text.startswith("/admin"):
            return
        await state.clear()
        cancel_b = InlineKeyboardBuilder()
        cancel_b.button(text="◀️ Главное меню", callback_data="menu:main")
        await message.answer("⚠️ Ввод шаблона отменён из-за ввода команды.", reply_markup=cancel_b.as_markup())
        return
    if len(text) > 1000:
        cancel_b = InlineKeyboardBuilder()
        cancel_b.button(text="❌ Отмена", callback_data="template:cancel")
        await message.answer(
            "⚠️ <b>Текст слишком длинный!</b>\n\nМаксимальная длина шаблона — 1000 символов. Сократите текст и отправьте снова:",
            reply_markup=cancel_b.as_markup(), parse_mode="HTML",
        )
        return
    try:
        text.format(title="Chill Flame", num=123, offer=550, discount=50)
    except KeyError as ke:
        cancel_b = InlineKeyboardBuilder()
        cancel_b.button(text="❌ Отмена", callback_data="template:cancel")
        await message.answer(
            f"⚠️ <b>Неизвестная переменная в шаблоне:</b> <code>{{{ke.args[0]}}}</code>\n\n"
            "Разрешены только следующие переменные:\n"
            "• <code>{title}</code> — название подарка\n"
            "• <code>{num}</code> — номер подарка\n"
            "• <code>{offer}</code> — предложенная цена в Stars\n"
            "• <code>{discount}</code> — скидка в Stars\n\n"
            "Отправьте исправленный текст или нажмите «Отмена»:",
            reply_markup=cancel_b.as_markup(), parse_mode="HTML",
        )
        return
    except ValueError as ve:
        cancel_b = InlineKeyboardBuilder()
        cancel_b.button(text="❌ Отмена", callback_data="template:cancel")
        await message.answer(
            f"⚠️ <b>Синтаксическая ошибка в фигурных скобках:</b> <i>{html.escape(str(ve))}</i>\n\n"
            "Отправьте исправленный текст или нажмите «Отмена»:",
            reply_markup=cancel_b.as_markup(), parse_mode="HTML",
        )
        return
    chat_id = message.chat.id
    await db.update_subscriber_template(chat_id, text)
    await state.clear()
    builder = InlineKeyboardBuilder()
    builder.button(text="📝 Посмотреть шаблон", callback_data="menu:template")
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    await message.answer(
        "✅ <b>Индивидуальный шаблон сообщения успешно сохранён!</b>\n\n"
        f"<b>Ваш текст:</b>\n<code>{html.escape(text)}</code>\n\n"
        "Теперь при нажатии кнопки <b>«✉️ Написать продавцу»</b> у занятых вами лотов будет автоматически открываться этот текст с подставленными данными лота.",
        reply_markup=builder.as_markup(), parse_mode="HTML",
    )


def format_team_orders_view(items: List[Dict[str, Any]]) -> List[str]:
    total = len(items)
    if total == 0:
        return [
            "👥 <b>Заявки на вступление в Закрытую Тиму (/inf)</b>\n\n"
            "ℹ️ На данный момент заявок на вступление в тиму не создано."
        ]
    paid_items = [x for x in items if x["order"].status == "paid"]
    pending_items = [x for x in items if x["order"].status == "pending"]
    expired_items = [x for x in items if x["order"].status in ("expired", "cancelled")]
    ton_sum = sum(x["order"].amount / 1_000_000_000 for x in paid_items if x["order"].currency == "TON")
    usdt_sum = sum(x["order"].amount / 1_000_000 for x in paid_items if x["order"].currency == "USDT")
    header = (
        "👥 <b>Заявки на вступление в Закрытую Тиму (/inf)</b>\n\n"
        "📊 <b>Общая статистика:</b>\n"
        f"• Всего заявок: <b>{total}</b>\n"
        f"• ✅ Оплачено: <b>{len(paid_items)}</b> ({ton_sum:g} TON, {usdt_sum:.2f} USDT)\n"
        f"• ⏳ В ожидании: <b>{len(pending_items)}</b>\n"
        f"• ⌛ Истекло/Отменено: <b>{len(expired_items)}</b>\n\n"
        "──────────────\n\n"
    )
    status_titles = {
        "paid": "✅ Оплачено", "pending": "⏳ В ожидании оплаты",
        "expired": "⌛ Истекла", "cancelled": "❌ Отменена",
    }
    chunks = []
    current_chunk = header
    for item in items:
        order: Order = item["order"]
        username = item.get("username")
        first_name = item.get("first_name") or ""
        last_name = item.get("last_name") or ""
        full_name = f"{first_name} {last_name}".strip()
        if username:
            user_info = f"@{html.escape(str(username))} (ID: <code>{order.user_id}</code>)"
        elif full_name:
            user_info = f"{html.escape(full_name)} (ID: <code>{order.user_id}</code>)"
        else:
            user_info = f"ID: <code>{order.user_id}</code>"
        status_str = status_titles.get(order.status, order.status)
        created_str = format_datetime_msk(order.created_at, with_seconds=True)
        lines = [
            f"🧾 <b>Заявка #{order.id}</b> — {status_str}",
            f"• Клиент: {user_info}",
            f"• Сумма: <b>{order.human_amount} {order.currency}</b> (код: <code>{html.escape(str(order.comment))}</code>)",
            f"• Создана: <i>{created_str}</i>",
        ]
        if order.status == "paid":
            paid_str = format_datetime_msk(order.paid_at, with_seconds=True) if order.paid_at else "—"
            tx = order.tx_hash or "не указан"
            short_tx = f"{tx[:10]}...{tx[-8:]}" if len(tx) > 22 else tx
            lines.append(f"• Оплата: <i>{paid_str}</i> | TX: <code>{html.escape(short_tx)}</code>")
        elif order.status == "pending":
            exp_str = format_datetime_msk(order.expires_at, with_seconds=True)
            lines.append(f"• Истекает: <i>{exp_str}</i>")
        block = "\n".join(lines) + "\n\n"
        if len(current_chunk) + len(block) > 3800:
            chunks.append(current_chunk)
            current_chunk = block
        else:
            current_chunk += block
    if current_chunk:
        chunks.append(current_chunk)
    return chunks


@router.message(Command("inf"))
@router.message(F.text.lower().in_({"inf", "/inf"}))
async def handle_inf_command(message: types.Message, db: Database, config: Optional[AppConfig] = None) -> None:
    user = message.from_user
    username = (user.username or "").strip().lower().lstrip("@") if user else ""
    user_id = user.id if user else 0
    admin_u = (config.admin_username or "").strip().lower().lstrip("@") if config else ""
    is_owner = bool(config and config.owner_chat_id and user_id == config.owner_chat_id)
    is_admin = bool(admin_u and username == admin_u)
    if not (is_owner or is_admin):
        await message.answer("⛔ У вас нет доступа к этой команде.")
        return
    orders = await db.get_team_orders()
    chunks = format_team_orders_view(orders)
    builder = InlineKeyboardBuilder()
    builder.button(text="🔄 Обновить список", callback_data="inf:refresh")
    builder.adjust(1)
    for idx, chunk in enumerate(chunks):
        kb = builder.as_markup() if idx == 0 else None
        await message.answer(chunk, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data == "inf:refresh")
async def handle_inf_refresh(callback: types.CallbackQuery, db: Database, config: Optional[AppConfig] = None) -> None:
    user = callback.from_user
    username = (user.username or "").strip().lower().lstrip("@") if user else ""
    user_id = user.id if user else 0
    admin_u = (config.admin_username or "").strip().lower().lstrip("@") if config else ""
    is_owner = bool(config and config.owner_chat_id and user_id == config.owner_chat_id)
    is_admin = bool(admin_u and username == admin_u)
    if not (is_owner or is_admin):
        await callback.answer("⛔ У вас нет доступа к этой функции.", show_alert=True)
        return
    orders = await db.get_team_orders()
    chunks = format_team_orders_view(orders)
    builder = InlineKeyboardBuilder()
    builder.button(text="🔄 Обновить список", callback_data="inf:refresh")
    builder.adjust(1)
    if callback.message:
        try:
            await callback.message.edit_text(chunks[0], reply_markup=builder.as_markup(), disable_web_page_preview=True)
        except Exception:
            pass
        for chunk in chunks[1:]:
            await callback.message.answer(chunk, disable_web_page_preview=True)
    await callback.answer("Список заявок обновлён!")


@router.message(PromoState.waiting_code, F.text)
async def handle_promo_code_input(message: types.Message, state: FSMContext, db: Database, bot: Bot = None) -> None:
    code = (message.text or "").strip().upper()
    await state.clear()
    if not promo_manager:
        await message.answer("⚠️ Менеджер промокодов не инициализирован.")
        return

    ok, msg = await promo_manager.redeem(code, message.from_user.id, db)
    builder = InlineKeyboardBuilder()
    builder.adjust(1)

    if ok:
        invite_link = None
        already_in_chat = False
        if bot is not None and TRIAL_CHAT_ID:
            already_in_chat = await check_group_member(bot, message.from_user.id, chat_id=TRIAL_CHAT_ID)

        if bot is not None and TRIAL_CHAT_ID and not already_in_chat:
            try:
                await _revoke_user_links(bot, message.from_user.id)
            except Exception:
                pass
            try:
                expire_ts = int((datetime.now(timezone.utc) + timedelta(hours=24)).timestamp())
                link_obj = await bot.create_chat_invite_link(
                    chat_id=TRIAL_CHAT_ID,
                    member_limit=1,
                    expire_date=expire_ts,
                    name=f"promo_{message.from_user.id}_{int(time.time())}",
                )
                invite_link = link_obj.invite_link
            except Exception as e:
                logger.warning(f"Не удалось создать ссылку для промокода {code}: {e}")

        if already_in_chat:
            text = (
                f"✅ <b>Промокод активирован!</b>\n\n{msg}\n\n"
                f"Вы уже состоите в беседе с листингами."
            )
        elif invite_link:
            text = (
                f"✅ <b>Промокод активирован!</b>\n\n{msg}\n\n"
                f'Ссылка на беседу с листингами — <a href="{invite_link}">вступить</a>\n\n'
                f"<i>Ссылка одноразовая, действует 24 часа.</i>"
            )
            builder.button(text="🚀 Вступить в беседу с листингами", url=invite_link)
        else:
            text = f"✅ <b>Промокод активирован!</b>\n\n{msg}"

        builder.button(text="◀️ Главное меню", callback_data="menu:main")
        await message.answer(text, reply_markup=builder.as_markup(), disable_web_page_preview=False)
    else:
        builder.button(text="◀️ Главное меню", callback_data="menu:main")
        await message.answer(msg, reply_markup=builder.as_markup())


@router.message(F.text)
async def handle_text_message(message: types.Message, db: Database, config: Optional[AppConfig] = None) -> None:
    text = (message.text or "").strip()
    chat_id = message.chat.id
    sub = await db.get_subscriber(chat_id)
    if not sub:
        user = message.from_user
        sub = await db.upsert_subscriber(
            chat_id,
            username=str(user.username) if (user and isinstance(user.username, str)) else None,
            first_name=str(user.first_name) if (user and isinstance(user.first_name, str)) else None,
            last_name=str(user.last_name) if (user and isinstance(user.last_name, str)) else None,
        )
    clean_text = text.replace("/price", "").strip()
    parts = clean_text.split()
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        min_p, max_p = int(parts[0]), int(parts[1])
        if min_p >= 0 and max_p > min_p:
            await db.update_subscriber_price(chat_id, min_p, max_p)
            sub.min_price = min_p
            sub.max_price = max_p
            builder = InlineKeyboardBuilder()
            builder.button(text="◀️ Главное меню", callback_data="menu:main")
            builder.adjust(1)
            await message.answer(
                f"✅ <b>Диапазон цен успешно обновлён!</b>\n\n"
                f"Теперь вы будете получать уведомления о лотах от <b>{min_p}</b> до <b>{max_p} ★</b>.",
                reply_markup=builder.as_markup(),
            )
            return
    if text.upper().startswith("PROMO"):
        await message.answer(
            "🎟️ Чтобы активировать промокод, откройте меню <b>🎁 Промокоды → Ввести промокод</b>."
        )
        return
    menu_text = get_main_menu_text(sub)
    await message.answer(menu_text, reply_markup=get_main_menu_keyboard(sub))


@router.callback_query(F.data == "promo:menu")
async def handle_promo_menu(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    builder = InlineKeyboardBuilder()
    builder.button(text="🎟️ Ввести промокод", callback_data="promo:enter")
    builder.button(text="◀️ Главное меню", callback_data="menu:main")
    builder.adjust(1)
    if callback.message:
        await callback.message.edit_text(
            "🎁 <b>Промокоды</b>\n\nНажмите «Ввести промокод» и отправьте код сообщением.",
            reply_markup=builder.as_markup(),
        )
    await callback.answer()


@router.callback_query(F.data == "promo:enter")
async def handle_promo_enter(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.set_state(PromoState.waiting_code)
    builder = InlineKeyboardBuilder()
    builder.button(text="❌ Отмена", callback_data="promo:cancel")
    if callback.message:
        await callback.message.edit_text(
            "🎟️ <b>Введите промокод:</b>\n\nОтправьте код одним сообщением.",
            reply_markup=builder.as_markup(),
        )
    await callback.answer()


@router.callback_query(F.data == "promo:cancel")
async def handle_promo_cancel(callback: types.CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    sub = await db.get_subscriber(callback.from_user.id) or await db.upsert_subscriber(callback.from_user.id)
    if callback.message:
        await callback.message.edit_text(get_main_menu_text(sub), reply_markup=get_main_menu_keyboard(sub))
    await callback.answer("Отменено")


_bot_api_semaphore = asyncio.Semaphore(25)
_chat_cooldowns: Dict[int, float] = {}
_chat_last_send: Dict[int, float] = {}
_chat_locks: Dict[int, asyncio.Lock] = {}


def _get_chat_lock(chat_id: int) -> asyncio.Lock:
    if chat_id not in _chat_locks:
        _chat_locks[chat_id] = asyncio.Lock()
    return _chat_locks[chat_id]


async def send_notification_to_user(
    bot: Bot, chat_id: int, text: str, reply_markup: Optional[types.InlineKeyboardMarkup],
    db: Database, message_thread_id: Optional[int] = None,
) -> Optional[types.Message]:
    now_ts = asyncio.get_running_loop().time()
    cooldown_until = _chat_cooldowns.get(chat_id, 0.0)
    if cooldown_until > now_ts:
        logger.debug(f"Чат {chat_id} временно на КД после 429 еще {cooldown_until - now_ts:.1f} сек. Пропуск отправки.")
        return None
    lock = _get_chat_lock(chat_id)
    async with lock:
        now_ts = asyncio.get_running_loop().time()
        cooldown_until = _chat_cooldowns.get(chat_id, 0.0)
        if cooldown_until > now_ts:
            return None
        last_time = _chat_last_send.get(chat_id, 0.0)
        elapsed = now_ts - last_time
        if elapsed < 0.05:
            await asyncio.sleep(0.05 - elapsed)
        _chat_last_send[chat_id] = asyncio.get_running_loop().time()
        for attempt in range(3):
            try:
                async with _bot_api_semaphore:
                    send_kwargs: Dict[str, Any] = {
                        "chat_id": chat_id, "text": text,
                        "reply_markup": reply_markup, "disable_web_page_preview": False,
                    }
                    if message_thread_id is not None and message_thread_id > 0:
                        send_kwargs["message_thread_id"] = message_thread_id
                    msg = await bot.send_message(**send_kwargs)
                    return msg
            except TelegramRetryAfter as e:
                wait_time = e.retry_after
                logger.warning(
                    f"Bot API Flood control (429)! Для чата {chat_id} Telegram требует ожидание {wait_time} сек. "
                    f"Ожидание и повторная отправка..."
                )
                _chat_cooldowns[chat_id] = asyncio.get_running_loop().time() + wait_time
                if wait_time <= 10 and attempt < 2:
                    await asyncio.sleep(wait_time + 0.2)
                    continue
                return None
            except TelegramForbiddenError:
                logger.debug(f"Пользователь {chat_id} заблокировал бота или деактивирован. Отключение подписки.")
                await db.deactivate_subscriber(chat_id)
                return None
            except TelegramBadRequest as e:
                err_text = str(e).lower()
                if "chat not found" in err_text or "user not found" in err_text:
                    logger.debug(f"Чат {chat_id} не найден. Отключение подписки.")
                    await db.deactivate_subscriber(chat_id)
                    return None
                logger.warning(f"Ошибка запроса TelegramBadRequest при отправке {chat_id}: {e}")
                return None
            except (TelegramNetworkError, Exception) as e:
                if attempt == 0 and ("disconnected" in str(e).lower() or isinstance(e, TelegramNetworkError)):
                    await asyncio.sleep(0.4)
                    continue
                logger.error(f"Ошибка при отправке сообщения в {chat_id}: {e}")
                return None
        return None


def lot_priority_key(lot: LotItem) -> int:
    if getattr(lot, "motivated", False):
        return 0
    if getattr(lot, "liquid", False):
        return 1
    if getattr(lot, "stale", False):
        return 2
    return 3


async def outbox_broadcaster_worker(bot: Bot, db: Database, config: AppConfig) -> None:
    logger.info("Воркер рассылки outbox запущен (ускоренный режим).")
    while True:
        try:
            target_group_id = getattr(config, "logs_chat_id", None) or REQUIRED_GROUP_ID
            if not target_group_id:
                logger.warning("Не задан ID группы для логов (logs_chat_id / REQUIRED_GROUP_ID).")
                await asyncio.sleep(1.0)
                continue
            pending_items = await db.get_pending_outbox(limit=100)
            if not pending_items:
                await asyncio.sleep(0.05)
                continue
            if len(pending_items) > 1:
                pending_items.sort(key=lambda item: lot_priority_key(item[1]))
            for outbox_id, lot in pending_items:
                await db.mark_outbox_processing(outbox_id)
                event_type = getattr(lot, "event_type", "market")
                max_allowed = getattr(config, "max_nft_gifts", 5) or 5
                if (
                    event_type != "upgrade"
                    and (lot.nft_gifts_count is None or lot.nft_gifts_count <= 0 or lot.nft_gifts_count > max_allowed)
                ):
                    await db.mark_outbox_done(outbox_id)
                    continue

                message_text = lot.format_notification_html()

                builder = InlineKeyboardBuilder()
                builder.button(text="Занять", callback_data=f"claim:{outbox_id}")
                if lot.slug:
                    builder.button(text="ПОКАЗАТЬ ПОДАРОК", url=f"https://t.me/nft/{lot.slug}")
                builder.adjust(1)
                reply_markup = builder.as_markup()

                thread_id = await resolve_log_topic_id(lot, config)

                try:
                    sent_msg = await send_notification_to_user(
                        bot=bot, chat_id=target_group_id, text=message_text,
                        reply_markup=reply_markup, db=db, message_thread_id=thread_id,
                    )
                    if sent_msg and hasattr(sent_msg, "message_id"):
                        await db.record_outbox_dispatch(
                            outbox_id=outbox_id, chat_id=target_group_id, message_id=sent_msg.message_id,
                        )
                    listings_gid = getattr(config, "listings_chat_id", None)
                    if listings_gid and listings_gid != target_group_id:
                        try:
                            l_msg = await send_notification_to_user(
                                bot=bot, chat_id=listings_gid, text=message_text,
                                reply_markup=reply_markup, db=db,
                            )
                            if l_msg and hasattr(l_msg, "message_id"):
                                await db.record_outbox_dispatch(
                                    outbox_id=outbox_id, chat_id=listings_gid, message_id=l_msg.message_id,
                                )
                        except Exception as l_err:
                            logger.warning(f"Не удалось отправить лог в группу листингов {listings_gid}: {l_err}")
                    logger.info(
                        f"✅ [БОТ] Лог outbox #{outbox_id} ({lot.title} #{lot.num}, {lot.price_stars} ★, {event_type}) отправлен в группу {target_group_id} (topic={thread_id})"
                    )
                except Exception as grp_err:
                    logger.error(f"Ошибка при отправке лога в группу {target_group_id} (topic={thread_id}): {grp_err}")

                await db.mark_outbox_done(outbox_id)
        except asyncio.CancelledError:
            logger.info("Воркер рассылки получил сигнал отмены.")
            raise
        except Exception as e:
            logger.error(f"Ошибка в цикле рассылки outbox: {e}", exc_info=True)
            await asyncio.sleep(1)


async def notify_owner(bot: Optional[Bot], db: Database, config: AppConfig, text: str) -> None:
    if bot is None:
        return
    target_id = config.owner_chat_id
    if not target_id:
        admin_id_str = await db.get_setting("admin_id")
        if admin_id_str:
            try:
                target_id = int(admin_id_str)
            except ValueError:
                pass
    if target_id:
        try:
            await bot.send_message(chat_id=target_id, text=text, disable_web_page_preview=True)
        except Exception as e:
            logger.warning(f"Не удалось отправить уведомление владельцу ({target_id}): {e}")
    else:
        logger.info(f"Владелец бота не задан, служебное сообщение: {text}")


async def verify_and_process_payments(
    bot: Optional[Bot],
    db: Database,
    config: AppConfig,
    verifier: Optional[PaymentVerifier] = None,
) -> int:
    if not config.owner_address:
        logger.debug("OWNER_ADDRESS не настроен, проверка платежей пропущена.")
        return 0

    if verifier is None:
        verifier = PaymentVerifier(
            owner_address=config.owner_address,
            ton_network=config.ton_network,
            tonapi_key=config.tonapi_key,
            usdt_master=config.usdt_master_address,
        )

    processed_count = 0
    try:
        transfers = await verifier.fetch_incoming_transfers()
    except Exception as e:
        logger.error(f"Ошибка получения входящих переводов из блокчейна: {e}")
        return 0

    for transfer in transfers:
        if await db.is_payment_processed(transfer.tx_hash):
            continue
        if transfer.amount <= 0:
            await db.mark_tx_ignored(transfer.tx_hash)
            continue

        raw_comment = (transfer.comment or "").strip()
        if not (raw_comment and raw_comment.lower().startswith("gp-")):
            await db.mark_tx_ignored(transfer.tx_hash)
            continue

        if transfer.currency == "TON":
            amt_display = f"{transfer.amount / 1_000_000_000:.4f}".rstrip("0").rstrip(".") + " TON"
        else:
            amt_display = f"{transfer.amount / 1_000_000:.2f} USDT"

        order = await db.get_order_by_comment(raw_comment)

        if not order:
            await db.record_unmatched_payment(
                tx_hash=transfer.tx_hash,
                currency=transfer.currency,
                amount=transfer.amount,
                comment=raw_comment,
                reason="Заявка с таким комментарием не найдена в базе",
            )
            notify_text = (
                "⚠️ <b>Входящий платёж с кодом подписки без действующей заявки!</b>\n\n"
                f"• Сумма: <b>{amt_display}</b>\n"
                f"• Валюта: <b>{transfer.currency}</b>\n"
                f"• Комментарий: <code>{html.escape(raw_comment)}</code>\n"
                f"• Отправитель: <code>{transfer.sender or 'неизвестно'}</code>\n"
                f"• TX Hash: <code>{transfer.tx_hash}</code>\n\n"
                "Платёж сохранён в базе (unmatched_payments), автоматически не зачислен."
            )
            await notify_owner(bot, db, config, notify_text)
            continue

        if order.status == "paid":
            await db.record_unmatched_payment(
                tx_hash=transfer.tx_hash,
                currency=transfer.currency,
                amount=transfer.amount,
                comment=raw_comment,
                reason=f"Заявка #{order.id} уже была оплачена",
            )
            notify_text = (
                f"⚠️ <b>Повторный платёж по уже оплаченной заявке #{order.id}!</b>\n\n"
                f"• Пользователь: <code>{order.user_id}</code>\n"
                f"• Сумма: <b>{amt_display}</b>\n"
                f"• TX Hash: <code>{transfer.tx_hash}</code>\n"
                f"• Комментарий: <code>{html.escape(raw_comment)}</code>"
            )
            await notify_owner(bot, db, config, notify_text)
            continue

        now_utc = datetime.now(timezone.utc)
        order_exp = datetime.fromisoformat(order.expires_at)
        if order_exp.tzinfo is None:
            order_exp = order_exp.replace(tzinfo=timezone.utc)

        if order.status == "expired" or now_utc > order_exp:
            await db.mark_order_expired(order.id)
            await db.record_unmatched_payment(
                tx_hash=transfer.tx_hash,
                currency=transfer.currency,
                amount=transfer.amount,
                comment=raw_comment,
                reason=f"Заявка #{order.id} истекла к моменту платежа",
            )
            notify_owner_text = (
                f"⚠️ <b>Платёж по истекшей заявке #{order.id}!</b>\n\n"
                f"• Пользователь: <code>{order.user_id}</code>\n"
                f"• Сумма: <b>{amt_display}</b>\n"
                f"• Валюта: <b>{transfer.currency}</b>\n"
                f"• Комментарий: <code>{html.escape(raw_comment)}</code>\n"
                f"• Истекла: <code>{order.expires_at}</code>\n"
                f"• TX Hash: <code>{transfer.tx_hash}</code>\n\n"
                "Автоматически не засчитано. Требуется ручная проверка администратором."
            )
            await notify_owner(bot, db, config, notify_owner_text)
            if bot is not None:
                user_msg = (
                    f"⚠️ <b>Оплата по заявке #{order.id} поступила после истечения срока!</b>\n\n"
                    f"Срок действия заявки истёк (<code>{format_datetime_msk(order.expires_at, with_seconds=True)}</code>).\n"
                    f"Сумма: <b>{amt_display}</b>\n"
                    f"TX Hash: <code>{transfer.tx_hash}</code>\n\n"
                    "Пожалуйста, свяжитесь с поддержкой/администратором для ручного зачисления подписки."
                )
                try:
                    await bot.send_message(chat_id=order.user_id, text=user_msg)
                except Exception as e:
                    logger.warning(f"Не удалось отправить сообщение пользователю {order.user_id}: {e}")
            continue

        if transfer.currency != order.currency:
            await db.record_unmatched_payment(
                tx_hash=transfer.tx_hash,
                currency=transfer.currency,
                amount=transfer.amount,
                comment=raw_comment,
                reason=f"Несовпадение валюты: ожидалась {order.currency}, получена {transfer.currency}",
            )
            await notify_owner(
                bot, db, config,
                f"⚠️ Несовпадение валюты по заявке #{order.id}: ожидалась {order.currency}, получена {transfer.currency} (TX: {transfer.tx_hash})",
            )
            continue

        if transfer.amount < order.amount:
            if order.currency == "TON":
                exp_display = f"{order.amount / 1_000_000_000:.4f}".rstrip("0").rstrip(".") + " TON"
            else:
                exp_display = f"{order.amount / 1_000_000:.2f} USDT"
            await db.record_unmatched_payment(
                tx_hash=transfer.tx_hash,
                currency=transfer.currency,
                amount=transfer.amount,
                comment=raw_comment,
                reason=f"Недоплата: получено {transfer.amount}, требовалось {order.amount}",
            )
            if bot is not None:
                user_err = (
                    f"⚠️ <b>Недоплата по заявке #{order.id}!</b>\n\n"
                    f"• Получено: <b>{amt_display}</b>\n"
                    f"• Требовалось: <b>{exp_display}</b>\n"
                    f"• TX Hash: <code>{transfer.tx_hash}</code>\n\n"
                    "Платёж не засчитан. Пожалуйста, обратитесь к администратору."
                )
                try:
                    await bot.send_message(chat_id=order.user_id, text=user_err)
                except Exception as e:
                    logger.warning(f"Не удалось отправить сообщение о недоплате пользователю {order.user_id}: {e}")
            owner_err = (
                f"⚠️ <b>Недоплата по заявке #{order.id}!</b>\n\n"
                f"• Пользователь: <code>{order.user_id}</code>\n"
                f"• Получено: <b>{amt_display}</b>\n"
                f"• Требовалось: <b>{exp_display}</b>\n"
                f"• TX Hash: <code>{transfer.tx_hash}</code>\n"
                f"• Комментарий: <code>{html.escape(raw_comment)}</code>"
            )
            await notify_owner(bot, db, config, owner_err)
            continue

        success, msg, updated_sub = await db.process_successful_payment(
            order_id=order.id,
            tx_hash=transfer.tx_hash,
            actual_amount=transfer.amount,
            currency=transfer.currency,
        )
        if not success:
            logger.error(f"Не удалось зачислить платёж #{order.id}: {msg}")
            continue

        processed_count += 1

        if order.sub_type == "team":
            team_link = getattr(config, "team_invite_link", "https://t.me/+your_team_invite_link")
            user_success_msg = (
                f"🎉 <b>Оплата успешно получена! Доступ в закрытую тиму открыт!</b>\n\n"
                f"📋 Услуга: <b>{html.escape(str(order.sub_title))}</b> ({html.escape(str(order.duration_title))})\n"
                f"🔗 Хэш транзакции: <code>{transfer.tx_hash}</code>\n\n"
                f"👉 <b>Ваша ссылка для вступления:</b>\n{team_link}\n\n"
                "<i>Ссылка также всегда доступна в вашем /profile</i>\n"
                "Добро пожаловать в команду!"
            )
            team_kb = InlineKeyboardBuilder()
            team_kb.button(text="🚀 Вступить в закрытую тиму", url=team_link)
            team_kb.button(text="👤 Мой профиль", callback_data="menu:profile")
            team_kb.button(text="◀️ Главное меню", callback_data="menu:main")
            team_kb.adjust(1)
            if bot is not None:
                try:
                    await bot.send_message(
                        chat_id=order.user_id, text=user_success_msg,
                        reply_markup=team_kb.as_markup(), disable_web_page_preview=True,
                    )
                except Exception as e:
                    logger.warning(f"Не удалось отправить уведомление об оплате пользователю {order.user_id}: {e}")
        else:
            if updated_sub:
                if order.sub_type == "both":
                    until_lines = (
                        f"• Маркет: <b>{html.escape(str(updated_sub.market_until if updated_sub.market_until != 'forever' else 'навсегда'))}</b>\n"
                        f"• Улучшения: <b>{html.escape(str(updated_sub.upgrades_until if updated_sub.upgrades_until != 'forever' else 'навсегда'))}</b>"
                    )
                elif order.sub_type == "market":
                    until_lines = f"• Срок действия: <b>{html.escape(str(updated_sub.market_until if updated_sub.market_until != 'forever' else 'навсегда'))}</b>"
                else:
                    until_lines = f"• Срок действия: <b>{html.escape(str(updated_sub.upgrades_until if updated_sub.upgrades_until != 'forever' else 'навсегда'))}</b>"
            else:
                until_lines = f"• Срок: <b>{html.escape(str(order.duration_title))}</b>"
            user_success_msg = (
                f"🎉 <b>Оплата успешно получена и подписка активирована!</b>\n\n"
                f"📋 Тариф: <b>{html.escape(str(order.sub_title))}</b> ({html.escape(str(order.duration_title))})\n"
                f"{until_lines}\n\n"
                f"🔗 Хэш транзакции: <code>{transfer.tx_hash}</code>\n\n"
                "Спасибо за покупку! Настроить получение алертов можно командами /mode и /price. "
                "Статус подписки доступен в /profile."
            )
            if bot is not None:
                try:
                    await bot.send_message(chat_id=order.user_id, text=user_success_msg)
                except Exception as e:
                    logger.warning(f"Не удалось отправить уведомление об оплате пользователю {order.user_id}: {e}")

        owner_success_msg = (
            f"💰 <b>Успешная оплата подписки!</b>\n\n"
            f"• Заявка: <b>#{order.id}</b>\n"
            f"• Пользователь: <code>{order.user_id}</code>\n"
            f"• Тариф: <b>{html.escape(str(order.sub_title))}</b> ({html.escape(str(order.duration_title))})\n"
            f"• Сумма: <b>{amt_display}</b>\n"
            f"• TX Hash: <code>{transfer.tx_hash}</code>"
        )
        await notify_owner(bot, db, config, owner_success_msg)

    return processed_count


async def payment_checker_worker(bot: Bot, db: Database, config: AppConfig) -> None:
    logger.info("Воркер проверки платежей запущен.")
    while True:
        try:
            await verify_and_process_payments(bot, db, config)
        except asyncio.CancelledError:
            logger.info("Воркер проверки платежей останавливается...")
            break
        except Exception as e:
            logger.error(f"Ошибка в цикле проверки платежей: {e}", exc_info=True)
        try:
            await asyncio.sleep(25)
        except asyncio.CancelledError:
            break


async def subscription_reminder_worker(bot: Bot, db: Database) -> None:
    logger.info("Воркер напоминаний о подписке ОТКЛЮЧЁН.")
    while True:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            break


async def invite_link_cleanup_worker(bot: Bot, db: Database) -> None:
    """
    Отзывает одноразовые инвайт-ссылки trial_* / promo_* после первого вступления.
    Опрашивает API каждые 2 секунды.
    """
    logger.info("Воркер очистки одноразовых инвайт-ссылок запущен (интервал 2 сек).")
    while True:
        try:
            if TRIAL_CHAT_ID and bot is not None:
                try:
                    links = await bot.get_chat_invite_links(
                        chat_id=TRIAL_CHAT_ID,
                        revoked=False,
                        admin_id=bot.id,
                    )
                    for lnk in getattr(links, "invite_links", []) or []:
                        nm = getattr(lnk, "name", "") or ""
                        if not (nm.startswith("trial_") or nm.startswith("promo_")):
                            continue
                        uses = int(getattr(lnk, "uses_count", 0) or 0)
                        if uses >= 1:
                            link_val = getattr(lnk, "invite_link", None) or getattr(lnk, "link", None)
                            if link_val:
                                try:
                                    await bot.revoke_chat_invite_link(
                                        chat_id=TRIAL_CHAT_ID,
                                        invite_link=link_val,
                                    )
                                    logger.info(f"🔗 Отозвана использованная ссылка {nm} (uses={uses})")
                                except Exception as rev_err:
                                    logger.warning(f"Не удалось отозвать ссылку {nm}: {rev_err}")
                except Exception as e:
                    logger.debug(f"invite_link_cleanup_worker: ошибка получения ссылок: {e}")
        except asyncio.CancelledError:
            logger.info("Воркер очистки ссылок останавливается...")
            break
        except Exception as e:
            logger.error(f"Ошибка в invite_link_cleanup_worker: {e}", exc_info=True)
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            break


async def trial_kick_worker(bot: Bot, db: Database) -> None:
    """
    Кикает из триал-чата всех, у кого закончилась подписка
    (market_until и upgrades_until истекли или None).
    Пока подписка активна — не кикает.
    ПРИ КИКЕ ТАКЖЕ ОТЗЫВАЕТ ВСЕ ССЫЛКИ ПОЛЬЗОВАТЕЛЯ.
    """
    logger.info("Воркер кика из триал-чата запущен (по окончании подписки).")
    while True:
        try:
            if TRIAL_CHAT_ID and bot is not None:
                now = datetime.now(timezone.utc)

                async with aiosqlite.connect(db.db_path) as adb:
                    await adb.execute("PRAGMA busy_timeout=10000;")
                    async with adb.execute(
                        """
                        SELECT chat_id, market_until, upgrades_until
                        FROM subscribers
                        WHERE (market_until IS NOT NULL AND market_until != 'forever')
                           OR (upgrades_until IS NOT NULL AND upgrades_until != 'forever')
                        """
                    ) as cur:
                        rows = await cur.fetchall()

                for uid, mu, uu in rows:
                    market_active = False
                    upgrades_active = False

                    if mu == "forever":
                        market_active = True
                    elif mu:
                        try:
                            exp = datetime.fromisoformat(str(mu))
                            if exp.tzinfo is None:
                                exp = exp.replace(tzinfo=timezone.utc)
                            if exp > now:
                                market_active = True
                        except Exception:
                            pass

                    if uu == "forever":
                        upgrades_active = True
                    elif uu:
                        try:
                            exp = datetime.fromisoformat(str(uu))
                            if exp.tzinfo is None:
                                exp = exp.replace(tzinfo=timezone.utc)
                            if exp > now:
                                upgrades_active = True
                        except Exception:
                            pass

                    if market_active or upgrades_active:
                        continue

                    try:
                        member = await bot.get_chat_member(chat_id=TRIAL_CHAT_ID, user_id=uid)
                        status = getattr(member, "status", None)
                        if status not in ("member", "administrator", "creator", "restricted"):
                            continue
                    except Exception:
                        continue

                    try:
                        await _revoke_user_links(bot, uid)
                    except Exception as e:
                        logger.warning(f"Не удалось отозвать ссылки для {uid}: {e}")

                    try:
                        await bot.ban_chat_member(chat_id=TRIAL_CHAT_ID, user_id=uid)
                        await bot.unban_chat_member(chat_id=TRIAL_CHAT_ID, user_id=uid)
                        logger.info(f"👢 Пользователь {uid} кикнут из триал-чата (подписка истекла).")
                    except Exception as e:
                        logger.warning(f"Не удалось кикнуть {uid} из триал-чата: {e}")

        except asyncio.CancelledError:
            logger.info("Воркер кика триалов останавливается...")
            break
        except Exception as e:
            logger.error(f"Ошибка в цикле кика триалов: {e}", exc_info=True)

        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            break


async def main() -> None:
    global promo_manager
    config = load_config()
    if not config.bot_token:
        logger.error("BOT_TOKEN не указан в .env! Укажите токен от @BotFather.")
        sys.exit(1)
    db = Database(config.database_path)
    await db.init_db()
    promo_manager = PromoManager(config.database_path)
    await promo_manager.init_table()
    recovered_count = await db.reset_processing_outbox()
    if recovered_count > 0:
        logger.info(f"🔄 Восстановлено {recovered_count} лотов (processing -> pending).")
    bot = Bot(
        token=config.bot_token,
        session=ResilientAiohttpSession(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp["db"] = db
    dp["config"] = config
    logging_mw = ConsoleLoggingMiddleware()
    dp.message.outer_middleware(logging_mw)
    dp.callback_query.outer_middleware(logging_mw)
    dp.include_router(admin_router)
    dp.include_router(router)

    bot_info = None
    for attempt in range(1, 11):
        try:
            bot_info = await bot.get_me()
            logger.info(f"Бот запущен: @{bot_info.username} (ID: {bot_info.id})")
            break
        except (TelegramNetworkError, Exception) as e:
            logger.warning(f"Попытка {attempt}/10: не удалось подключиться к api.telegram.org ({e}). Повтор через 4 сек...")
            await asyncio.sleep(4)
    if not bot_info:
        logger.error("Не удалось подключиться к Telegram Bot API.")
        await bot.session.close()
        return

    try:
        await bot.set_my_commands([
            types.BotCommand(command="admin", description="Панель администратора"),
        ])
    except Exception as e:
        logger.warning(f"Не удалось установить команды в меню: {e}")

    stop_event = asyncio.Event()

    async def broadcaster_supervisor() -> None:
        while not stop_event.is_set():
            try:
                await outbox_broadcaster_worker(bot, db, config)
            except asyncio.CancelledError:
                if stop_event.is_set():
                    break
            except Exception as e:
                logger.critical(f"Критическая ошибка воркера рассылки: {e}. Перезапуск через 3 сек...")
                await asyncio.sleep(3)

    async def payments_supervisor() -> None:
        while not stop_event.is_set():
            try:
                await payment_checker_worker(bot, db, config)
            except asyncio.CancelledError:
                if stop_event.is_set():
                    break
            except Exception as e:
                logger.critical(f"Критическая ошибка воркера проверки платежей: {e}. Перезапуск через 3 сек...")
                await asyncio.sleep(3)

    async def reminders_supervisor() -> None:
        while not stop_event.is_set():
            try:
                await subscription_reminder_worker(bot, db)
            except asyncio.CancelledError:
                if stop_event.is_set():
                    break
            except Exception as e:
                logger.critical(f"Критическая ошибка воркера напоминаний: {e}. Перезапуск через 3 сек...")
                await asyncio.sleep(3)

    async def trial_kick_supervisor() -> None:
        while not stop_event.is_set():
            try:
                await trial_kick_worker(bot, db)
            except asyncio.CancelledError:
                if stop_event.is_set():
                    break
            except Exception as e:
                logger.critical(f"Критическая ошибка воркера кика триалов: {e}. Перезапуск через 3 сек...")
                await asyncio.sleep(3)

    async def invite_cleanup_supervisor() -> None:
        while not stop_event.is_set():
            try:
                await invite_link_cleanup_worker(bot, db)
            except asyncio.CancelledError:
                if stop_event.is_set():
                    break
            except Exception as e:
                logger.critical(f"Критическая ошибка воркера очистки ссылок: {e}. Перезапуск через 3 сек...")
                await asyncio.sleep(3)

    tasks = [
        asyncio.create_task(broadcaster_supervisor()),
        asyncio.create_task(payments_supervisor()),
        asyncio.create_task(reminders_supervisor()),
        asyncio.create_task(trial_kick_supervisor()),
        asyncio.create_task(invite_cleanup_supervisor()),
    ]

    logger.info("Начало приема обновлений через Bot API polling...")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        stop_event.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")