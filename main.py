import os
import asyncio
import logging
import httpx

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ===== CONFIG =====

BOT_TOKEN = os.environ["BOT_TOKEN"]
OPENROUTER_API_KEY = os.environ["OPENROUTER_API_KEY"]

API_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = "openrouter/free"

user_history = {}
MAX_HISTORY = 20

logging.basicConfig(level=logging.INFO)


# ===== HTTP CLIENT =====

async def post_init(app):
    app.bot_data["http"] = httpx.AsyncClient(timeout=60)


async def post_shutdown(app):
    await app.bot_data["http"].aclose()


# ===== AI FUNCTION =====

async def ask_ai(user_id, prompt, context):
    client = context.application.bot_data["http"]

    history = user_history.setdefault(user_id, [])

    payload = {
        "model": MODEL,
        "messages": history + [
            {"role": "user", "content": prompt}
        ]
    }

    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://example.com",
        "X-Title": "Telegram AI Bot"
    }

    for attempt in range(3):
        try:
            response = await client.post(
                API_URL,
                headers=headers,
                json=payload
            )

            if response.status_code in (429, 500, 502, 503, 504):
                if attempt < 2:
                    await asyncio.sleep(2 ** (attempt + 1))
                    continue

            response.raise_for_status()

            data = response.json()
            answer = data["choices"][0]["message"]["content"]

            if not answer:
                return "AI bo'sh javob qaytardi."

            history.extend([
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": answer}
            ])

            user_history[user_id] = history[-MAX_HISTORY:]

            return answer

        except httpx.HTTPStatusError as e:
            return f"API xatosi: {e.response.status_code}"

        except (httpx.TimeoutException, httpx.NetworkError):
            if attempt == 2:
                return "Server bilan aloqa xatosi."

            await asyncio.sleep(2 ** attempt)

        except Exception as e:
            logging.exception("AI error")
            return "Xatolik yuz berdi."

    return "AI hozir javob bera olmayapti."


# ===== COMMANDS =====

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Salom! Men AI botman.\n"
        "Savolingizni yuboring.\n\n"
        "/clear - Suhbatni tozalash"
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_history.pop(update.effective_user.id, None)
    await update.message.reply_text("Suhbat tozalandi!")


# ===== MESSAGE HANDLER =====

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    prompt = update.message.text

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id,
        action=ChatAction.TYPING
    )

    answer = await ask_ai(user_id, prompt, context)

    for i in range(0, len(answer), 4000):
        await update.message.reply_text(answer[i:i + 4000])


# ===== MAIN =====

def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("clear", clear))

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    print("Bot ishga tushdi!")

    app.run_polling()


if __name__ == "__main__":
    main()
