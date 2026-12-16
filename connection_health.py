"""A transport probe independent of channel traffic or message frequency."""

import asyncio
import time

from pyrogram import raw
from pyrogram.errors import FloodWait


class TelegramHealth:
    def __init__(self):
        self.failures = 0
        self.last_ok = None
        self.last_post = None
        self.status = "ещё не проверена"

    def summary(self):
        last = self.last_post
        age = "после запуска нет" if last is None else f"{int((time.monotonic() - last) / 60)} мин назад"
        status = self.status
        if self.last_ok is not None and time.monotonic() - self.last_ok > 150:
            status = "давно нет успешной проверки"
        return f"Связь с Telegram — {status}\nПоследнее входящее сообщение — {age}"

    async def monitor(self, client, log, notify, recover):
        while True:
            delay = 60
            try:
                await asyncio.wait_for(
                    client.invoke(raw.functions.updates.GetState(), retries=0, timeout=10, sleep_threshold=0),
                    timeout=18,
                )
            except FloodWait as exc:
                delay = max(delay, int(exc.value) + 1)
                self.status = "Telegram ограничил запросы"
                self.failures = 0
                log("WARN", "HEALTH", f"FloodWait, следующая проверка через {delay} с")
            except Exception as exc:
                self.failures += 1
                delay = 20
                self.status = f"нет ответа ({self.failures}/3)"
                log("WARN", "HEALTH", f"{self.status}, {type(exc).__name__}")
                if self.failures == 3:
                    await recover()
                    return
            else:
                if self.last_ok is None or self.failures or self.status != "есть ответ":
                    log("INFO", "HEALTH", "Telegram GetState OK")
                if self.failures >= 2:
                    notify("Связь с Telegram восстановлена.")
                self.last_ok = time.monotonic()
                self.status = "есть ответ"
                self.failures = 0
            await asyncio.sleep(delay)
