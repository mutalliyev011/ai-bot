import os
import re
import base64
import asyncio
import logging
import httpx

from contextlib import suppress
from datetime import datetime, timedelta, timezone
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

# ========== CONFIG ==========

BOT_TOKEN = os.getenv("BOT_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

# Railway -> Variables dan olinadi
_admin_id = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(_admin_id) if _admin_id.isdigit() else 0

# Boshlang'ich limit: har bir userga 1 kunda nechta (restartdan keyin ham)
_daily_limit = os.getenv("DAILY_LIMIT", "").strip()
DEFAULT_LIMIT = int(_daily_limit) if _daily_limit.isdigit() else 5
MAX_LIMIT = 10000

API_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = os.getenv("MODEL", "openrouter/free")
VISION_MODEL = os.getenv("VISION_MODEL") or MODEL

MAX_HISTORY = 20
TZ = timezone(timedelta(hours=5))  # GMT+5

# Javob animatsiyasi (streaming)
THINKING_HTML = "<tg-thinking>🌟Thinking...</tg-thinking>"
DRAFT_FRAMES = 12      # javob taxminan nechta qadamda ochiladi
DRAFT_DELAY = 0.4      # qadamlar orasidagi pauza (soniya)
MAX_RICH_LENGTH = 30000

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# Bot tokeni logga yozilmasligi uchun
logging.getLogger("httpx").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# Bazasiz: hammasi xotirada, restart bo'lsa tozalanadi
user_history = {}
known_users = {}   # user_id -> True (tartib saqlanadi)
frozen_users = {}  # user_id -> muzlatish tugaydigan vaqt
# Umumiy limit: har "period" ichida "limit" ta so'rov
settings = {"limit": DEFAULT_LIMIT, "period": timedelta(days=1)}
exceptions = {}    # user_id -> alohida limit (period umumiy)
used_counts = {}   # user_id -> (oyna boshlangan vaqt, ishlatilgan so'rovlar)


# ========== HTTP CLIENT ==========

async def post_init(application):
    application.bot_data["http"] = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=15.0),
        limits=httpx.Limits(
            max_connections=50,
            max_keepalive_connections=20,
        ),
    )


async def post_shutdown(application):
    await application.bot_data["http"].aclose()


# ========== OPENROUTER ==========

async def ask_ai(user_id, prompt, context, image_base64=None, mime_type="image/jpeg"):
    client = context.application.bot_data["http"]
    history = user_history.setdefault(user_id, [])

    if image_base64:
        user_content = [
            {"type": "text", "text": prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{image_base64}"},
            },
        ]
        selected_model = VISION_MODEL
        history_user_text = f"[Rasm yuborildi] {prompt}"
    else:
        user_content = prompt
        selected_model = MODEL
        history_user_text = prompt

    messages = history + [{"role": "user", "content": user_content}]

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://example.com",
        "X-Title": "Telegram AI Bot",
    }

    payload = {
        "model": selected_model,
        "messages": messages,
    }

    for attempt in range(3):
        try:
            response = await client.post(
                API_URL,
                headers=headers,
                json=payload,
            )

            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 2:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = float(retry_after) if retry_after else 2 ** (attempt + 1)
                    except ValueError:
                        delay = 2 ** (attempt + 1)

                    await asyncio.sleep(min(delay, 30))
                    continue

            response.raise_for_status()
            data = response.json()
            answer = data["choices"][0]["message"]["content"]

            if not answer:
                return "AI bo'sh javob qaytardi."

            # Suhbat tarixini yangilash (base64 saqlanmaydi)
            history.extend([
                {"role": "user", "content": history_user_text},
                {"role": "assistant", "content": answer},
            ])
            user_history[user_id] = history[-MAX_HISTORY:]

            return answer

        except httpx.TimeoutException:
            if attempt == 2:
                return "Server javob berish uchun juda ko'p vaqt sarfladi."
            await asyncio.sleep(2 ** attempt)

        except httpx.RequestError:
            if attempt == 2:
                return "Internet yoki server bilan aloqa xatosi."
            await asyncio.sleep(2 ** attempt)

        except httpx.HTTPStatusError as error:
            try:
                details = error.response.json()
                message = details.get("error", {}).get(
                    "message", "Noma'lum API xatosi"
                )
            except Exception:
                message = error.response.text[:300]

            logger.error("OpenRouter error: %s", message)
            return f"OpenRouter xatosi: {error.response.status_code}\n{message}"

        except (KeyError, IndexError, ValueError) as error:
            logger.error("Invalid API response: %s", error)
            return "AI javobini o'qishda xatolik yuz berdi."

        except Exception:
            logger.exception("Unexpected error")
            return "Kutilmagan xatolik yuz berdi."

    return "AI hozircha javob bera olmayapti."


async def send_long_reply(update: Update, text: str):
    """Uzun javobni bo'laklab, foydalanuvchi xabariga reply qilib yuboradi."""
    reply_id = update.message.message_id
    for i in range(0, len(text), 4000):
        await update.message.reply_text(
            text[i:i + 4000],
            reply_to_message_id=reply_id if i == 0 else None,
        )


# ========== JAVOB ANIMATSIYASI ==========

def to_rich_markdown(text):
    """Koddan tashqaridagi HTML teglar va rasm havolalarini zararsizlantiradi."""
    parts = re.split(r"(```[\s\S]*?(?:```|$)|`[^`\n]*`)", text)
    parts[::2] = [
        part.replace("<", "&lt;").replace("![", "[") for part in parts[::2]
    ]
    return "".join(parts)


async def call_rich(context, method, message, **params):
    """Rich Message metodlarini Bot API orqali to'g'ridan-to'g'ri chaqiradi."""
    params["chat_id"] = message.chat_id
    if message.is_topic_message:
        params["message_thread_id"] = message.message_thread_id
    await context.bot.do_api_request(method, api_kwargs=params)


async def send_draft(context, message, rich_message):
    """Vaqtinchalik draft. Bir xil draft_id o'zgarishlari animatsiya bo'ladi."""
    try:
        await call_rich(
            context,
            "sendRichMessageDraft",
            message,
            draft_id=message.message_id,
            rich_message=rich_message,
        )
        return True
    except TelegramError as error:
        logger.warning("Draft yuborilmadi: %s", error)
        return False


async def keep_thinking(context, message):
    """Draft 30 soniyada o'chadi, shuning uchun yangilab turiladi."""
    while await send_draft(context, message, {"html": THINKING_HTML}):
        await asyncio.sleep(20)


async def respond(update: Update, context: ContextTypes.DEFAULT_TYPE, answer_task):
    """Thinking -> javobni animatsiya qilish -> yakuniy xabar."""
    message = update.message
    private = update.effective_chat.type == ChatType.PRIVATE  # draft faqat shaxsiy chatda

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id,
        action=ChatAction.TYPING,
    )
    thinking = asyncio.create_task(keep_thinking(context, message)) if private else None

    try:
        answer = await answer_task
    finally:
        if thinking:
            thinking.cancel()
            with suppress(asyncio.CancelledError):
                await thinking

    if len(answer) > MAX_RICH_LENGTH:
        await send_long_reply(update, answer)
        return

    if private:
        step = max(20, len(answer) // DRAFT_FRAMES)
        for end in range(step, len(answer), step):
            partial = {"markdown": to_rich_markdown(answer[:end])}
            if not await send_draft(context, message, partial):
                break
            await asyncio.sleep(DRAFT_DELAY)

    try:
        await call_rich(
            context,
            "sendRichMessage",
            message,
            rich_message={"markdown": to_rich_markdown(answer)},
            reply_parameters={
                "message_id": message.message_id,
                "allow_sending_without_reply": True,
            },
        )
    except TimedOut:
        # Xabar yetib borgan bo'lishi mumkin, ikki marta yubormaymiz
        logger.warning("sendRichMessage: javob kutish vaqti tugadi")
    except TelegramError as error:
        logger.warning("Rich xabar yuborilmadi, oddiy matn: %s", error)
        await send_long_reply(update, answer)


# ========== SO'ROV LIMITI ==========

def format_period(period):
    seconds = int(period.total_seconds())
    if seconds % 86400 == 0:
        return f"{seconds // 86400} kun"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} soat"
    return f"{seconds // 60} daqiqa"


def user_limit(user_id):
    return exceptions.get(user_id, settings["limit"])


def current_window(user_id):
    """(oyna boshlangan vaqt, ishlatilgan). Oyna tugagan bo'lsa, yangisi."""
    start, count = used_counts.get(user_id, (None, 0))
    now = datetime.now(TZ)
    if start is None or now - start >= settings["period"]:
        return now, 0
    return start, count


async def take_request(update: Update):
    """Limit bor bo'lsa bittasini ishlatadi. Admin cheklanmaydi."""
    user_id = update.effective_user.id
    if user_id == ADMIN_ID:
        return True

    limit = user_limit(user_id)
    if limit == 0:
        await update.message.reply_text("⛔ Sizga hozircha ruxsat yo'q.")
        return False

    start, used = current_window(user_id)
    if used >= limit:
        reset = start + settings["period"]
        await update.message.reply_text(
            f"⛔ Limitingiz tugadi ({limit} ta / {format_period(settings['period'])}). "
            f"{reset:%d.%m %H:%M:%S} da yangilanadi (GMT+5)."
        )
        return False

    used_counts[user_id] = (start, used + 1)
    return True


# ========== MUZLATISH ==========

UNITS = {
    "m": "minutes", "min": "minutes", "mins": "minutes",
    "minut": "minutes", "daqiqa": "minutes",
    "h": "hours", "hour": "hours", "hours": "hours", "soat": "hours",
    "d": "days", "day": "days", "days": "days", "kun": "days",
}


def parse_duration(text):
    """30min, 2hour, 1day kabi matnni timedelta ga aylantiradi."""
    match = re.fullmatch(r"(\d{1,4})\s*([a-z]+)", text.strip().lower())
    if not match:
        return None

    value, unit = int(match.group(1)), match.group(2)
    if value == 0 or unit not in UNITS:
        return None

    return timedelta(**{UNITS[unit]: value})


def frozen_until(user_id):
    until = frozen_users.get(user_id)
    if until and datetime.now(TZ) >= until:
        frozen_users.pop(user_id, None)
        return None
    return until


def freeze_text(user_id, until):
    return f"Siz {user_id} {until:%d.%m.%Y %H:%M} gacha muzlatildingiz. (GMT+5)"


async def gatekeeper(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Har bir update'dan oldin: ro'yxatga olish va muzlatishni tekshirish."""
    user = update.effective_user
    if not user or user.id == ADMIN_ID:
        return

    if user.id not in known_users:
        known_users[user.id] = True
        if ADMIN_ID:
            try:
                await context.bot.send_message(
                    ADMIN_ID,
                    f"🆕 Yangi user\nID: <code>{user.id}</code>",
                    parse_mode="HTML",
                )
            except TelegramError as error:
                logger.warning("Adminga xabar yuborilmadi: %s", error)

    until = frozen_until(user.id)
    if until:
        if update.message:
            await update.message.reply_text(freeze_text(user.id, until))
        raise ApplicationHandlerStop


# ========== ADMIN PANEL ==========

ADMIN_HELP = (
    "🛠 Admin panel\n\n"
    "/limit 1 min 10 - har userga 1 daqiqada 10 ta\n"
    "/except ID 20 - bitta userga alohida son (off - bekor)\n"
    "/limit ID 30min - muzlatish (min, hour, day)\n"
    "/unlimit ID - muzlatishni bekor qilish"
)

ADMIN_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("📊 Statistika", callback_data="admin:stats")],
    [
        InlineKeyboardButton("👥 Userlar", callback_data="admin:users"),
        InlineKeyboardButton("🧊 Muzlatilganlar", callback_data="admin:frozen"),
    ],
])


def is_admin(update: Update):
    return bool(ADMIN_ID) and update.effective_user.id == ADMIN_ID


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    await update.message.reply_text(ADMIN_HELP, reply_markup=ADMIN_KEYBOARD)


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update):
        await query.answer("Faqat admin uchun.", show_alert=True)
        return
    await query.answer()

    active = {}
    for user_id in list(frozen_users):
        until = frozen_until(user_id)
        if until:
            active[user_id] = until

    if query.data == "admin:stats":
        text = (
            f"📊 Userlar: {len(known_users)}\n"
            f"🧊 Muzlatilgan: {len(active)}\n"
            f"📏 Umumiy limit: {settings['limit']} ta / "
            f"{format_period(settings['period'])}\n"
            f"⭐ Alohida limit: {len(exceptions)}"
        )
    elif query.data == "admin:users":
        rows = "\n".join(
            f"{user_id} - {current_window(user_id)[1]}/{user_limit(user_id)}"
            for user_id in list(known_users)[-100:]
        )
        text = "👥 Oxirgi userlar (ishlatilgan/limit):\n" + (rows or "Hozircha yo'q")
    else:
        rows = "\n".join(
            f"{user_id} - {until:%d.%m.%Y %H:%M}"
            for user_id, until in list(active.items())[:50]
        )
        text = "🧊 Muzlatilganlar (GMT+5):\n" + (rows or "Hozircha yo'q")

    try:
        await query.edit_message_text(
            f"{ADMIN_HELP}\n\n{text}", reply_markup=ADMIN_KEYBOARD
        )
    except TelegramError as error:
        # Masalan, matn o'zgarmagan bo'lsa
        logger.debug("Panel yangilanmadi: %s", error)


async def limit_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/limit 1 min 10 - so'rov limiti, /limit ID 30min - muzlatish."""
    if not is_admin(update):
        return

    args = context.args
    help_text = (
        "So'rov limiti: /limit 1 min 10\n"
        "Muzlatish: /limit 123456789 30min"
    )

    # Oxirgi qiymat son bo'lsa, bu so'rov limiti
    if args and args[-1].isdigit() and int(args[-1]) <= MAX_LIMIT:
        # /limit 5 deb yozilsa, muddat 1 kun
        if len(args) == 1:
            period = timedelta(days=1)
        else:
            period = parse_duration("".join(args[:-1]))

        if not period:
            await update.message.reply_text(help_text)
            return

        settings["period"] = period
        settings["limit"] = int(args[-1])
        used_counts.clear()  # yangi limit noldan boshlanadi
        await update.message.reply_text(
            f"✅ Umumiy limit: {format_period(period)} ichida "
            f"{settings['limit']} ta so'rov."
        )
        return

    if len(args) < 2 or not args[0].isdigit():
        await update.message.reply_text(help_text)
        return

    user_id = int(args[0])
    duration = parse_duration("".join(args[1:]))
    if not duration:
        await update.message.reply_text(help_text)
        return

    if user_id == ADMIN_ID:
        await update.message.reply_text("O'zingizni muzlata olmaysiz.")
        return

    until = datetime.now(TZ) + duration
    frozen_users[user_id] = until

    try:
        await context.bot.send_message(user_id, freeze_text(user_id, until))
        note = "Userga xabar yuborildi."
    except TelegramError:
        note = "Userga xabar yetib bormadi."

    await update.message.reply_text(
        f"🧊 {user_id} {until:%d.%m.%Y %H:%M} gacha muzlatildi (GMT+5).\n{note}"
    )


async def except_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/except ID 20 - alohida limit, /except ID off - bekor qilish."""
    if not is_admin(update):
        return

    args = context.args
    help_text = "Format: /except 123456789 20\nBekor qilish: /except 123456789 off"

    if len(args) != 2 or not args[0].isdigit():
        await update.message.reply_text(help_text)
        return

    user_id, value = int(args[0]), args[1].lower()

    if value == "off":
        exceptions.pop(user_id, None)
        await update.message.reply_text(
            f"✅ {user_id} umumiy limitga qaytdi ({settings['limit']} ta)."
        )
    elif value.isdigit() and int(value) <= MAX_LIMIT:
        exceptions[user_id] = int(value)
        await update.message.reply_text(
            f"✅ {user_id} uchun limit: {format_period(settings['period'])} "
            f"ichida {int(value)} ta."
        )
    else:
        await update.message.reply_text(help_text)


async def unlimit_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return

    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Format: /unlimit 123456789")
        return

    user_id = int(context.args[0])
    if not frozen_users.pop(user_id, None):
        await update.message.reply_text("Bu user muzlatilmagan.")
        return

    await update.message.reply_text(f"✅ {user_id} muzlatishdan chiqarildi.")
    try:
        await context.bot.send_message(user_id, "✅ Muzlatish bekor qilindi.")
    except TelegramError as error:
        logger.warning("Userga xabar yuborilmadi: %s", error)


# ========== TELEGRAM COMMANDS ==========

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Salom! Men AbbosxonAI botman\n\n"
        "💬 Menga matn yoki 🖼 rasm (izoh bilan yoki izohsiz) yuboring. Limitlar amal qiladi\n\n"
        "🧹 /clear - Suhbat tarixini tozalash",
        reply_to_message_id=update.message.message_id,
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_history.pop(user_id, None)

    await update.message.reply_text(
        "🧹 Suhbat tarixi tozalandi! ✨ Yangi suhbat boshlashingiz mumkin.",
        reply_to_message_id=update.message.message_id,
    )


# ========== MESSAGE HANDLERS ==========

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    prompt = update.message.text

    if not prompt or not prompt.strip():
        return

    if not await take_request(update):
        return

    await respond(update, context, ask_ai(user_id, prompt, context))


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    caption = update.message.caption or "Ushbu rasmda nima bor? Batafsil tushuntirib ber."

    if not await take_request(update):
        return

    async def photo_answer():
        try:
            # Telegram'dan eng yuqori sifatli rasmni olish
            photo = update.message.photo[-1]
            tg_file = await photo.get_file()
            image_bytes = await tg_file.download_as_bytearray()
            image_base64 = base64.b64encode(image_bytes).decode("utf-8")
        except Exception:
            logger.exception("Rasmni yuklab olishda xatolik")
            return "Rasmni yuklab olishda xatolik yuz berdi."

        return await ask_ai(
            user_id=user_id,
            prompt=caption,
            context=context,
            image_base64=image_base64,
            mime_type="image/jpeg",
        )

    await respond(update, context, photo_answer())


# ========== MAIN ==========

def main():
    if not BOT_TOKEN or not OPENROUTER_API_KEY:
        raise RuntimeError(
            "BOT_TOKEN va OPENROUTER_API_KEY environment variable kerak!"
        )

    if not ADMIN_ID:
        logger.warning("ADMIN_ID sozlanmagan: admin funksiyalari o'chiq.")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # group=-1: boshqa handlerlardan oldin ishlaydi
    app.add_handler(TypeHandler(Update, gatekeeper), group=-1)

    new_message = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler("start", start, filters=new_message))
    app.add_handler(CommandHandler("clear", clear, filters=new_message))
    app.add_handler(CommandHandler("admin", admin_panel, filters=new_message))
    app.add_handler(CommandHandler("limit", limit_command, filters=new_message))
    app.add_handler(CommandHandler("except", except_command, filters=new_message))
    app.add_handler(CommandHandler("unlimit", unlimit_user, filters=new_message))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern="^admin:"))

    # block=False: AI javob yozayotganda admin buyruqlari kutib qolmaydi
    app.add_handler(
        MessageHandler(filters.PHOTO & new_message, handle_photo, block=False)
    )
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & new_message,
            handle_message,
            block=False,
        )
    )

    logger.info("Bot ishga tushdi!")
    app.run_polling()


if __name__ == "__main__":
    main()
