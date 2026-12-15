import asyncio
import unittest
from unittest.mock import AsyncMock

from autocards.admin import Admin
from autocards.api import ApiError, SESSION_HINT
from autocards.engine import Engine
from autocards.store import Store


class Connections(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.tg = AsyncMock()
        self.tg.owner = 1
        self.api = AsyncMock()
        self.api.profile.return_value = ("123", "public")
        self.gg = AsyncMock()
        self.gg.seller = "9"

    async def test_invalid_starvell_exits_once_and_reports_missing_ggsel(self):
        self.api.profile.side_effect = ApiError("Starvell", "/profiles/me", 403, SESSION_HINT)
        engine = Engine(self.api, self.tg, self.store, {})
        with self.assertLogs(level="INFO") as logs:
            with self.assertRaisesRegex(ValueError, "Нет доступных площадок"):
                await asyncio.wait_for(engine.run(60), timeout=1)
        self.api.profile.assert_awaited_once()
        self.assertEqual(sum("SESSION_NOT_FOUND" in line for line in logs.output), 1)
        self.assertTrue(any("GGsel" in line and "GGSEL_API_KEY" in line for line in logs.output))
        self.api.orders.assert_not_awaited()

    async def test_ggsel_continues_and_is_visible_in_menu(self):
        self.api.profile.side_effect = ApiError("Starvell", "/profiles/me", 403, SESSION_HINT)
        engine = Engine(self.api, self.tg, self.store, {}, self.gg)
        self.store.bind("ggsel:23:1=3", "sample")
        self.gg.sales.return_value = {}

        async def empty(since, products):
            yield [], None

        self.gg.chat_updates = empty
        second_poll = asyncio.Event()

        async def sales(*args, **kwargs):
            if self.gg.sales.await_count >= 2:
                second_poll.set()
            return {}

        self.gg.sales.side_effect = sales
        task = asyncio.create_task(engine.run(0.01))
        try:
            await asyncio.wait_for(second_poll.wait(), 1)
            admin = Admin(self.tg, engine)
            for value in ("/start", "Площадки", "Обновить статус"):
                message = {"from": {"id": 1}, "chat": {"type": "private", "id": 1}, "text": value}
                text, buttons = await admin.receive({"message": message})
                self.assertIn("GGsel — подключён", text)
                self.assertIn("SESSION_NOT_FOUND", text)
                if value == "/start":
                    self.assertIn("Площадки", str(buttons))
                else:
                    self.assertIn("Опрос продаж", text)
                    self.assertIn("вариантов — 1", text)
                    self.assertIn(["Объявления GGsel", "Заказы GGsel"], buttons)
            self.store.bind("other", "sample")
            text, buttons = await admin.receive({"message": message | {"text": "Объявления GGsel"}})
            self.assertIn("Отслеживаемые объявления: 1", text)
            self.assertIn("GGsel", str(buttons))
            self.assertNotIn("other", str(buttons))
            text, _ = await admin.receive({"message": message | {"text": "Заказы GGsel"}})
            self.assertIn("GGsel — подключён", text)
            self.assertNotIn("Starvell", text)
            self.api.profile.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_rejected_ggsel_and_later_expired_starvell(self):
        self.gg.check_access.side_effect = ApiError("GGsel", "apilogin", 401)
        self.store.bind("active-lot", "sample")
        self.api.orders.side_effect = ApiError("Starvell", "/orders/list", 403)
        engine = Engine(self.api, self.tg, self.store, {}, self.gg)
        engine.reviews = AsyncMock()
        with self.assertLogs(level="ERROR") as logs:
            with self.assertRaisesRegex(ValueError, "Нет доступных площадок"):
                await asyncio.wait_for(engine.run(60), 1)
        self.assertEqual(len(logs.output), 2)
        self.gg.check_access.assert_awaited_once()
        self.gg.sales.assert_not_awaited()
        self.api.orders.assert_awaited_once()

    async def test_transient_error_retries(self):
        self.api.profile.side_effect = [ApiError("Starvell", "/profiles/me", 502), ("123", "public")]
        self.store.bind("active-lot", "sample")
        self.api.orders.side_effect = ApiError("Starvell", "/orders/list", 401)
        engine = Engine(self.api, self.tg, self.store, {})
        with self.assertLogs(level="WARNING"):
            with self.assertRaisesRegex(ValueError, "Нет доступных площадок"):
                await asyncio.wait_for(engine.run(0.01), 1)
        self.assertEqual(self.api.profile.await_count, 2)

    async def test_telegram_bad_token_stops_polling(self):
        self.tg.updates.side_effect = ApiError("Telegram", "getUpdates", 401)
        engine = Engine(self.api, self.tg, self.store, {})
        with self.assertRaises(ApiError):
            await asyncio.wait_for(Admin(self.tg, engine).run(), 1)
        self.tg.updates.assert_awaited_once()
