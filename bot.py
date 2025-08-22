# C:\bots\openbudgetbot\user_bot\bot.py
# -*- coding: utf-8 -*-
"""
OpenBudget – Foydalanuvchi boti (aiogram v3)

Funktsiyalar:
- /start: ro‘yxatdan o‘tish, referral (start=ref_<id>)
- 🧾 Balans: joriy balansni ko‘rsatish
- 🗳 Ovoz berish: rasmiy botga deep-link + tasdiq yuborish oqimi
- 🎁 Do‘st taklif qilish: shaxsiy referral havola
- ℹ️ Yordam: tariflar (ovoz mukofoti, referral bonus) va ishlash tartibi
- Forward/screenshot matnidan loyiha ID ni topib, avtomatik mukofot yozish (agar mos kelsa)

Eslatma:
- Rasmiy OpenBudget bot API ochiq emas; foydalanuvchi forward qilgan xabar/screenshot matni tahlil qilinadi.
- DB fayli umumiy bo‘lishi mumkin: ..\openbudget_refbot.db (admin/owner botlari bilan bo‘lishish uchun qulay).

Python 3.10+  |  aiogram 3.7+
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, UTC
from typing import Optional, Tuple

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

# -------------------- CONFIG --------------------
# ⚠️ Bu yerga user bot tokeningizni qo'ying (to'g'ridan-to'g'ri yozish yoki os.getenv bilan)
BOT_TOKEN = "8499380793:AAGt1_NOTuHMGq7C5WS-r9x-8Jg6tsPHaY0"

# Umumiy DB yo'li (admin/owner bilan bir xil fayl bo'lsa yaxshi)
DB_PATH = os.getenv("DB_PATH", r"..\openbudget_refbot.db")

# Faqat shu loyiha ID uchun qat'iy tekshiruv (ovoz shu ID ga bo'lishi shart)
STRICT_PROJECT_ID = os.getenv("STRICT_PROJECT_ID", "052404588011")

logging.basicConfig(level=logging.INFO)

# -------------------- STORAGE --------------------
SCHEMA_SQL = r"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER UNIQUE NOT NULL,
    referrer_id INTEGER REFERENCES users(tg_id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS balances (
    user_id INTEGER UNIQUE REFERENCES users(tg_id) ON DELETE CASCADE,
    balance INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    vote_reward INTEGER NOT NULL DEFAULT 45000,
    referral_bonus INTEGER NOT NULL DEFAULT 20000,
    project_id TEXT NOT NULL DEFAULT '052404588011'
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    amount INTEGER NOT NULL,
    kind TEXT NOT NULL, -- 'vote', 'ref_bonus'
    meta TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proofs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    status TEXT NOT NULL, -- 'pending','approved' (auto), 'rejected' (admin/owner orqali)
    proof_chat_id INTEGER,
    proof_message_id INTEGER,
    text TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS referrals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    referrer_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    referred_id INTEGER NOT NULL REFERENCES users(tg_id) ON DELETE CASCADE,
    bonus_awarded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(referrer_id, referred_id)
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(db()) as conn:
        conn.executescript(SCHEMA_SQL)
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM settings WHERE id=1")
        if not cur.fetchone():
            cur.execute("INSERT INTO settings(id) VALUES (1)")
        conn.commit()


# -------------------- HELPERS --------------------
MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🧾 Balans"), KeyboardButton(text="🗳 Ovoz berish")],
        [KeyboardButton(text="🎁 Do'st taklif qilish"), KeyboardButton(text="ℹ️ Yordam")],
    ],
    resize_keyboard=True,
)

STRICT_ID_RE = re.compile(r"\b" + re.escape(STRICT_PROJECT_ID) + r"\b")


def get_settings() -> Tuple[int, int, str]:
    with closing(db()) as conn:
        row = conn.execute("SELECT vote_reward, referral_bonus, project_id FROM settings WHERE id=1").fetchone()
        return int(row[0]), int(row[1]), str(row[2])


def upsert_user(tg_id: int, referrer_id: Optional[int] = None):
    with closing(db()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT tg_id FROM users WHERE tg_id=?", (tg_id,))
        if cur.fetchone() is None:
            cur.execute(
                "INSERT INTO users(tg_id, referrer_id, created_at) VALUES (?,?,?)",
                (tg_id, referrer_id if referrer_id and referrer_id != tg_id else None, now()),
            )
            cur.execute(
                "INSERT INTO balances(user_id, balance, updated_at) VALUES (?,?,?)",
                (tg_id, 0, now()),
            )
            if referrer_id and referrer_id != tg_id:
                try:
                    cur.execute(
                        "INSERT INTO referrals(referrer_id, referred_id, bonus_awarded, created_at) VALUES (?,?,0,?)",
                        (referrer_id, tg_id, now()),
                    )
                except sqlite3.IntegrityError:
                    pass
        conn.commit()


def get_balance(tg_id: int) -> int:
    with closing(db()) as conn:
        row = conn.execute("SELECT balance FROM balances WHERE user_id=?", (tg_id,)).fetchone()
        return int(row[0]) if row else 0


def add_balance(tg_id: int, amount: int, kind: str, meta: Optional[dict] = None):
    with closing(db()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT balance FROM balances WHERE user_id=?", (tg_id,))
        if not cur.fetchone():
            cur.execute("INSERT INTO balances(user_id, balance, updated_at) VALUES (?,?,?)", (tg_id, 0, now()))
        cur.execute("UPDATE balances SET balance=balance+?, updated_at=? WHERE user_id=?", (amount, now(), tg_id))
        cur.execute(
            "INSERT INTO transactions(user_id, amount, kind, meta, created_at) VALUES (?,?,?,?,?)",
            (tg_id, amount, kind, json.dumps(meta or {}), now()),
        )
        conn.commit()


def ensure_vote_once(tg_id: int) -> bool:
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT 1 FROM transactions WHERE user_id=? AND kind='vote' LIMIT 1",
            (tg_id,),
        ).fetchone()
        return row is None


def mark_referral_bonus_if_needed(referred_id: int):
    # Birinchi marta ovoz mukofoti yozilgach, referrera bonus berish
    with closing(db()) as conn:
        cur = conn.cursor()
        ref = cur.execute(
            "SELECT referrer_id, bonus_awarded FROM referrals WHERE referred_id=?",
            (referred_id,),
        ).fetchone()
        if not ref:
            return
        referrer_id, bonus_awarded = int(ref[0]), int(ref[1])
        if bonus_awarded:
            return
        _, ref_bonus, _ = get_settings()
        add_balance(referrer_id, ref_bonus, "ref_bonus", {"from": referred_id})
        cur.execute(
            "UPDATE referrals SET bonus_awarded=1 WHERE referrer_id=? AND referred_id=?",
            (referrer_id, referred_id),
        )
        conn.commit()


def parse_confirmation_strict(text: str) -> bool:
    """Matndan qat'iy loyiha ID va tasdiq kalit so'zlarini qidiradi."""
    if not text:
        return False
    t = text.lower()
    # ID aniq ko‘rinishda yoki faqat raqamlar bo‘lib qolgan bo‘lsa ham qamrab olish
    if not STRICT_ID_RE.search(t):
        digits_only = re.sub(r"\D", "", t)
        if STRICT_PROJECT_ID not in digits_only:
            return False
    # Tasdiq kalit so‘zlar
    if any(k in t for k in ["tasdiq", "ovo", "ovoz", "berdi", "vote", "confirmed", "tasdiqlandi", "ovoz berildi"]):
        return True
    return False


# -------------------- BOT --------------------
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


@dp.message(CommandStart())
async def start(m: Message):
    referrer_id = None
    if m.text and len(m.text.split()) > 1:
        payload = m.text.split()[1]
        if payload.startswith("ref_"):
            try:
                referrer_id = int(payload.split("ref_")[-1])
            except ValueError:
                referrer_id = None
    upsert_user(m.from_user.id, referrer_id)

    vote_reward, ref_bonus, _ = get_settings()
    invite_link = f"https://t.me/{(await bot.get_me()).username}?start=ref_{m.from_user.id}"
    txt = (
        "<b>Assalomu alaykum!</b>\n\n"
        "Open Budget loyihasiga ovoz berganingizni tasdiqlab, balansga mukofot olishingiz mumkin.\n"
        "Do'st taklif qilsangiz — bonus beriladi.\n\n"
        f"💰 <b>Ovoz mukofoti:</b> <code>{vote_reward}</code>\n"
        f"🎁 <b>Referral bonus:</b> <code>{ref_bonus}</code>\n\n"
        "📎 <b>Taklif havolangiz</b>:\n"
        f"<code>{invite_link}</code>\n\n"
        "Menyu orqali davom eting."
    )
    await m.answer(txt, reply_markup=MAIN_KB)


@dp.message(F.text == "🧾 Balans")
async def balance(m: Message):
    await m.answer(f"💳 <b>Balansingiz:</b> <code>{get_balance(m.from_user.id)}</code>")


@dp.message(F.text == "ℹ️ Yordam")
async def help_(m: Message):
    vote_reward, ref_bonus, _ = get_settings()
    await m.answer(
        "<b>Qanday ishlaydi?</b>\n\n"
        f"1) Rasmiy bot: @ochiqbudjet_0010_bot orqali ID <code>{STRICT_PROJECT_ID}</code> loyihaga ovoz bering.\n"
        "2) So‘ng 'Ovoz berish' bo‘limiga kirib tasdiq xabarini forward qiling yoki screenshot yuboring.\n"
        f"3) Tasdiqlansa — balansingizga <b>{vote_reward}</b> so‘m qo‘shiladi.\n"
        f"4) Do‘stingiz birinchi tasdiqlangan ovozi uchun sizga <b>{ref_bonus}</b> so‘m bonus tushadi.\n\n"
        f"💡 Hozirgi tariflar: Ovoz = <code>{vote_reward}</code>, Bonus = <code>{ref_bonus}</code>."
    )


@dp.message(F.text == "🎁 Do'st taklif qilish")
async def invite(m: Message):
    link = f"https://t.me/{(await bot.get_me()).username}?start=ref_{m.from_user.id}"
    await m.answer(
        "Do‘stlaringizni taklif qiling va ularning birinchi tasdiqlangan ovozidan bonus oling!\n\n"
        f"🔗 Havolangiz:\n<code>{link}</code>"
    )


@dp.message(F.text == "🗳 Ovoz berish")
async def vote_menu(m: Message):
    vote_reward, ref_bonus, _ = get_settings()
    kb = InlineKeyboardBuilder()
    kb.button(text="@ochiqbudjet_0010_bot ga o'tish", url=f"https://t.me/ochiqbudjet_0010_bot?start={STRICT_PROJECT_ID}")
    kb.button(text="✅ Ovoz berdim (tasdiq yuboraman)", callback_data="vote_proof")
    kb.adjust(1)
    await m.answer(
        "Quyidagi ID bo‘yicha ovoz bering va tasdiq yuboring:\n\n"
        f"Loyiha ID: <code>{STRICT_PROJECT_ID}</code>\n\n"
        "⚠️ Tasdiq usullari:\n"
        "• @ochiqbudjet_0010_bot dan kelgan tasdiq xabarini <b>forward</b> qiling; yoki\n"
        "• Screenshot yuboring.\n\n"
        f"💰 Ovoz mukofoti: <b>{vote_reward}</b>\n"
        f"🎁 Referral bonus: <b>{ref_bonus}</b>",
        reply_markup=kb.as_markup(),
    )


@dp.callback_query(F.data == "vote_proof")
async def ask_proof(c: CallbackQuery):
    await c.message.answer(
        "Iltimos, @ochiqbudjet_0010_bot dan kelgan <b>tasdiq xabari</b>ni forward qiling yoki screenshot yuboring."
    )
    await c.answer()


@dp.message(F.forward_origin | F.photo | F.text)
async def handle_proof(m: Message):
    vote_reward, _, _ = get_settings()
    parts = [m.text or "", m.caption or ""]
    combined = "\n".join(parts)

    auto = parse_confirmation_strict(combined)

    # DBga yozib qo'yamiz
    with closing(db()) as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO proofs(user_id, status, proof_chat_id, proof_message_id, text, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (m.from_user.id, "approved" if auto else "pending", m.chat.id, m.message_id, combined[:4000], now()),
        )
        proof_id = cur.lastrowid
        conn.commit()

    if auto:
        if ensure_vote_once(m.from_user.id):
            add_balance(m.from_user.id, vote_reward, "vote", {"proof_id": proof_id})
            mark_referral_bonus_if_needed(m.from_user.id)
            await m.answer("✅ Tasdiq topildi! Balansingizga mukofot qo‘shildi.")
        else:
            await m.answer("ℹ️ Ovoz uchun mukofot avval qo‘shilgan.")
    else:
        await m.answer("Qabul qilindi! Admin tekshiradi va natija haqida xabar beramiz.")


# -------------------- STARTUP --------------------
async def main():
    init_db()
    me = await bot.get_me()
    logging.info(f"User bot @{me.username} ishga tushdi")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Bot to'xtadi")
