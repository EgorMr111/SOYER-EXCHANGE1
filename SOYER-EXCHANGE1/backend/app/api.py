
import asyncio
import hmac
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    Update,
)

from . import db
from .auth import current_user, admin
from .config import (
    BOT_TOKEN,
    CORS_ORIGINS,
    WEBAPP_URL,
    ADMIN_IDS,
    PUBLIC_BACKEND_URL,
    WEBHOOK_SECRET,
    DATABASE_URL,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("soyer")

# Мінімальна сума обміну в USDT (для обох напрямків). Має збігатися з frontend (MIN_USDT).
MIN_USDT = 5

bot = None
dp = None
webhook_task = None


async def register_webhook_with_retry(bot_instance, webhook_url):
    """Verify the current webhook before changing it; retry temporary Telegram failures."""
    delay = 10

    while True:
        try:
            # Avoid unnecessary setWebhook calls on every Render restart.
            info = await bot_instance.get_webhook_info(request_timeout=30)
            current_url = (info.url or "").rstrip("/")

            if current_url == webhook_url.rstrip("/"):
                logger.info(
                    "Telegram webhook is already active: %s (pending updates: %s)",
                    webhook_url,
                    info.pending_update_count
                )
                return

            await bot_instance.set_webhook(
                url=webhook_url,
                secret_token=WEBHOOK_SECRET or None,
                drop_pending_updates=False,
                request_timeout=30
            )

            # Verify that Telegram saved the requested URL.
            confirmed = await bot_instance.get_webhook_info(request_timeout=30)
            if (confirmed.url or "").rstrip("/") != webhook_url.rstrip("/"):
                raise RuntimeError("Telegram did not confirm the requested webhook URL")

            logger.info("Telegram webhook registered and verified: %s", webhook_url)
            return

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Telegram webhook setup temporarily failed (%s). Retrying in %s seconds.",
                type(exc).__name__,
                delay,
                exc_info=True
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)


def _kyiv_now():
    """Поточний час за Києвом (запасний варіант — UTC+2, якщо немає tzdata)."""
    from datetime import datetime, timezone, timedelta
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Kyiv"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=2)))


def new_year_season() -> bool:
    """Новорічний режим: з 1 грудня до 14 січня (вмикається й вимикається сам)."""
    now = _kyiv_now()
    return now.month == 12 or (now.month == 1 and now.day <= 14)


def new_year_countdown_text() -> str:
    """Скільки залишилось до Нового року, або привітання після нього."""
    now = _kyiv_now()
    if now.month == 1:
        return "🎄 З Новим роком! Нехай усі плани здійсняться!"
    target = now.replace(year=now.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    left = target - now
    days = left.days
    hours = left.seconds // 3600
    minutes = (left.seconds % 3600) // 60
    return f"⏳ До Нового року: {days} дн. {hours} год. {minutes} хв."


def is_admin(user_id):
    try:
        return int(user_id) in ADMIN_IDS
    except (TypeError, ValueError):
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot, dp, webhook_task

    db.init()
    try:
        from .config import DATABASE_PATH
        logger.info(
            "Database backend: %s",
            "Supabase PostgreSQL" if DATABASE_URL else "SQLite (DATABASE_URL is empty)"
        )
        if not DATABASE_URL:
            logger.warning("DATABASE_URL is not configured; data will use local SQLite storage")
        logger.info("Database path setting: %s", DATABASE_PATH)
        logger.info("Database currently contains %s orders", len(db.all_orders()))
    except Exception:
        logger.exception("Database startup diagnostics failed")

    if BOT_TOKEN:
        if not PUBLIC_BACKEND_URL.startswith("https://"):
            logger.error("PUBLIC_BACKEND_URL must use HTTPS")
        else:
            bot = Bot(BOT_TOKEN)
            dp = Dispatcher()

            @dp.message(CommandStart())
            async def start(message: Message):
                logger.info("Received /start from Telegram user %s", message.from_user.id if message.from_user else "unknown")
                if not WEBAPP_URL.startswith("https://"):
                    await message.answer(
                        "SOYER EXCHANGE тимчасово налаштовується."
                    )
                    return

                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="💱 Калькулятор курсу",
                                web_app=WebAppInfo(url=WEBAPP_URL)
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="🌐 SOYER EXCHANGE — сервер",
                                url="https://soyer-exchange-api.onrender.com"
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="💬 Написати менеджеру",
                                url="https://t.me/soyermanager"
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="📢 SOYER EXCHANGE — канал",
                                url="https://t.me/soyerexchangeua"
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="📣 SOYER PR",
                                url="https://t.me/soyer_pr"
                            )
                        ]
                    ]
                )

                greeting = (
                    "👋 Ласкаво просимо до SOYER EXCHANGE!\n\n"
                    "💱 Обмін USDT та UAH\n"
                    "🧮 Калькулятор курсу в застосунку\n"
                    "🤝 Для обміну напишіть менеджеру: @soyermanager"
                )
                if new_year_season():
                    greeting = (
                        "🎄✨ SOYER EXCHANGE вітає з Новим роком! ✨🎄\n\n"
                        + greeting.split("\n\n", 1)[1]
                        + "\n\n"
                        + new_year_countdown_text()
                    )

                await message.answer(greeting, reply_markup=keyboard)

            @dp.message(Command("help"))
            async def help_command(message: Message):
                await message.answer(
                    "SOYER EXCHANGE\n\n"
                    "/start — головне меню\n"
                    "/help — контакти та допомога\n"
                    "/newyear — відлік до Нового року 🎄\n"
                    "/admin — панель адміністратора\n\n"
                    "Канал SOYER EXCHANGE: https://t.me/soyerexchangeua\n"
                    "SOYER PR: https://t.me/soyer_pr\n"
                    "Для обміну напишіть менеджеру: @soyermanager"
                )

            @dp.message(Command("newyear"))
            async def newyear_command(message: Message):
                if new_year_season():
                    await message.answer(
                        "🎅 Новорічний настрій від SOYER EXCHANGE!\n\n"
                        + new_year_countdown_text()
                        + "\n\n🎁 Актуальні акції дивіться в застосунку, розділ «Акції»."
                    )
                else:
                    await message.answer(
                        "🎄 Новорічний режим вмикається з 1 грудня. До зустрічі взимку!"
                    )

            @dp.message(Command("admin"))
            async def admin_command(message: Message):
                if not message.from_user:
                    return

                if not is_admin(message.from_user.id):
                    await message.answer(
                        "⛔ У вас немає доступу до панелі адміністратора."
                    )
                    return

                if not WEBAPP_URL.startswith("https://"):
                    await message.answer(
                        "⚠️ Mini App ще не налаштовано."
                    )
                    return

                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(
                            text="👑 Відкрити панель адміністратора",
                            web_app=WebAppInfo(url=f"{WEBAPP_URL}{'&' if '?' in WEBAPP_URL else '?'}view=admin")
                        )
                    ]]
                )

                await message.answer(
                    "👑 АДМІНІСТРАТОР SOYER EXCHANGE\n\n"
                    "✅ Доступ адміністратора підтверджено.",
                    reply_markup=keyboard
                )

            webhook_url = (
                f"{PUBLIC_BACKEND_URL.rstrip('/')}/telegram/webhook"
            )

            # Telegram can temporarily return 502/Bad Gateway. Do not let a
            # temporary Telegram outage crash the entire FastAPI service.
            webhook_task = asyncio.create_task(
                register_webhook_with_retry(bot, webhook_url)
            )

    else:
        logger.warning("BOT_TOKEN is not configured")

    try:
        yield
    finally:
        if webhook_task:
            webhook_task.cancel()
            with suppress(asyncio.CancelledError):
                await webhook_task
            webhook_task = None
        if bot:
            await bot.session.close()
            bot = None
            dp = None


app = FastAPI(
    title="SOYER EXCHANGE API",
    version="2.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS or ["*"],
    allow_methods=["*"],
    allow_headers=["*"]
)


# =========================
# TELEGRAM WEBHOOK
# =========================

@app.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    if not bot or not dp:
        raise HTTPException(503, "Telegram bot is not configured")

    if (
        WEBHOOK_SECRET
        and not hmac.compare_digest(
            request.headers.get("X-Telegram-Bot-Api-Secret-Token", "").encode("utf-8"),
            WEBHOOK_SECRET.encode("utf-8"),
        )
    ):
        raise HTTPException(403, "Invalid webhook secret")

    try:
        data = await request.json()

        update = Update.model_validate(
            data,
            context={"bot": bot}
        )

        await dp.feed_update(bot, update)

    except Exception:
        logger.exception("Webhook processing failed")
        raise HTTPException(500, "Webhook processing failed")

    return {"ok": True}


# =========================
# HEALTH
# =========================

@app.get("/")
def root():
    return {
        "service": "SOYER EXCHANGE",
        "status": "online",
        "version": "2.0.0"
    }


@app.get("/health")
def health():
    return {"ok": True}


# =========================
# USER PROFILE
# =========================

@app.get("/api/me")
def me(u=Depends(current_user)):
    db.save_user(u)

    return {
        "id": u["id"],
        "name": u.get("first_name", ""),
        "username": u.get("username", ""),
        "is_admin": is_admin(u["id"])
    }


# =========================
# EXCHANGE RATES
# =========================

@app.get("/api/rates")
def get_rates(u=Depends(current_user)):
    return db.rates()


# =========================
# CREATE ORDER
# =========================

class OrderIn(BaseModel):
    direction: str
    amount: float = Field(gt=0, le=10000000)
    contact: str = Field(default="", max_length=120)


@app.post("/api/orders")
async def create_order(
    x: OrderIn,
    u=Depends(current_user)
):
    db.save_user(u)

    r = db.rates()

    if x.direction == "USDT_TO_UAH":

        if x.amount < MIN_USDT:
            raise HTTPException(
                400,
                f"Мінімальна сума — {MIN_USDT} USDT"
            )

        rate = r["usdt_uah"]
        received = round(x.amount * rate, 2)
        label = "USDT → UAH"

    elif x.direction == "UAH_TO_USDT":

        rate = r["uah_usdt"]
        received = round(x.amount / rate, 6)
        label = "UAH → USDT"

        # Мінімум рахується в USDT, які клієнт отримає (так само, як у калькуляторі).
        if round(received, 2) < MIN_USDT:
            raise HTTPException(
                400,
                f"Мінімальна сума — {MIN_USDT} USDT"
            )

    else:
        raise HTTPException(
            400,
            "Невірний напрямок обміну"
        )

    order = db.make_order(
        u["id"],
        label,
        x.amount,
        received,
        rate,
        x.contact
    )

    if BOT_TOKEN:
        notification_bot = Bot(BOT_TOKEN)

        try:
            for admin_id in ADMIN_IDS:
                try:
                    await notification_bot.send_message(
                        admin_id,
                        f"🆕 Нова заявка\n\n"
                        f"Номер: {order['number']}\n"
                        f"Напрямок: {label}\n"
                        f"Сума: {x.amount}\n"
                        f"До отримання: {received}\n"
                        f"Курс: {rate}\n"
                        f"Telegram ID: {u['id']}"
                    )
                except Exception:
                    logger.exception(
                        "Admin notification failed: %s",
                        admin_id
                    )

        finally:
            await notification_bot.session.close()

    return {
        "order_no": order["number"],
        "status": order["status"],
        "receive_amount": received
    }


# =========================
# USER ORDERS
# =========================

@app.get("/api/orders")
def get_my_orders(u=Depends(current_user)):
    return db.my_orders(u["id"])


# =========================
# PROMOTIONS
# =========================

@app.get("/api/promotions")
def get_promotions(u=Depends(current_user)):
    return db.promos()


# =========================
# ADMIN: ALL ORDERS
# =========================

@app.get("/api/admin/orders")
def admin_orders(u=Depends(current_user)):
    admin(u)
    return db.all_orders()


# =========================
# ADMIN: CHANGE ORDER STATUS
# =========================

class StatusIn(BaseModel):
    status: str


@app.patch("/api/admin/orders/{number}")
async def change_order_status(
    number: str,
    x: StatusIn,
    u=Depends(current_user)
):
    admin(u)

    allowed_statuses = [
        "В обработке",
        "Завершена",
        "Отменена"
    ]

    if x.status not in allowed_statuses:
        raise HTTPException(
            400,
            "Недопустимий статус"
        )

    order = db.get_order(number)

    if not order:
        raise HTTPException(
            404,
            "Заявку не знайдено"
        )

    try:
        updated_order = db.status(number, x.status)
    except LookupError:
        raise HTTPException(404, "Заявка не знайдена")
    except Exception:
        logger.exception("Failed to persist order status for %s", number)
        raise HTTPException(500, "Не вдалося зберегти статус заявки")

    if BOT_TOKEN:
        notification_bot = Bot(BOT_TOKEN)

        try:
            await notification_bot.send_message(
                order["user_id"],
                f"🔔 Оновлення заявки {number}\n\n"
                f"Новий статус: { {'В обработке': 'В обробці', 'Завершена': 'Завершена', 'Отменена': 'Скасована'}.get(x.status, x.status) }"
            )

        except Exception:
            logger.exception("User notification failed")

        finally:
            await notification_bot.session.close()

    return {
        "ok": True,
        "number": number,
        "status": updated_order["status"],
        "updated": updated_order["updated"]
    }


# =========================
# ADMIN: CHANGE RATES
# =========================

class RatesIn(BaseModel):
    usdt_uah: float = Field(gt=0, lt=100000)
    uah_usdt: float = Field(gt=0, lt=100000)


@app.put("/api/admin/rates")
def change_rates(
    x: RatesIn,
    u=Depends(current_user)
):
    admin(u)

    try:
        saved = db.set_rates(
            x.usdt_uah,
            x.uah_usdt
        )
    except Exception:
        logger.exception("Failed to persist exchange rates")
        raise HTTPException(500, "Не вдалося зберегти курси. Спробуйте ще раз.")

    logger.info(
        "Rates persisted: USDT/UAH=%s, UAH/USDT=%s, updated=%s",
        saved["usdt_uah"],
        saved["uah_usdt"],
        saved["updated"]
    )

    return saved


# =========================
# ADMIN: ADD PROMOTION
# =========================

class PromoIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=1000)


@app.post("/api/admin/promotions")
def add_promotion(
    x: PromoIn,
    u=Depends(current_user)
):
    admin(u)

    db.add_promo(
        x.title,
        x.description
    )

    return {
        "ok": True,
        "message": "Акцію додано"
    }

@app.delete("/api/admin/promotions/{promo_id}")
def delete_promotion(
    promo_id: int,
    u=Depends(current_user)
):
    admin(u)

    try:
        deleted = db.delete_promo(promo_id)
    except Exception:
        logger.exception("Failed to delete promotion %s", promo_id)
        raise HTTPException(500, "Не вдалося видалити акцію")

    if not deleted:
        raise HTTPException(404, "Акцію не знайдено")

    return {"ok": True, "id": promo_id}
