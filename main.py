import asyncio
import sqlite3
import tempfile
import aiosqlite
import os
import re
from html import escape as html_escape
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from aiogram.filters import CommandStart, CommandObject, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from config import *
from keys import init_keys_table, issue_key_for_user, issue_key_for_payment, generate_keys, free_keys_left, user_keys, revoke_key

# --- ИМПОРТ SDK ROLLYPAY ---
from rollypay import RollyPayClient
rolly_client = RollyPayClient(api_key=ROLLY_API_KEY)
print("RollyPay SDK УСПЕШНО ЗАГРУЖЕН!")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
from keys import DB_PATH  # путь к базе задаётся в keys.py

class AgreementState(StatesGroup):
    waiting_accept = State()

class ReviewState(StatesGroup):
    waiting_for_text = State()

class WithdrawState(StatesGroup):
    waiting_card = State()

# --- БАЗА ---
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            agreed INTEGER DEFAULT 0, joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS stats (
            id INTEGER PRIMARY KEY CHECK (id = 1), completed_orders INTEGER DEFAULT 0
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER UNIQUE,
            username TEXT, text TEXT, status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
            product_version TEXT, purchased_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
            payment_id TEXT UNIQUE, status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER,
            card TEXT, status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        # --- миграция для реферальной системы ---
        for col in ("referrer_id INTEGER", "balance INTEGER DEFAULT 0", "ref_rewarded INTEGER DEFAULT 0"):
            try:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except Exception:
                pass
        try:
            await db.execute("ALTER TABLE reviews ADD COLUMN photo_id TEXT")
        except Exception:
            pass
        await db.execute("INSERT OR IGNORE INTO stats (id, completed_orders) VALUES (1, 19)")
        await db.execute("UPDATE stats SET completed_orders = 19 WHERE completed_orders < 19")
        try:
            await db.execute("ALTER TABLE payments ADD COLUMN key TEXT")
        except Exception:
            pass
        await db.commit()
    await init_keys_table()

async def save_user(user_id, username, first_name, ref_id=None):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("INSERT OR IGNORE INTO users (user_id, username, first_name) VALUES (?, ?, ?)",
                                  (user_id, username, first_name))
        # реферер привязывается только у нового пользователя и не может быть им самим
        if cursor.rowcount and ref_id and ref_id != user_id:
            async with db.execute("SELECT 1 FROM users WHERE user_id = ?", (ref_id,)) as c:
                if await c.fetchone():
                    await db.execute("UPDATE users SET referrer_id = ? WHERE user_id = ?", (ref_id, user_id))
        await db.commit()

# --- РЕФЕРАЛКА ---
async def get_balance(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            return (row[0] or 0) if row else 0

async def get_ref_stats(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*), COALESCE(SUM(ref_rewarded), 0) FROM users WHERE referrer_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0], row[1]

async def notify_referrer(referrer_id: int):
    try:
        await bot.send_message(referrer_id, f"🎉 <b>Покупка по вашей ссылке!</b>\n\n💰 На баланс начислено: <b>+{REF_REWARD} ₽</b>\n💼 Баланс: <b>{await get_balance(referrer_id)} ₽</b>")
    except Exception as e:
        print(f"Не удалось уведомить реферера {referrer_id}: {e}")

async def is_agreed(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT agreed FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            return row and row[0] == 1

async def set_agreed(user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET agreed = 1 WHERE user_id = ?", (user_id,))
        await db.commit()

async def get_orders_count():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT completed_orders FROM stats WHERE id = 1") as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

async def increment_orders():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE stats SET completed_orders = completed_orders + 1 WHERE id = 1")
        await db.commit()

async def has_review(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM reviews WHERE user_id = ?", (user_id,)) as cursor:
            return await cursor.fetchone() is not None

async def save_review(user_id, username, text, photo_id=None):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("INSERT INTO reviews (user_id, username, text, photo_id) VALUES (?, ?, ?, ?)",
                                  (user_id, username, text, photo_id))
        await db.commit()
        return cursor.lastrowid

async def set_review_status(review_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE reviews SET status = ? WHERE id = ?", (status, review_id))
        await db.commit()

async def get_review_text(review_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT text FROM reviews WHERE id = ?", (review_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None

async def get_review(review_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT text, photo_id, status FROM reviews WHERE id = ?", (review_id,)) as cursor:
            return await cursor.fetchone()

async def has_purchased(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT 1 FROM purchases WHERE user_id = ? LIMIT 1", (user_id,)) as cursor:
            return await cursor.fetchone() is not None

async def save_purchase(user_id: int, version: str = "1.0"):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO purchases (user_id, product_version) VALUES (?, ?)", (user_id, version))
        await db.commit()

async def save_payment(user_id, payment_id):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO payments (user_id, payment_id, status) VALUES (?, ?, 'pending')",
                         (user_id, payment_id))
        await db.commit()

async def payment_is_pending(payment_id) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT status FROM payments WHERE payment_id = ?", (payment_id,)) as cursor:
            row = await cursor.fetchone()
            return bool(row) and row[0] == 'pending'

async def claim_payment(payment_id, user_id) -> bool:
    """Один раз фиксирует оплату: покупку, счётчик и награду рефереру - всё одной транзакцией."""
    referrer_id = None
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        cursor = await db.execute(
            "UPDATE payments SET status = 'paid' WHERE payment_id = ? AND user_id = ? AND status = 'pending'",
            (payment_id, user_id))
        if not cursor.rowcount:
            await db.rollback()
            return False
        await db.execute("INSERT INTO purchases (user_id, product_version) VALUES (?, ?)", (user_id, "1.0"))
        await db.execute("UPDATE stats SET completed_orders = completed_orders + 1 WHERE id = 1")
        async with db.execute("SELECT referrer_id FROM users WHERE user_id = ?", (user_id,)) as c:
            row = await c.fetchone()
        if row and row[0]:
            referrer_id = row[0]
            await db.execute("UPDATE users SET ref_rewarded = 1 WHERE user_id = ?", (user_id,))
            await db.execute("UPDATE users SET balance = COALESCE(balance, 0) + ? WHERE user_id = ?", (REF_REWARD, referrer_id))
        await db.commit()
    if referrer_id:
        await notify_referrer(referrer_id)
    return True

async def get_payment_status(payment_id, user_id):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT status FROM payments WHERE payment_id = ? AND user_id = ?", (payment_id, user_id)) as c:
            row = await c.fetchone()
            return row[0] if row else None

async def set_payment_status(payment_id, status):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE payments SET status = ? WHERE payment_id = ?", (status, payment_id))
        await db.commit()

_delivery_locks = {}

class ChatDest:
    """Отправка в чат пользователя, когда нет исходного сообщения."""
    def __init__(self, user_id): self.user_id = user_id
    async def answer(self, *a, **kw): return await bot.send_message(self.user_id, *a, **kw)
    async def answer_document(self, *a, **kw): return await bot.send_document(self.user_id, *a, **kw)
    async def answer_video(self, *a, **kw): return await bot.send_video(self.user_id, *a, **kw)
    async def answer_photo(self, *a, **kw): return await bot.send_photo(self.user_id, *a, **kw)

async def deliver(payment_id, user_id) -> str:
    """Выдаёт оплаченный товар. Если выдача сорвалась, можно повторить - ключ будет тот же."""
    async with _delivery_locks.setdefault(payment_id, asyncio.Lock()):
        status = await get_payment_status(payment_id, user_id)
        if status == "delivered":
            return "already"
        if status != "paid":
            return "not_paid"
        try:
            key = await issue_key_for_payment(user_id, payment_id)
            dest = ChatDest(user_id)
            await dest.answer("✅ <b>Оплата прошла!</b>\n\nСпасибо за покупку в <b>Scriptonit Shop</b>! Обязательно сохрани ключ и файлы.")
            if not await send_product_files(dest, user_id, key):
                return "failed"
        except Exception as e:
            print(f"Не удалось выдать товар по платежу {payment_id}: {e}")
            return "failed"
        await set_payment_status(payment_id, "delivered")
        return "ok"

# --- ВЫДАЧА КЛЮЧА И ФАЙЛОВ ---
async def send_product_files(message, user_id: int, key: str | None) -> bool:
    """Выдаёт ключ активации и ВСЕ файлы из папки files/ (любых типов), независимо от имени."""
    ok = bool(key)
    if key:
        await message.answer(
            f"🔑 <b>Твой ключ активации:</b>\n<code>{key}</code>\n\n"
            f"Вставь его в приложение при первом запуске. Ключ одноразовый и привязывается "
            f"к одному устройству — сохрани его, он больше нигде не повторится."
        )
    else:
        await message.answer("⚠️ Свободные ключи закончились. Напиши в поддержку — выдадим вручную.")
        await bot.send_message(ADMIN_ID, f"⚠️ Закончились свободные ключи активации! Покупатель: {user_id}")

    if os.path.isdir("files"):
        sent = False
        for name in sorted(os.listdir("files")):
            path = os.path.join("files", name)
            if not os.path.isfile(path):
                continue
            sent = True
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            try:
                if ext in ("mp4", "mov", "mkv"):
                    await message.answer_video(FSInputFile(path), caption=f"🎬 <b>{name}</b>")
                elif ext in ("jpg", "jpeg", "png", "webp"):
                    await message.answer_photo(FSInputFile(path), caption=name)
                else:
                    await message.answer_document(FSInputFile(path), caption=f"📦 <b>{name}</b>")
            except Exception as e:
                ok = False
                print(f"Не удалось отправить файл {path}: {e}")
        if not sent:
            ok = False
            await message.answer("⚠️ В папке files/ нет файлов для выдачи.")
    else:
        ok = False
        await message.answer("⚠️ Папка files/ не найдена.")

    if user_id != ADMIN_ID and not await has_review(user_id):
        await message.answer(
            "💬 <b>Как тебе покупка?</b>\n\nОставь отзыв — это займёт минуту и очень поможет нам! ⭐",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✍️ Написать отзыв", callback_data="leave_review")]
            ])
        )
    return ok

# --- КЛАВИАТУРЫ ---
def agreement_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Принимаю условия", callback_data="accept_offer")],
        [InlineKeyboardButton(text="📄 Оферта", url=OFFER_URL)],
        [InlineKeyboardButton(text="📄 Правила", url=PRIVACY_URL)],
    ])

def main_menu(show_review: bool = False):
    review_row = [[InlineKeyboardButton(text="✍️ Оставить отзыв", callback_data="leave_review")]] if show_review else []
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Купить скрипт", callback_data="buy_menu")],
        [InlineKeyboardButton(text="📊 Информация", callback_data="info")],
        [InlineKeyboardButton(text="❓ FAQ", callback_data="faq")],
        [InlineKeyboardButton(text="⭐ Отзывы", url=REVIEWS_CHANNEL_URL)],
        *review_row,
        [InlineKeyboardButton(text="💰 Заработок", callback_data="earn")],
        [InlineKeyboardButton(text="📢 Наш канал", url=TG_CHANNEL_URL)],
        [InlineKeyboardButton(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT_USERNAME.replace('@', '')}")],
        [InlineKeyboardButton(text="📄 Правила", callback_data="rules")],
    ])

def back_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Назад", callback_data="back")]])

async def send_main_menu(message: Message, edit=False, user_id=None):
    text = "🏠 <b>Добро пожаловать в Scriptonit Shop</b>\n\nВыбери действие:"
    uid = user_id or message.from_user.id
    show_review = uid != ADMIN_ID and await has_purchased(uid) and not await has_review(uid)
    kb = main_menu(show_review)
    if os.path.exists(MAIN_IMAGE):
        if edit: await message.delete()
        await message.answer_photo(photo=FSInputFile(MAIN_IMAGE), caption=text, reply_markup=kb)
    else:
        if edit: await message.edit_text(text, reply_markup=kb)
        else: await message.answer(text, reply_markup=kb)

# --- /stats (только админ) ---
@dp.message(Command("stats"))
async def stats_cmd(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c:
            total = (await c.fetchone())[0]
        async with db.execute("SELECT COUNT(DISTINCT user_id) FROM purchases") as c:
            paid = (await c.fetchone())[0]
    await message.answer(f"📊 <b>Статистика</b>\n\n👥 Запустили бота: <b>{total}</b>\n💰 Оплатили: <b>{paid}</b>")

# --- /baza (только админ) ---
def copy_db(target: str):
    """Делает целую копию базы, даже если бот в этот момент в неё пишет."""
    src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

@dp.message(Command("baza"))
async def baza_cmd(message: Message):
    # чужим не отвечаем; копия всегда уходит только в личку админу
    if message.from_user.id != ADMIN_ID:
        return
    try:
        with tempfile.TemporaryDirectory() as tmp:
            name = f"shop_{datetime.utcnow() + timedelta(hours=3):%Y-%m-%d_%H-%M}.db"
            path = os.path.join(tmp, name)
            await asyncio.to_thread(copy_db, path)
            await bot.send_document(ADMIN_ID, FSInputFile(path),
                                    caption="🗄 Копия базы. Никому не пересылай: в ней ключи и данные покупателей.")
    except Exception as e:
        print(f"Не удалось отправить базу: {e}")
        await bot.send_message(ADMIN_ID, "❌ Не удалось отправить базу, подробности в логе.")

# --- КЛЮЧИ (только админ) ---
@dp.message(Command("keys"))
async def keys_cmd(message: Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer("Напиши так: <code>/keys 123456789</code> (id покупателя)")
        return
    rows = await user_keys(int(arg))
    if not rows:
        await bot.send_message(ADMIN_ID, "У этого пользователя нет ключей.")
        return
    lines = "\n".join(f"<code>{k}</code> - {s}" for k, s in rows[-50:])
    await bot.send_message(ADMIN_ID, f"Ключи пользователя {arg}:\n{lines}")

@dp.message(Command("delkey"))
async def delkey_cmd(message: Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return
    key = (command.args or "").strip().upper()
    if not key:
        await message.answer("Напиши так: <code>/delkey SCRPT-XXXX-XXXX-XXXX</code>")
        return
    if await revoke_key(key):
        await message.answer("✅ Ключ отключён: активировать его больше нельзя.")
    else:
        await message.answer("Ключ не найден или уже отключён.")

# --- ХЕНДЛЕРЫ ---
@dp.message(CommandStart())
async def start(message: Message, state: FSMContext, command: CommandObject):
    await init_db()
    ref_id = None
    if command.args and command.args.startswith("ref_") and command.args[4:].isdigit():
        ref_id = int(command.args[4:])
    await save_user(message.from_user.id, message.from_user.username or "", message.from_user.first_name or "", ref_id)
    if await is_agreed(message.from_user.id):
        await send_main_menu(message)
    else:
        await state.set_state(AgreementState.waiting_accept)
        await message.answer("👋 <b>Приветствуем в Scriptonit Shop!</b>\n\nПрими условия:", reply_markup=agreement_kb())

@dp.callback_query(F.data == "accept_offer")
async def accept_offer(call: CallbackQuery, state: FSMContext):
    await set_agreed(call.from_user.id)
    await state.clear()
    await call.message.delete()
    await send_main_menu(call.message, user_id=call.from_user.id)
    await call.answer("Условия приняты")

@dp.callback_query(F.data == "info")
async def info(call: CallbackQuery):
    count = await get_orders_count()
    text = (
        f"📊 <b>Scriptonit Shop — Информация</b>\n\n"
        f"✅ Выполненных заказов: <b>{count}</b>\n"
        f"💰 Цена: <b>{PRODUCT_PRICE} ₽</b>\n\n"
        f"ℹ️ <b>Важно знать:</b>\n"
        f"• Скрипт автоматизирует нажатия на рынке.\n"
        f"• Мы не несём ответственности за бан вашего аккаунта — это редкий случай, но он возможен.\n"
        f"• Рекомендуем после получения скина сразу передавать его на другой аккаунт — так вы не потеряете ничего.\n"
        f"• Использование скрипта — на ваше усмотрение."
    )
    await call.message.delete()
    if os.path.exists(INFO_IMAGE):
        await call.message.answer_photo(photo=FSInputFile(INFO_IMAGE), caption=text, reply_markup=back_kb())
    else:
        await call.message.answer(text, reply_markup=back_kb())
    await call.answer()

@dp.callback_query(F.data == "faq")
async def faq(call: CallbackQuery):
    text = (
        "❓ <b>Scriptonit Shop — FAQ</b>\n\n"
        "<b>1. Как работает скрипт?</b>\n"
        "Он автоматически нажимает кнопки на рынке, чтобы поймать скин за 0.03. Это не чит, он не лезет в память игры.\n\n"
        "<b>2. Меня забанят?</b>\n"
        "Шанс маленький, но не нулевой. Мы не несём ответственности за бан, но рекомендуем ловить на одном аккаунте и сразу переводить скины на другой — так вы не потеряете ничего.\n\n"
        "<b>3. Как получить товар?</b>\n"
        "После оплаты бот выдаст скрипт и инструкцию автоматически."
    )
    await call.message.delete()
    await call.message.answer(text, reply_markup=back_kb())
    await call.answer()

@dp.callback_query(F.data == "rules")
async def rules(call: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📄 Оферта", url=OFFER_URL)],
                                               [InlineKeyboardButton(text="📄 Политика", url=PRIVACY_URL)],
                                               [InlineKeyboardButton(text="🔙 Назад", callback_data="back")]])
    await call.message.delete()
    await call.message.answer("📄 <b>Правила</b>", reply_markup=kb)
    await call.answer()

# --- ЗАРАБОТОК ---
@dp.callback_query(F.data == "earn")
async def earn(call: CallbackQuery):
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{call.from_user.id}"
    balance = await get_balance(call.from_user.id)
    invited, bought = await get_ref_stats(call.from_user.id)
    text = (
        f"💰 <b>Заработок</b>\n\n"
        f"Хочешь заработать? Размести свою личную ссылку и получай <b>{REF_REWARD} ₽</b> за каждую покупку по ней! 🤑\n\n"
        f"1️⃣ Скопируй ссылку ниже\n"
        f"2️⃣ Опубликуй её, например в своём канале или под своим видео, и честно укажи, что это партнёрская ссылка\n"
        f"3️⃣ Получай деньги на баланс после каждой покупки\n\n"
        f"💼 Твой баланс: <b>{balance} ₽</b>\n"
        f"👥 Перешли по ссылке: <b>{invited}</b>\n"
        f"🛍 Из них купили: <b>{bought}</b>\n\n"
        f"🔗 <b>Твоя личная ссылка</b> (нажми, чтобы скопировать):\n<code>{link}</code>\n\n"
        f"💸 Вывод средств — от <b>{MIN_WITHDRAW} ₽</b>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Вывести средства", callback_data="withdraw")],
        [InlineKeyboardButton(text="🔙 Назад", callback_data="back")],
    ])
    await call.message.delete()
    await call.message.answer(text, reply_markup=kb)
    await call.answer()

@dp.callback_query(F.data == "withdraw")
async def withdraw(call: CallbackQuery, state: FSMContext):
    balance = await get_balance(call.from_user.id)
    if balance < MIN_WITHDRAW:
        await call.answer(f"😔 У вас меньше {MIN_WITHDRAW} ₽ на балансе\n\n💼 Сейчас: {balance} ₽", show_alert=True)
        return
    await call.message.delete()
    await call.message.answer(
        f"💳 <b>Вывод средств</b>\n\n"
        f"💼 К выводу: <b>{balance} ₽</b>\n\n"
        f"Введите номер карты, на которую выплатить деньги, и мы оформим заявку 👇",
        reply_markup=back_kb()
    )
    await state.set_state(WithdrawState.waiting_card)
    await call.answer()

@dp.message(WithdrawState.waiting_card)
async def process_withdraw(message: Message, state: FSMContext):
    card = re.sub(r"\D", "", message.text or "")
    if not 16 <= len(card) <= 19:
        await message.answer("❌ Неверный номер карты. Введите от 16 до 19 цифр.", reply_markup=back_kb())
        return
    user_id = message.from_user.id
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        # блокируем базу до commit, чтобы два сообщения не создали две заявки
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)) as c:
            row = await c.fetchone()
        amount = (row[0] or 0) if row else 0
        if amount < MIN_WITHDRAW:
            await db.rollback()
            await state.clear()
            await message.answer(f"😔 У вас меньше {MIN_WITHDRAW} ₽ на балансе", reply_markup=main_menu())
            return
        await db.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (amount, user_id))
        cursor = await db.execute("INSERT INTO withdrawals (user_id, amount, card) VALUES (?, ?, ?)", (user_id, amount, card))
        w_id = cursor.lastrowid
        await db.commit()
    await state.clear()
    admin_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить выплату", callback_data=f"wd_ok_{w_id}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wd_no_{w_id}")],
    ])
    await bot.send_message(
        ADMIN_ID,
        f"💸 <b>Заявка на вывод #{w_id}</b>\n\n👤 @{message.from_user.username or 'без_ника'}\n🆔 <code>{user_id}</code>\n"
        f"💰 Сумма: <b>{amount} ₽</b>\n💳 Карта: <code>{card}</code>",
        reply_markup=admin_kb
    )
    await message.answer(
        f"✅ <b>Заявка на вывод оставлена!</b>\n\n💰 Сумма: <b>{amount} ₽</b>\n⏳ Ожидайте подтверждения выплаты.",
        reply_markup=main_menu()
    )

@dp.callback_query(F.data.startswith("wd_ok_"))
async def withdraw_confirm(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID: await call.answer("Нет доступа", show_alert=True); return
    w_id = int(call.data.split("_")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("UPDATE withdrawals SET status = 'paid', card = '' WHERE id = ? AND status = 'pending'", (w_id,))
        await db.commit()
        if not cursor.rowcount:
            await call.answer("Заявка уже обработана", show_alert=True); return
        async with db.execute("SELECT user_id FROM withdrawals WHERE id = ?", (w_id,)) as c:
            user_id = (await c.fetchone())[0]
    try:
        await bot.send_message(user_id, "🎉 <b>Ваши средства успешно выведены!</b>\n\n💳 Деньги придут в течение 24 часов. Спасибо, что с нами! 💚")
    except Exception as e:
        print(f"Не удалось уведомить {user_id}: {e}")
    await call.message.edit_text(call.message.text + "\n\n✅ Выплата подтверждена")
    await call.answer("Выплата подтверждена")

@dp.callback_query(F.data.startswith("wd_no_"))
async def withdraw_reject(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID: await call.answer("Нет доступа", show_alert=True); return
    w_id = int(call.data.split("_")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("UPDATE withdrawals SET status = 'rejected', card = '' WHERE id = ? AND status = 'pending'", (w_id,))
        if not cursor.rowcount:
            await call.answer("Заявка уже обработана", show_alert=True); return
        async with db.execute("SELECT user_id, amount FROM withdrawals WHERE id = ?", (w_id,)) as c:
            user_id, amount = await c.fetchone()
        await db.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        await db.commit()
    try:
        await bot.send_message(user_id, f"❌ <b>Заявка на вывод отклонена.</b>\n\n💰 {amount} ₽ возвращены на баланс. Если есть вопросы — напишите в поддержку.")
    except Exception as e:
        print(f"Не удалось уведомить {user_id}: {e}")
    await call.message.edit_text(call.message.text + "\n\n❌ Отклонено, деньги возвращены на баланс")
    await call.answer("Отклонено")

@dp.callback_query(F.data.startswith("reviews"))
async def reviews(call: CallbackQuery):
    page = int(call.data.split("_")[-1]) if "_page_" in call.data else 0
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM reviews WHERE status = 'approved'") as cursor:
            total = (await cursor.fetchone())[0]
        async with db.execute("SELECT text, created_at FROM reviews WHERE status = 'approved' ORDER BY id DESC LIMIT 10 OFFSET ?", (page*10,)) as cursor:
            rows = await cursor.fetchall()
    text = "⭐ <b>Scriptonit Shop — Отзывы</b>\n\n"
    if not rows: text += "Пока нет отзывов. Стань первым!"
    else:
        for r_text, c_at in rows:
            try:
                dt = datetime.strptime(c_at.split(".")[0], "%Y-%m-%d %H:%M:%S") + timedelta(hours=3)
                fmt = dt.strftime("%d.%m.%Y %H:%M")
            except: fmt = c_at
            text += f"👤 Покупатель\n📅 {fmt} (МСК)\n💬 {html_escape(r_text[:300])}\n\n"
    buttons = [[InlineKeyboardButton(text="✍️ Оставить отзыв", callback_data="leave_review")]]
    if page*10+10 < total: buttons.append([InlineKeyboardButton(text="➡️ Следующие 10", callback_data=f"reviews_page_{page+1}")])
    if page > 0: buttons.append([InlineKeyboardButton(text="⬅️ Предыдущие 10", callback_data=f"reviews_page_{page-1}")])
    buttons.append([InlineKeyboardButton(text="🔙 Назад", callback_data="back")])
    await call.message.delete()
    await call.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()

@dp.callback_query(F.data == "leave_review")
async def leave_review(call: CallbackQuery, state: FSMContext):
    if not await has_purchased(call.from_user.id):
        await call.answer("🛒 Оставить отзыв можно после покупки", show_alert=True)
        return
    if await has_review(call.from_user.id):
        await call.message.delete()
        await call.message.answer("❌ Ты уже оставлял отзыв. Один человек — один отзыв.", reply_markup=back_kb())
        await call.answer()
        return
    await call.message.delete()
    await call.message.answer("✍️ Напиши свой отзыв одним сообщением. Можно с фото 📸 (фото и текст можно отправить вместе или по очереди). Он уйдёт на проверку администратору Scriptonit Shop.", reply_markup=back_kb())
    await state.set_state(ReviewState.waiting_for_text)
    await call.answer()

@dp.message(ReviewState.waiting_for_text)
async def process_review(message: Message, state: FSMContext):
    photo_id = message.photo[-1].file_id if message.photo else None
    text = (message.text or message.caption or "").strip()
    if photo_id and not text:
        # фото без подписи — запоминаем и ждём текст отдельным сообщением
        await state.update_data(photo=photo_id)
        await message.answer("📸 Фото получено! Теперь напиши текст отзыва одним сообщением.", reply_markup=back_kb())
        return
    if not text:
        await message.answer("Пришли текст отзыва — можно вместе с фото 📸", reply_markup=back_kb())
        return
    if not photo_id:
        photo_id = (await state.get_data()).get("photo")
    if len(text) < 3:
        await message.answer("Слишком короткий отзыв. Напиши хотя бы пару слов.")
        return
    limit = 800 if photo_id else 3000  # подпись к фото в Telegram — не больше 1024 символов
    if len(html_escape(text)) > limit:
        await message.answer(f"Слишком длинный отзыв. Сократи его до {limit} символов.")
        return
    if await has_review(message.from_user.id):
        await state.clear()
        await message.answer("❌ Ты уже оставлял отзыв.", reply_markup=main_menu())
        return
    r_id = await save_review(message.from_user.id, message.from_user.username or "", text, photo_id)
    await state.clear()
    admin_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📢 Скинуть в канал", callback_data=f"approve_{r_id}")],
                                                     [InlineKeyboardButton(text="🚫 Не скидывать", callback_data=f"reject_{r_id}")]])
    admin_text = f"📝 <b>Новый отзыв</b>\n\n👤 @{message.from_user.username or 'без_ника'}\n🆔 <code>{message.from_user.id}</code>\n\n{html_escape(text)}"
    if photo_id:
        await bot.send_photo(ADMIN_ID, photo_id, caption=admin_text, reply_markup=admin_kb)
    else:
        await bot.send_message(ADMIN_ID, admin_text, reply_markup=admin_kb)
    await message.answer("✅ Спасибо! Отзыв отправлен на проверку.", reply_markup=main_menu())

async def _mark_review_message(call: CallbackQuery, extra: str):
    body = call.message.html_text + extra
    try:
        if call.message.photo:
            await call.message.edit_caption(caption=body)
        else:
            await call.message.edit_text(body)
    except Exception as e:
        print(f"Не удалось обновить сообщение с отзывом: {e}")

@dp.callback_query(F.data.startswith("approve_"))
async def approve_review(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID: await call.answer("Нет доступа", show_alert=True); return
    r_id = int(call.data.split("_")[1])
    review = await get_review(r_id)
    if not review:
        await call.answer("Отзыв не найден", show_alert=True); return
    text, photo_id, status = review
    if status != "pending":
        await call.answer("Этот отзыв уже обработан", show_alert=True); return
    caption = f"⭐ <b>Новый отзыв</b>\n\n💬 {html_escape(text)}\n\n👤 Покупатель Scriptonit"
    try:
        if photo_id:
            await bot.send_photo(REVIEWS_CHANNEL, photo_id, caption=caption)
        else:
            await bot.send_message(REVIEWS_CHANNEL, caption)
    except Exception as e:
        await call.answer(f"Не удалось отправить в канал: {e}", show_alert=True)
        return
    await set_review_status(r_id, "approved")
    await _mark_review_message(call, "\n\n📢 Отправлено в канал")
    await call.answer("Отправлено в канал")

@dp.callback_query(F.data.startswith("reject_"))
async def reject_review(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID: await call.answer("Нет доступа", show_alert=True); return
    r_id = int(call.data.split("_")[1])
    review = await get_review(r_id)
    if review and review[2] != "pending":
        await call.answer("Этот отзыв уже обработан", show_alert=True); return
    await set_review_status(r_id, "rejected")
    await _mark_review_message(call, "\n\n🚫 В канал не отправлено")
    await call.answer("Не отправлено")

@dp.callback_query(F.data == "buy_menu")
async def buy_menu(call: CallbackQuery):
    user_id = call.from_user.id
    text = (
        f"🛒 <b>Scriptonit Shop — Покупка скрипта</b>\n\n"
        f"💰 Цена: <b>{PRODUCT_PRICE} ₽</b>\n\n"
        f"ℹ️ <b>Что важно знать:</b>\n"
        f"• Скрипт автоматизирует нажатия, это не чит.\n"
        f"• Бан возможен, но шанс маленький.\n"
        f"• После получения скина желательно сразу передать его на другой аккаунт — так вы не потеряете ничего.\n"
        f"• Мы не несём ответственности за бан вашего аккаунта.\n\n"
        f"Если всё устраивает — нажми «Оплатить»."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="💳 Оплатить", callback_data="pay_start")],
                                               [InlineKeyboardButton(text="🔙 Назад", callback_data="back")]])
    await call.message.delete()
    if os.path.exists(BUY_IMAGE):
        await call.message.answer_photo(photo=FSInputFile(BUY_IMAGE), caption=text, reply_markup=kb)
    else:
        await call.message.answer(text, reply_markup=kb)
    await call.answer()

# --- ОПЛАТА (С ФОНОВОЙ ПРОВЕРКОЙ) ---
@dp.callback_query(F.data == "pay_start")
async def pay_start(call: CallbackQuery):
    user_id = call.from_user.id
    
    # владелец бота получает ключ и файлы бесплатно, без оплаты — каждый раз
    if user_id == ADMIN_ID:
        await call.message.delete()
        await call.message.answer("👑 <b>Режим владельца</b>\n\nОплата пропущена — держи новый ключ и файлы 🎁")
        await send_product_files(call.message, user_id, await issue_key_for_user(user_id))
        await call.answer()
        return

    try:
        payment = await asyncio.to_thread(
            rolly_client.payments.create,
            amount=str(PRODUCT_PRICE),
            order_id=f"order_{user_id}_{int(asyncio.get_event_loop().time())}",
            payment_method="sbp",
            description="Скрипт для ловли скинов",
            customer_id=str(user_id)
        )
        pay_url = payment.get('pay_url')
        payment_id = payment.get('payment_id')

        await save_payment(user_id, payment_id)

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=pay_url)],
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data=f"check_{payment_id}")],
            [InlineKeyboardButton(text="🔙 Назад", callback_data="back")],
        ])
        await call.message.delete()
        await call.message.answer(
            f"💳 <b>Оплата</b>\n\nСумма: <b>{PRODUCT_PRICE} ₽</b>\n\n"
            f"После оплаты бот выдаст файлы автоматически (в течение 5-10 секунд) или нажми «Я оплатил».",
            reply_markup=kb
        )

        asyncio.create_task(check_payment_background(bot, user_id, payment_id))

    except Exception as e:
        print(f"Ошибка RollyPay: {e}")
        await call.message.delete()
        await call.message.answer("❌ Не удалось создать платёж. Попробуй позже или напиши в поддержку.", reply_markup=back_kb())
    await call.answer()

# --- ФОНОВАЯ ПРОВЕРКА ОПЛАТЫ ---
async def is_paid(payment_id) -> bool:
    payment = await asyncio.to_thread(rolly_client.payments.get, payment_id)
    return payment.get('status') in ['succeeded', 'paid']

async def check_payment_background(bot: Bot, user_id: int, payment_id: str):
    for _ in range(180):
        await asyncio.sleep(5)
        if not await payment_is_pending(payment_id):
            return  # уже обработан кнопкой «Я оплатил»
        try:
            if await is_paid(payment_id):
                if await claim_payment(payment_id, user_id):
                    await deliver(payment_id, user_id)
                return
        except Exception as e:
            print(f"Ошибка фоновой проверки {payment_id}: {e}")

# --- РУЧНАЯ ПРОВЕРКА ---
@dp.callback_query(F.data.startswith("check_"))
async def check_payment(call: CallbackQuery):
    payment_id, user_id = call.data[len("check_"):], call.from_user.id
    try:
        status = await get_payment_status(payment_id, user_id)
        if status is None:
            await call.answer("Платёж не найден. Напиши в поддержку.", show_alert=True)
            return
        if status == "pending":
            if not await is_paid(payment_id):
                await call.answer("❌ Оплата пока не видна. Если деньги списались, подожди 1-2 минуты и нажми ещё раз.", show_alert=True)
                return
            await claim_payment(payment_id, user_id)
        result = await deliver(payment_id, user_id)
        texts = {"ok": "Товар выдан", "already": "Этот платёж уже обработан - товар выдан",
                 "failed": "Не получилось выдать товар. Нажми ещё раз позже или напиши в поддержку."}
        await call.answer(texts.get(result, "Напиши в поддержку"), show_alert=result != "ok")
    except Exception as e:
        print(f"Ошибка проверки {payment_id}: {e}")
        await call.answer("❌ Не удалось проверить оплату. Попробуй позже.", show_alert=True)

_tasks = set()

async def resume_payments():
    """После перезапуска продолжает проверку и выдачу незавершённых платежей."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT payment_id, user_id, status FROM payments "
                              "WHERE status IN ('pending', 'paid') AND created_at > datetime('now', '-1 day')") as c:
            rows = await c.fetchall()
    for payment_id, user_id, status in rows:
        job = check_payment_background(bot, user_id, payment_id) if status == "pending" else deliver(payment_id, user_id)
        task = asyncio.create_task(job)
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)

@dp.callback_query(F.data == "back")
async def back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.delete()
    await send_main_menu(call.message, user_id=call.from_user.id)
    await call.answer()

async def start_license_server():
    """Сервер ключей на порту из настроек хостинга (переменная PORT)."""
    from aiohttp import web
    import license_server
    runner = web.AppRunner(license_server.build_app())
    await runner.setup()
    port = int(os.environ.get("PORT", 8787))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f"Сервер ключей слушает порт {port}", flush=True)

async def main():
    await init_db()
    if await free_keys_left() < 100:
        await generate_keys(1000)
    print(f"База: {DB_PATH} | свободных ключей: {await free_keys_left()}", flush=True)
    await start_license_server()
    await resume_payments()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
