"""
Модуль ключей активации Scriptonit Shop.
Хранится в той же базе, что и бот (shop.db), в отдельной таблице keys.

Жизненный цикл ключа:
  free    -> ещё не продан
  issued  -> выдан покупателю после оплаты, но ни разу не активирован в приложении
  active  -> активирован в приложении, привязан к конкретному device_id навсегда
"""
import secrets
import string
import aiosqlite

import os

# постоянная папка: на Bothost это /app/data (переменная DATA_DIR)
DATA_DIR = os.environ.get("DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "shop.db")
ALPHABET = string.ascii_uppercase + string.digits  # без похожих друг на друга символов ниже
ALPHABET = ALPHABET.translate({ord(c): None for c in "O0I1"})


def _make_key() -> str:
    part = lambda: "".join(secrets.choice(ALPHABET) for _ in range(4))
    return f"SCRPT-{part()}-{part()}-{part()}"


async def init_keys_table():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS keys (
            key TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'free',
            user_id INTEGER,
            device_id TEXT,
            issued_at TIMESTAMP,
            activated_at TIMESTAMP
        )""")
        await db.commit()


async def generate_keys(n: int) -> int:
    """Досыпает n новых уникальных ключей со статусом free. Возвращает, сколько реально добавлено."""
    added = 0
    async with aiosqlite.connect(DB_PATH) as db:
        while added < n:
            batch = [(_make_key(),) for _ in range(min(1000, n - added))]
            try:
                await db.executemany("INSERT OR IGNORE INTO keys (key) VALUES (?)", batch)
                await db.commit()
                added += len(batch)
            except Exception:
                await db.rollback()
                raise
    return added


async def free_keys_left() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM keys WHERE status='free'") as cur:
            return (await cur.fetchone())[0]


async def issue_key_for_user(user_id: int) -> str | None:
    """Берёт один свободный ключ и привязывает к покупателю. Один ключ не может достаться двоим."""
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        # блокируем запись в базу до commit: второй покупатель подождёт и возьмёт другой ключ
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT key FROM keys WHERE status='free' LIMIT 1") as cur:
            row = await cur.fetchone()
        if not row:
            await db.rollback()
            return None
        key = row[0]
        await db.execute(
            "UPDATE keys SET status='issued', user_id=?, issued_at=CURRENT_TIMESTAMP WHERE key=?",
            (user_id, key),
        )
        await db.commit()
        return key


async def issue_key_for_payment(user_id: int, payment_id: str) -> str | None:
    """Ключ для конкретного платежа. Повторный вызов вернёт тот же ключ."""
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT key FROM payments WHERE payment_id=?", (payment_id,)) as cur:
            row = await cur.fetchone()
        if row and row[0]:
            await db.rollback()
            return row[0]
        async with db.execute("SELECT key FROM keys WHERE status='free' LIMIT 1") as cur:
            free = await cur.fetchone()
        if not free:
            await db.rollback()
            return None
        await db.execute("UPDATE keys SET status='issued', user_id=?, issued_at=CURRENT_TIMESTAMP WHERE key=?",
                         (user_id, free[0]))
        await db.execute("UPDATE payments SET key=? WHERE payment_id=?", (free[0], payment_id))
        await db.commit()
        return free[0]


async def user_keys(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT key, status FROM keys WHERE user_id=?", (user_id,)) as cur:
            return await cur.fetchall()


async def revoke_key(key: str) -> bool:
    """Отключает выданный ключ. Запись остаётся в базе, чтобы была история."""
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        cur = await db.execute("UPDATE keys SET status='revoked' WHERE key=? AND status!='revoked'", (key,))
        await db.commit()
        return cur.rowcount > 0


async def key_info(key: str):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT key, status, user_id, device_id FROM keys WHERE key=?", (key,)
        ) as cur:
            return await cur.fetchone()


async def activate(key: str, device_id: str) -> tuple[bool, str]:
    """
    Активирует ключ на устройстве device_id.
    Первое устройство занимает ключ навсегда, остальные получают отказ.
    """
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        cursor = await db.execute(
            "UPDATE keys SET status='active', device_id=?, activated_at=CURRENT_TIMESTAMP "
            "WHERE key=? AND status='issued'",
            (device_id, key),
        )
        await db.commit()
        if cursor.rowcount == 1:
            return True, "Активировано"
    # ключ не был в статусе issued — выясняем почему
    row = await key_info(key)
    if row is None:
        return False, "Ключ не найден"
    _, status, _, bound_device = row
    if status == "free":
        return False, "Ключ ещё не оплачен"
    if status == "active":
        if bound_device == device_id:
            return True, "Уже активно на этом устройстве"
        return False, "Ключ уже использован на другом устройстве"
    if status == "revoked":
        return False, "Ключ отключён"
    return False, "Неизвестный статус ключа"


async def verify(key: str, device_id: str) -> bool:
    row = await key_info(key)
    if row is None:
        return False
    _, status, _, bound_device = row
    return status == "active" and bound_device == device_id
