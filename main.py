import os
import base64
import asyncio
import logging
import httpx

from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# .env fayldan o'zgaruvchilarni yuklash
load_dotenv()

# ========== CONFIG ==========

BOT_TOKEN = os.getenv("BOT_TOKEN")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

API_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = os.getenv("MODEL", "openrouter/free")
# Rasmni tushunadigan model (xohlasangiz .env da o'zgartirishingiz mumkin)
VISION_MODEL = os.getenv("VISION_MODEL", MODEL)

MAX_HISTORY = 20

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger(__name__)

# Har bir user uchun alohida tarix
user_history = {}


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


# ========== TELEGRAM COMMANDS ==========

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Salom! Men OpenRouter AI botman.\n\n"
        "Menga matn yoki rasm (izoh bilan yoki izohsiz) yuboring.\n\n"
        "/clear - Suhbat tarixini tozalash",
        reply_to_message_id=update.message.message_id,
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_history.pop(user_id, None)

    await update.message.reply_text(
        "Suhbat tarixi tozalandi! Yangi suhbat boshlashingiz mumkin.",
        reply_to_message_id=update.message.message_id,
    )


# ========== MESSAGE HANDLERS ==========

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    prompt = update.message.text

    if not prompt or not prompt.strip():
        return

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id,
        action=ChatAction.TYPING,
    )

    answer = await ask_ai(user_id, prompt, context)
    await send_long_reply(update, answer)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    caption = update.message.caption or "Ushbu rasmda nima bor? Batafsil tushuntirib ber."

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id,
        action=ChatAction.TYPING,
    )

    try:
        # Telegram'dan eng yuqori sifatli rasmni olish
        photo = update.message.photo[-1]
        tg_file = await photo.get_file()
        image_bytes = await tg_file.download_as_bytearray()
        image_base64 = base64.b64encode(image_bytes).decode("utf-8")
    except Exception:
        logger.exception("Rasmni yuklab olishda xatolik")
        await update.message.reply_text(
            "Rasmni yuklab olishda xatolik yuz berdi.",
            reply_to_message_id=update.message.message_id,
        )
        return

    answer = await ask_ai(
        user_id=user_id,
        prompt=caption,
        context=context,
        image_base64=image_base64,
        mime_type="image/jpeg",
    )
    await send_long_reply(update, answer)


# ========== MAIN ==========

def main():
    if not BOT_TOKEN or not OPENROUTER_API_KEY:
        raise RuntimeError(
            "BOT_TOKEN va OPENROUTER_API_KEY environment variable kerak!"
        )

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot ishga tushdi!")
    app.run_polling()


if __name__ == "__main__":
    main()
