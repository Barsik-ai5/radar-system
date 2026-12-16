"""Network-free integration checks with the real routing and state code."""

import asyncio
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from google import genai
from pyrogram.errors import FloodWait

env = dict.fromkeys(("API_HASH", "SESSION_STRING", "GEMINI_API_KEY", "BOT_SPB",
                     "BOT_MSK", "BOT_BELGOROD", "BOT_KURSK"), "offline-only")
env.update(API_ID="1", ADMIN_CHAT_ID="123")
with patch.dict(os.environ, env, clear=True), patch("dotenv.load_dotenv"), patch.object(genai, "Client"):
    import main


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        main.HEALTH = main.TelegramHealth()
        main.state_lock = asyncio.Lock()
        main._state_dirty = asyncio.Event()
        main._pending_snapshot = None
        main.SOURCE_LOCKS = {k: asyncio.Lock() for k in main.SOURCE_ROUTING}
        main.PROCESSED_MESSAGES.clear()
        main.SENT_REGIONS.clear()
        self.entry = dict(msg_id=77, src_msg_id=7, source="locatorru", is_general=True, ts=time.time())
        main.ACTIVE_ALERTS = {"KURSK": {"missile": self.entry, "uav": dict(self.entry, msg_id=78, src_msg_id=6)}}
        self.http = self.enterContext(patch.object(main.requests, "post"))
        self.http.return_value = SimpleNamespace(status_code=200, json=lambda: {"result": {"message_id": 81}})
        self.review = self.enterContext(patch.object(main, "request_review", new_callable=AsyncMock))
        self.process = main.process_with_ai
        self.ai = self.enterContext(patch.object(main, "process_with_ai", new_callable=AsyncMock))
        self.msg = SimpleNamespace(chat=SimpleNamespace(username="locatorru", id=44), id=8,
                                   reply_to_message=None, reply_to_message_id=7,
                                   date=datetime.now(timezone.utc),
                                   text="Отбой опасности на всех ранее обьявленных территориях")

    async def test_reply_only_and_duplicate(self):
        await main.radar_handler(None, self.msg)
        await main.radar_handler(None, self.msg)
        self.ai.assert_not_awaited()
        self.http.assert_called_once()
        body = self.http.call_args.kwargs["json"]
        self.assertEqual(body["reply_parameters"], {"message_id": 77, "allow_sending_without_reply": False})
        self.assertIn("VPN", body["text"])
        self.assertIsNone(main.ACTIVE_ALERTS["KURSK"]["missile"])
        self.assertEqual(main.ACTIVE_ALERTS["KURSK"]["uav"]["msg_id"], 78)
        self.assertTrue(main._state_dirty.is_set())

    async def test_no_reply_goes_to_admin(self):
        self.msg.reply_to_message_id = None
        await main.radar_handler(None, self.msg)
        self.review.assert_awaited_once()
        self.http.assert_not_called()
        self.ai.assert_not_awaited()

    async def test_exceptions_negations_and_stale(self):
        for i, text in enumerate((
            "Отбой не объявлен на всех ранее объявленных территориях",
            "Отбой опасности на всех ранее объявленных территориях, кроме одной",
            "Отбой опасности по БПЛА на всех ранее объявленных территориях",
            "Отбой опасности на всех ранее объявленных территориях?",
        )):
            self.msg.text = text
            self.msg.id += 1
            await main.radar_handler(None, self.msg)
            self.assertEqual(self.review.await_count, i + 1)
        self.http.assert_not_called()
        self.ai.assert_not_awaited()

    async def test_stale_mismatch_or_ambiguous_never_clears(self):
        for case in (dict(source="other"), dict(latest_id=8), dict(ts=1), dict(is_general=False)):
            state = {"KURSK": {"missile": dict(self.entry, **case)}}
            self.assertFalse(main.linked_notices(self.msg.text, "locatorru", 9, 7, state, state, time.time(), 100))
        main.ACTIVE_ALERTS["KURSK"]["uav"]["src_msg_id"] = 7
        await main.radar_handler(None, self.msg)
        self.review.assert_awaited_once()
        self.http.assert_not_called()

    async def test_failed_delivery_retains_state(self):
        self.http.side_effect = main.requests.exceptions.ReadTimeout()
        await main.radar_handler(None, self.msg)
        self.http.assert_called_once()
        self.assertIsNotNone(main.ACTIVE_ALERTS["KURSK"]["missile"])

    async def test_save_reload(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(main, "STATE_FILE", str(Path(tmp) / "alerts.json")):
            self.assertTrue(main._save_alerts_sync(main.ACTIVE_ALERTS))
            main.ACTIVE_ALERTS = main._load_alerts_sync()
            self.msg.text = "🟢 Отбой ракетной опасности на всех ранее объявленных территориях!"
            await main.radar_handler(None, self.msg)
            self.http.assert_called_once()

    async def test_watchdog(self):
        probe = AsyncMock(side_effect=[OSError(), OSError(), object(), FloodWait(90), OSError(),
                                       asyncio.TimeoutError(), ConnectionResetError()])
        recover = AsyncMock()
        notify = Mock()
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
            await main.HEALTH.monitor(SimpleNamespace(invoke=probe), Mock(), notify, recover)
        sleep.assert_any_await(91)
        notify.assert_called_once()
        recover.assert_awaited_once()
        self.assertEqual(probe.await_count, 7)
        self.assertIn("нет ответа", main.HEALTH.summary())

    async def test_private_admin_fallback_same_recipient(self):
        with patch.object(main, "_admin_sender", None), patch.object(main, "ADMIN_BOT_TOKEN", "first"):
            self.http.side_effect = [SimpleNamespace(status_code=403), SimpleNamespace(status_code=200)]
            self.assertTrue(main.sync_send_admin_message("test"))
            self.assertEqual(self.http.call_count, 2)
            for request in self.http.call_args_list:
                self.assertEqual(request.kwargs["json"]["chat_id"], "123")

    async def test_admin_unknown_delivery_does_not_retry(self):
        self.http.side_effect = main.requests.exceptions.ReadTimeout()
        self.assertIsNone(main.sync_send_admin_message("test"))
        self.http.assert_called_once()

    async def test_read_only_publisher_probe(self):
        identity = SimpleNamespace(status_code=200, json=lambda: {"result": {"id": 12, "username": "demo"}})
        member = SimpleNamespace(status_code=200, json=lambda: {"result": {"can_post_messages": True}})
        with patch.object(main.requests, "get", side_effect=[identity, member] * 4) as get, patch.object(main, "log_msg") as log:
            main.check_publishers()
        self.assertEqual(get.call_count, 8)
        self.assertEqual(str(log.call_args_list).count("can_post=True"), 4)
        self.http.assert_not_called()

    async def test_reexec(self):
        with patch.object(main, "ADMIN_CHAT_ID", ""), patch("os.execv") as replace, patch.dict(os.environ):
            await main.recover_connection(0)
            replace.assert_called_once()
            self.assertEqual(os.environ["RADAR_RECOVERING"], "1")

    async def test_model_retry_and_log_redaction(self):
        models = main.ai_client.aio.models
        models.generate_content = AsyncMock(side_effect=[
            asyncio.TimeoutError(), OSError("private"), SimpleNamespace(text="ИГНОР")
        ])
        with patch("asyncio.sleep", new_callable=AsyncMock) as sleep, patch.object(main, "log_msg") as log:
            answer = await self.process("Тест", "locatorru", ["KURSK"])
        self.assertEqual(answer, "ИГНОР")
        self.assertEqual(sleep.await_count, 2)
        self.assertNotIn("private", str(log.call_args_list))

    async def test_model_unauthorized(self):
        error = main.APIError(403, {"error": {"message": "private"}})
        models = main.ai_client.aio.models
        models.generate_content = AsyncMock(side_effect=error)
        with patch.object(main, "log_msg") as log:
            self.assertIsNone(await self.process("Тест", "locatorru", ["KURSK"]))
        models.generate_content.assert_awaited_once()
        self.assertIn("403", str(log.call_args_list))
        self.assertNotIn("private", str(log.call_args_list))

    async def test_explicit_region_warning_and_all_clear(self):
        main.ACTIVE_ALERTS.clear()
        self.msg.reply_to_message_id = None
        self.msg.text = "Курская область — ракетная опасность!"
        self.ai.return_value = "[KURSK] 🟡 " + self.msg.text
        await main.radar_handler(None, self.msg)
        self.assertEqual(main.ACTIVE_ALERTS["KURSK"]["missile"]["source"], "locatorru")
        self.msg.id += 1
        self.msg.text = "Курская область — отбой ракетной опасности!"
        self.ai.return_value = "[KURSK] 🟢 " + self.msg.text
        await main.radar_handler(None, self.msg)
        self.assertIsNone(main.ACTIVE_ALERTS["KURSK"]["missile"])
        self.assertEqual(self.http.call_count, 2)
