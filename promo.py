import random
import re
import string
import logging

from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any

import aiosqlite

from models import compute_extension


logger = logging.getLogger("promo")

ALPHABET = string.ascii_uppercase + string.digits

VALID_SUB_TYPES = {"market", "upgrades", "both"}


def generate_promo_code(length: int = 8) -> str:
    return "PROMO-" + "".join(
        random.choices(ALPHABET, k=length)
    )


def _duration_to_extend_str(raw_duration: str) -> str:
    if not raw_duration:
        return "1d"

    duration = str(raw_duration).strip().lower()

    if duration == "forever":
        return "forever"

    if not re.fullmatch(r"\d+[mhd]", duration):
        raise ValueError(f"Некорректная длительность: {duration}")

    if int(duration[:-1]) <= 0:
        raise ValueError("Длительность должна быть больше нуля")

    return duration


def _parse_expiration(value: Any) -> Optional[datetime]:
    if not value:
        return None

    result = datetime.fromisoformat(
        str(value).strip().replace("Z", "+00:00")
    )

    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)

    return result.astimezone(timezone.utc)


class PromoManager:

    def __init__(self, db_path: str):
        self.db_path = db_path

    async def init_table(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA busy_timeout=10000")

            await db.execute("""
                CREATE TABLE IF NOT EXISTS promo_codes (
                    code TEXT PRIMARY KEY,
                    sub_type TEXT NOT NULL,
                    duration TEXT NOT NULL,
                    max_uses INTEGER NOT NULL DEFAULT 1,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    expires_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    created_by INTEGER
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS promo_uses (
                    code TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (code, user_id)
                )
            """)

            await db.commit()

    async def create_code(
        self,
        sub_type: str,
        duration: str,
        max_uses: int = 1,
        expires_hours: Optional[int] = 72,
        created_by: Optional[int] = None,
        code: Optional[str] = None,
    ) -> str:

        await self.init_table()

        sub_type = str(sub_type).strip().lower()
        duration = _duration_to_extend_str(duration)

        if sub_type not in VALID_SUB_TYPES:
            raise ValueError("Недопустимый тип подписки")

        if max_uses < 1:
            raise ValueError("Количество активаций должно быть больше нуля")

        if expires_hours is not None and expires_hours < 0:
            raise ValueError("Некорректный срок действия")

        expires_at = None

        if expires_hours and expires_hours > 0:
            expires_at = (
                datetime.now(timezone.utc)
                + timedelta(hours=expires_hours)
            ).isoformat()

        if code:
            code = code.strip().upper()
        else:
            code = generate_promo_code()

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA busy_timeout=10000")

            await db.execute("""
                INSERT INTO promo_codes (
                    code, sub_type, duration,
                    max_uses, used_count,
                    expires_at, created_by
                )
                VALUES (?, ?, ?, ?, 0, ?, ?)
            """, (
                code,
                sub_type,
                duration,
                max_uses,
                expires_at,
                created_by,
            ))

            await db.commit()

        return code

    async def get_code(
        self,
        code: str
    ) -> Optional[Dict[str, Any]]:

        await self.init_table()

        code = code.strip().upper()

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA busy_timeout=10000")
            db.row_factory = aiosqlite.Row

            async with db.execute(
                "SELECT * FROM promo_codes WHERE code = ?",
                (code,)
            ) as cur:
                row = await cur.fetchone()

            return dict(row) if row else None

    async def list_codes(self, limit: int = 50) -> list:

        await self.init_table()

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA busy_timeout=10000")
            db.row_factory = aiosqlite.Row

            async with db.execute("""
                SELECT *
                FROM promo_codes
                ORDER BY created_at DESC
                LIMIT ?
            """, (limit,)) as cur:
                return [
                    dict(row)
                    for row in await cur.fetchall()
                ]

    async def redeem(
        self,
        code: str,
        user_id: int,
        db: Any
    ) -> tuple[bool, str]:

        await self.init_table()

        code = (code or "").strip().upper()

        if not code:
            return False, "❌ Вы не ввели промокод"

        # Убеждаемся, что пользователь существует.
        sub = await db.get_subscriber(user_id)

        if not sub:
            sub = await db.upsert_subscriber(user_id)

        # Начинаем транзакцию с блокировкой записи.
        async with aiosqlite.connect(self.db_path) as pdb:
            await pdb.execute("PRAGMA busy_timeout=10000")
            pdb.row_factory = aiosqlite.Row

            try:
                await pdb.execute("BEGIN IMMEDIATE")

                async with pdb.execute(
                    "SELECT * FROM promo_codes WHERE code = ?",
                    (code,)
                ) as cur:
                    promo = await cur.fetchone()

                if not promo:
                    await pdb.rollback()
                    return False, "❌ Промокод не найден"

                # Проверяем срок действия.
                try:
                    expires_at = _parse_expiration(
                        promo["expires_at"]
                    )

                    if expires_at and datetime.now(timezone.utc) >= expires_at:
                        await pdb.rollback()
                        return False, "⌛ Срок действия промокода истёк"

                except (ValueError, TypeError):
                    await pdb.rollback()
                    return False, "❌ Ошибка срока действия промокода. Обратитесь к администратору."

                # Проверяем тип подписки.
                sub_type = promo["sub_type"]

                if sub_type not in VALID_SUB_TYPES:
                    await pdb.rollback()
                    return False, "❌ Некорректный тип подписки. Обратитесь к администратору."

                # Проверяем длительность.
                try:
                    duration = _duration_to_extend_str(
                        promo["duration"]
                    )
                except ValueError:
                    await pdb.rollback()
                    return False, "❌ Некорректная длительность промокода."

                # Проверяем лимит.
                if promo["used_count"] >= promo["max_uses"]:
                    await pdb.rollback()
                    return False, "❌ Лимит использований исчерпан"

                # Проверяем повторное использование.
                async with pdb.execute("""
                    SELECT 1
                    FROM promo_uses
                    WHERE code = ? AND user_id = ?
                """, (code, user_id)) as cur:

                    already_used = await cur.fetchone()

                if already_used:
                    await pdb.rollback()
                    return False, "⚠️ Вы уже использовали этот промокод"

                # Получаем актуальные данные подписки.
                async with pdb.execute("""
                    SELECT market_until, upgrades_until, mode
                    FROM subscribers
                    WHERE chat_id = ?
                """, (user_id,)) as cur:

                    subscriber = await cur.fetchone()

                if not subscriber:
                    await pdb.rollback()
                    return False, "❌ Не удалось найти профиль пользователя"

                now = datetime.now(timezone.utc)

                market_until = subscriber["market_until"]
                upgrades_until = subscriber["upgrades_until"]
                mode = subscriber["mode"]

                # Начисляем подписку.
                if sub_type in ("market", "both"):
                    market_until = compute_extension(
                        market_until,
                        duration,
                        now
                    )

                if sub_type in ("upgrades", "both"):
                    upgrades_until = compute_extension(
                        upgrades_until,
                        duration,
                        now
                    )

                if sub_type == "both":
                    mode = "both"
                elif sub_type == "market" and mode not in ("market", "both"):
                    mode = "market"
                elif sub_type == "upgrades" and mode not in ("upgrades", "both"):
                    mode = "upgrades"

                # Обновляем подписку.
                await pdb.execute("""
                    UPDATE subscribers
                    SET market_until = ?,
                        upgrades_until = ?,
                        mode = ?,
                        active = 1
                    WHERE chat_id = ?
                """, (
                    market_until,
                    upgrades_until,
                    mode,
                    user_id,
                ))

                # Регистрируем использование.
                await pdb.execute("""
                    INSERT INTO promo_uses (code, user_id)
                    VALUES (?, ?)
                """, (code, user_id))

                # Увеличиваем счётчик.
                await pdb.execute("""
                    UPDATE promo_codes
                    SET used_count = used_count + 1
                    WHERE code = ?
                      AND used_count < max_uses
                """, (code,))

                await pdb.commit()

                logger.info(
                    "Промокод %s успешно активирован пользователем %s",
                    code,
                    user_id
                )

                return True, (
                    f"🎉 Промокод активирован!\n\n"
                    f"💎 Подписка: {sub_type}\n"
                    f"⏳ Продление: {duration}"
                )

            except aiosqlite.IntegrityError:
                await pdb.rollback()
                return False, "⚠️ Вы уже использовали этот промокод"

            except Exception:
                await pdb.rollback()

                logger.exception(
                    "Ошибка активации промокода %s пользователем %s",
                    code,
                    user_id
                )

                return False, (
                    "❌ Произошла ошибка при активации промокода. "
                    "Попробуйте ещё раз."
                )