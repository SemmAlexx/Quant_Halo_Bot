import asyncio

from loguru import logger

try:
    from telegram import Bot
except Exception:
    Bot = None


class TelegramNotifier:
    def __init__(self, bot_token: str | None, chat_id: str | None):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.enabled = bool(bot_token and chat_id and Bot is not None)

        if not self.enabled:
            logger.warning(
                "TelegramNotifier disabled (missing TG_BOT_TOKEN or TG_CHAT_ID or telegram package)."
            )

    async def _send_async(self, text: str):
        bot = Bot(token=self.bot_token)
        await bot.send_message(chat_id=self.chat_id, text=text)

    def send(self, text: str):
        if not self.enabled:
            logger.info(f"[TG disabled] {text}")
            return

        try:
            asyncio.run(self._send_async(text))
        except RuntimeError:
            # Якщо вже є event loop (інколи буває)
            loop = asyncio.get_event_loop()
            loop.run_until_complete(self._send_async(text))
        except Exception as e:
            logger.exception(f"Failed to send Telegram message: {e}")
