import asyncio
import time
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from autocards.admin import Admin
from autocards.api import Starvell, Telegram
from autocards.engine import Engine
from autocards.fulfillment import Fulfillment
from autocards.ggsel import GGsel
from autocards.models import ContractError, Order
from autocards.pricing import target_price
from autocards.store import Store


class Pricing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.respond)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.tg = Telegram(session, "private", 9)
        self.tg.http.base = str(server.make_url("/tg/"))
        self.gg = GGsel(session, "1", "fixture")
        self.gg.base = str(server.make_url("/gg"))
        self.star = Starvell(session, "stv_test")
        self.star.http.base = str(server.make_url("/sv"))
        self.engine = Engine(self.star, self.tg, self.store, {}, self.gg, Decimal(80))
        self.supplier = AsyncMock()
        self.supplier.quote.return_value = Decimal("1.00")
        self.supplier.balance.return_value = Decimal(10)
        self.engine.fulfillment = Fulfillment(self.engine, {"dpgame": self.supplier})
        self.admin = Admin(self.tg, self.engine)
        self.pricer = self.engine.pricer
        self.key = "ggsel:123:5=6"
        self.other = "ggsel:123:5=7"
        self.star_price = "9900"
        self.base = 90
        self.changes = []
        self.telegram = []
        self.reject = False
        self.variants = [
            {"id": 6, "is_default": True, "price": 0, "impact_type": "increase", "discount_type": "fixed", "status": "active"},
            {"id": 7, "is_default": False, "price": 100, "impact_type": "increase", "discount_type": "fixed", "status": "active"}]
        for key in (self.key, self.other, "lot"):
            self.store.bind_suppliers(key, [("dpgame", "42", "Roblox")])

    async def respond(self, request):
        path = request.path
        if path.startswith("/tg/"):
            self.telegram.append((path, await request.json()))
            return web.json_response({"ok": True, "result": {"message_id": 45}})
        if request.method != "GET":
            body = await request.json()
            self.changes.append((request.method, path, body))
            if self.reject:
                return web.Response(status=502)
            if path == "/gg/v2/offers/123":
                if getattr(self, "patch_error", None):
                    if getattr(self, "external_edit", False):
                        self.variants[1]["price"] = 88
                    return web.json_response({"errors": {"currency": ["Проверьте валюту"]},
                                              "token": "private-data"}, status=self.patch_error)
                self.base = body["price"]
            elif path == "/gg/v2/offers/123/options/5/variants":
                self.variants[1].update(body["variants"][0])
            elif path == "/sv/v1/offers/partial-update":
                self.star_price = body["price"]
                return web.Response(status=200)
            else:
                self.fail(path)
            return web.json_response({"data": {}})
        if path == "/gg/v2/offers/123":
            return web.json_response({"data": {"id": 123, "currency": "RUB", "price": self.base, "status": "active",
                "category": {"fee": 0.065, "payment_fee": 0.027}}})
        if path == "/gg/v2/offers/123/options":
            return web.json_response({"data": [{"id": 5, "type": "radio_button", "is_required": True,
                                              "status": "active", "variants": self.variants}]})
        self.fail(path)

    async def due(self, key):
        self.store.db.execute("UPDATE price_rules SET due=0 WHERE offer=?", (key,))
        await self.pricer.tick(key)

    async def enable(self, key, margin="20"):
        plan = await self.pricer.plan(key, Decimal(margin))
        self.pricer.configure(plan, Decimal(margin), 900)
        self.assertLessEqual(self.pricer.rule(key)[3], time.time())
        self.assertFalse(self.changes)
        return plan

    async def test_ggsel_default_preserves_other_total_and_is_idempotent(self):
        plan = await self.enable(self.key)
        self.assertEqual(plan.target, 113)
        await self.due(self.key)
        self.assertEqual(self.changes[0], ("PATCH", "/gg/v2/offers/123", {"price": 113, "currency": "RUB"}))
        self.assertEqual(self.changes[1][0], "POST")
        self.assertEqual(self.base + self.variants[1]["price"], 190)
        await self.due(self.key)
        self.assertEqual(len(self.changes), 2)
        self.supplier.purchase.assert_not_awaited()

    async def test_variant_only_does_not_change_base(self):
        await self.enable(self.other)
        await self.due(self.other)
        self.assertEqual(self.base, 90)
        self.assertEqual(self.variants[1]["price"], 23)
        self.assertEqual(self.variants[1]["id"], 7)
        self.assertEqual(len(self.changes), 1)

    async def test_lowering_base_preserves_sibling(self):
        self.supplier.quote.return_value = Decimal("0.5")
        await self.enable(self.key)
        await self.due(self.key)
        self.assertEqual([x[0] for x in self.changes], ["POST", "PATCH"])
        self.assertEqual(self.base + self.variants[1]["price"], 190)

    async def test_unknown_write_is_paused(self):
        await self.enable(self.other)
        self.reject = True
        await self.due(self.other)
        await self.due(self.other)
        self.assertEqual(self.pricer.rule(self.other)[1], 0)
        self.assertEqual(len(self.changes), 1)
        self.assertIn("остановлена", self.telegram[-1][1]["text"])
        self.assertIn("502", self.telegram[-1][1]["text"])

    async def test_missing_or_duplicate_default_skips_write(self):
        await self.enable(self.other)
        del self.variants[1]["is_default"]
        await self.due(self.other)
        self.variants[1]["is_default"] = True
        await self.due(self.other)
        self.assertFalse(self.changes)
        self.assertIn("номинала по умолчанию", self.pricer.rule(self.other)[4])

    async def test_disconnect_during_quote_blocks_price_change(self):
        await self.enable(self.key)
        async def disconnect(*args):
            self.engine.stopped["GGsel"].set()
            return Decimal(1)
        self.supplier.quote.side_effect = disconnect
        await self.due(self.key)
        self.assertFalse(self.changes)
        self.assertIn("Пропуск", self.pricer.rule(self.key)[4])

    async def test_card_fee_and_conversion_in_preview(self):
        self.store.put("manual_conversion", str(Decimal(90) / Decimal("1.09")))
        self.supplier.quote.return_value = Decimal("0.599")
        plan = await self.pricer.plan(self.key, Decimal(40))
        self.assertEqual(plan.target, 93)
        self.assertIn("+33,11 ₽", plan.summary())
        self.store.put("card_fee", 0)
        with self.assertRaises(ContractError):
            self.pricer.configure(plan, Decimal(40), 900)
        updated = await self.pricer.plan(self.key, Decimal(40))
        self.assertEqual(updated.target, 91)
        self.assertFalse(self.changes)

    async def test_unbound_sibling_and_missing_funds(self):
        self.store.unbind_supplier(self.other, "dpgame")
        with self.assertRaises(ContractError):
            await self.enable(self.key)
        self.supplier.balance.return_value = Decimal("0.1")
        with self.assertRaises(ContractError):
            await self.enable("lot")
        self.assertFalse(self.changes)

    async def test_starvell_rubles_and_remove(self):
        await self.enable("lot")
        await self.due("lot")
        self.assertEqual(self.changes, [("POST", "/sv/v1/offers/partial-update", {"offerId": "lot", "price": "107"})])
        self.store.unbind_supplier("lot", "dpgame")
        self.assertIsNone(self.pricer.rule("lot"))

    async def test_owner_price_flow(self):
        async def click(value):
            return await self.admin.receive({"message": {"chat": {"type": "private", "id": 9}, "from": {"id": 9}, "text": value}})
        _, buttons = await click("Объявления")
        await click(next(row[0] for row in buttons if self.other in row[0]))
        for action in ("Автоцена", "Настроить автоцену", "30%", "1 час"):
            text, _ = await click(action)
        self.assertIn("Первая запись", text)
        self.assertIsNone(self.pricer.rule(self.other))
        await click("Включить автоцену")
        self.assertEqual(self.pricer.rule(self.other)[:2], ("30", 3600))
        await click("Отключить автоцену")
        self.assertIsNone(self.pricer.rule(self.other))
        self.assertFalse(self.changes)

    async def test_inline_navigation_edit_and_replay(self):
        await self.admin.present(("Магазин\n<a>&", [["Заказы"]]))
        body = self.telegram[0][1]
        self.assertIn("&lt;a&gt;&amp;", body["text"])
        token = body["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        query = {"id": "q", "from": {"id": 9}, "data": token,
                 "message": {"chat": {"type": "private", "id": 9}, "message_id": 45}}
        await self.admin.callback(query | {"from": {"id": 11}})
        self.assertEqual(len(self.telegram), 1)
        await self.admin.callback(query)
        self.assertEqual(self.telegram[-1][0], "/tg/editMessageText")
        await self.admin.callback(query)
        self.assertIn("устарел", self.telegram[-1][1]["text"])
        self.assertEqual(len([r for r in self.telegram if r[0] == "/tg/sendMessage"]), 1)

    async def menu(self, text):
        return await self.admin.receive({"message": {"chat": {"type": "private", "id": 9}, "from": {"id": 9}, "text": text}})

    async def test_directory_callbacks_with_spaces(self):
        for key, size in [(self.key, 50), (self.other, 100)]:
            self.store.db.execute("INSERT INTO gg_listings(offer,url,title,category) VALUES(?,?,?,'Roblox')",
                                  (key, "https://ggsel.net/catalog/product/a-123", f"Roblox  · {size} Robux "))
        for size in (50, 100):
            await self.admin.present(await self.menu("Объявления"))
            token = next(t for t, label in self.admin.navigation.items() if f"{size} Robux" in label)
            await self.admin.callback({"id": "q", "from": {"id": 9}, "data": token,
                "message": {"chat": {"type": "private", "id": 9}, "message_id": 45}})
            self.assertEqual(self.admin.listings.step, "card")
            self.assertIn(f"{size} Robux", self.telegram[-1][1]["text"])

    async def test_inheritance_and_starvell_scale(self):
        await self.enable(self.other, "35")
        for value in ("Настройки выдачи", "Общая автоцена", "Настроить общую автоцену", "30%", "1 час"):
            await self.menu(value)
        self.assertIsNone(self.pricer.rule(self.key))
        await self.menu("Включить общую автоцену")
        self.assertEqual(self.pricer.rule(self.key)[:2], ("30", 3600))
        self.assertEqual(self.pricer.rule(self.other)[:2], ("35", 900))
        self.assertEqual(self.pricer.rule("lot")[1], 3600)
        _, buttons = await self.menu("Объявления Starvell")
        await self.menu(buttons[0][0])
        await self.menu("Автоцена")
        self.assertEqual(self.pricer.rule("lot")[:3], ("30", 3600, 1))
        text, _ = await self.menu("Показать расчёт цены")
        self.assertIn("122,00 ₽", text)
        self.assertFalse(self.changes)
        self.pricer.disable(self.key)
        self.pricer.set_global(40, 900)
        self.assertEqual(self.pricer.rule(self.key)[1], 0)
        self.assertEqual(self.pricer.rule("lot")[:3], ("40", 900, 1))
        self.pricer.disable(self.key, inherit=True)
        self.assertEqual(self.pricer.rule(self.key)[:2], ("40", 900))
        self.store.bind_suppliers("ggsel:456", [("dpgame", "7", "")])
        self.pricer.sync_global()
        self.assertEqual(self.pricer.origin("ggsel:456"), "global")
        self.pricer.set_global(0, 0)
        self.assertIsNone(self.pricer.rule("lot"))
        self.assertEqual(self.pricer.origin(self.other), "individual")
        self.assertFalse(self.changes)

    async def test_order_views_and_settings(self):
        for oid, stage in (("ggsel:111", "done"), ("ggsel:222", "cancelled"), ("xyz", "done")):
            self.store.db.execute("""INSERT INTO purchases(oid,reference,offer,buyer,quantity,provider,stage,remote)
                                  VALUES(?,?,?,'1',1,'dpgame',?,'remote-id')""",
                                  (oid,oid,self.key if oid.startswith("ggsel") else "lot",stage))
        text, buttons = await self.menu("Заказы GGsel")
        self.assertIn("111", text)
        self.assertNotIn("222", text)
        self.assertNotIn("xyz", text)
        self.assertNotIn("remote-id", text)
        text, _ = await self.menu(buttons[0][0])
        self.assertIn("remote-id", text)
        self.assertIn("DPGame", text)
        for action in ("Настройки выдачи", "Основной поставщик", "Самый дешёвый",
                       "🟢 Подтверждение включено"):
            _, buttons = await self.menu(action)
        self.assertIn(["🔴 Подтверждение выключено"], buttons)
        self.assertEqual(self.store.get("supplier_mode"), "auto")
        await self.menu("🔴 Подтверждение выключено")
        self.assertEqual(self.store.get("supplier_mode"), "manual")
        for action in ("Автоответы", "Команды чата", "После выдачи", "Изменить сообщение", "Спасибо!"):
            await self.menu(action)
        self.assertEqual(self.store.get("instruction"), "Спасибо!")

    async def test_changes_wake_sleeping_scheduler(self):
        self.engine.connected("GGsel")
        worker = asyncio.create_task(self.pricer.run())
        async def completed():
            for _ in range(150):
                if all(self.pricer.rule(k)[3] > time.time() for k in (self.key, self.other)):
                    return
                await asyncio.sleep(.02)
            self.fail("Проверка не запустилась сразу")
        try:
            await asyncio.sleep(.01)
            self.pricer.set_global(20, 900)
            self.assertIn("В очереди", self.pricer.timing())
            await completed()
            self.assertEqual(self.base, 113)
            text, _ = await self.menu("Обновить данные автоцены")
            self.assertIn("Последняя проверка", text)
            self.assertIn("МСК", text)
            self.assertNotIn("ещё не было", text)
            self.assertIn("Следующая", self.pricer.timing(self.other))
            writes = len(self.changes)
            self.pricer.set_global(20, 3600)
            await completed()
            self.assertEqual(writes, len(self.changes))
            self.assertGreater(self.pricer.rule(self.key)[3], time.time() + 3590)
            self.assertIn("Без изменений", self.pricer.rule(self.key)[4])
            await self.enable_now_individual()
            await completed()
            self.assertEqual(self.base + self.variants[1]["price"], 129)
            self.assertIn("МСК", self.pricer.timing(self.other))
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def enable_now_individual(self):
        plan = await self.pricer.plan(self.other, Decimal(30))
        self.pricer.configure(plan, Decimal(30), 86400)

    async def test_starvell_buyer_payment_methods_and_seller_payout(self):
        self.store.bind_suppliers("lot", [("dpgame", "269", "Roblox · 50 Robux · Global")], replace=True)
        self.store.put("manual_conversion", "96.52")
        self.supplier.quote.return_value = Decimal("0.599")
        plan = await self.enable("lot", "10")
        self.assertEqual(plan.target, 69)
        self.assertIn("64,86 ₽", plan.summary())
        self.assertIn("маржа 10,9%", plan.summary())
        self.assertIn("СБП ≈ 80,94 ₽", plan.summary())
        rule = self.pricer.rule("lot")
        _, buttons = await self.menu("Объявления Starvell")
        await self.menu(buttons[0][0])
        for value in ("Автоцена", "Цена для покупателя", "84,30 ₽"):
            text, _ = await self.menu(value)
        for part in ("84,30 ₽", "79,24 ₽", "21,42 ₽", "27,0%", "12,65 ₽", "98,89 ₽",
                     "101,41 ₽", "102,28 ₽", "103,74 ₽", "97,92 ₽"):
            self.assertIn(part, text)
        await self.menu("Комиссия Starvell")
        text, _ = await self.menu("10%")
        self.assertIn("Starvell +10%", text)
        self.assertIn("21,42 ₽", text)
        self.assertEqual(self.pricer.rule("lot"), rule)
        self.assertFalse(self.changes)
        self.assertIsNone(self.store.get("star_price/lot"))
        await self.pricer.tick("lot")
        self.assertEqual(self.star_price, "69")
        await self.menu("Комиссия Starvell")
        text, _ = await self.menu("По привязке")
        self.assertIn("Starvell +15%", text)
        self.assertEqual(self.store.get("star_price/lot"), "69")

    async def test_starvell_order_uses_seller_amount_only_once(self):
        self.store.put("manual_conversion", "96.52")
        order = Order.parse({"id": "order", "status": "COMPLETED", "buyer": {"publicId": "buyer"},
                             "offerPublicId": "lot", "createdAt": "2026-12-10T09:50:00Z",
                             "basePrice": 8430, "totalPrice": 9889, "quantity": 1}, "seller")
        self.assertIn("79,24 ₽", order.payment_summary())
        self.assertEqual(order.values()["proceeds"], "84,30 ₽")
        history = self.engine.fulfillment.history_snapshot(order, "0.599")
        self.store.db.execute("""INSERT INTO purchases(oid,reference,offer,buyer,quantity,stage,history)
            VALUES('order','ref','lot','buyer',1,'done',?)""", (history,))
        _, buttons = await self.menu("Заказы Starvell")
        text, _ = await self.menu(buttons[0][0])
        for amount in ("98,89 ₽", "14,59 ₽", "84,30 ₽", "79,24 ₽", "+21,42 ₽", "27,0%"):
            self.assertIn(amount, text)

    async def test_starvell_reuses_units_and_immediate_update(self):
        await self.enable("lot")
        await self.pricer.tick("lot")
        self.assertEqual(self.star_price, "107")
        _, buttons = await self.menu("Объявления Starvell")
        await self.menu(buttons[0][0])
        text, _ = await self.menu("Автоцена")
        self.assertIn("МСК", text)
        text, _ = await self.menu("Настроить автоцену")
        self.assertIn("Целевая маржа", text)
        await self.menu("30%")
        text, _ = await self.menu("1 час")
        self.assertIn("сразу", text)
        await self.menu("Включить автоцену")
        await self.pricer.tick("lot")
        self.assertEqual(self.star_price, "122")

    async def test_old_orders_use_same_layout_without_replaying_receipts(self):
        for oid, offer, title in (
            ("abc", "lot", None),
            ("ggsel:456", self.key, "GGsel · #456 · Amy\nRoblox × 1\nПосле комиссий: 81,72 ₽\n"
             "Закупка 0.599 USD · прибыль ≈ $0.39 · маржа 39%")):
            self.store.db.execute("""INSERT INTO purchases(oid,reference,offer,buyer,quantity,provider,stage,
                receipt_title,sent,options,delivery) VALUES(?,?,?,'1',1,'dpgame','done',?,1,
                '{"dpgame":["42","0.599"]}','PRIVATE-CODE')""", (oid,oid,offer,title))
        text, buttons = await self.menu("Заказы")
        self.assertEqual(text.count("Roblox × 1"), 2)
        for button in buttons[:2]:
            detail, _ = await self.menu(button[0])
            self.assertIn("Поставщик · DPGame", detail)
            self.assertIn("Закупка · $0.599", detail)
            self.assertNotIn("PRIVATE-CODE", detail)
            if "Starvell" in detail:
                self.assertIn("Прибыль · нет данных", detail)
            else:
                self.assertIn("Прибыль · ≈ $0.39", detail)
            await self.menu("‹ К заказам")
        self.assertIsNone(self.engine.fulfillment.row("abc")["receipt_title"])
        self.assertFalse(self.telegram)

    async def test_base_validation_failure_restores_sibling_and_requires_resume(self):
        self.supplier.quote.return_value = Decimal("0.5")
        self.pricer.set_global(20, 900)
        self.patch_error = 422
        await self.pricer.tick(self.key)
        self.assertEqual([x[0] for x in self.changes], ["POST", "PATCH", "POST"])
        self.assertEqual(self.base + self.variants[1]["price"], 190)
        status = self.pricer.rule(self.key)[4]
        self.assertIn("Проверьте валюту", status)
        self.assertIn("восстановлены", status)
        self.assertNotIn("private-data", status)
        self.assertEqual(self.pricer.rule(self.key)[1], 0)
        self.patch_error = None
        _, buttons = await self.menu("Объявления GGsel")
        await self.menu(buttons[0][0])
        _, buttons = await self.menu("Автоцена")
        self.assertIn(["Проверить и возобновить"], buttons)
        await self.menu("Проверить и возобновить")
        self.assertEqual(self.pricer.rule(self.key)[1], 0)
        await self.menu("Возобновить автоцену")
        await self.pricer.tick(self.key)
        self.assertEqual(self.pricer.rule(self.key)[1], 900)
        self.assertEqual(self.base, 57)
        self.assertEqual(self.base + self.variants[1]["price"], 190)

    async def test_no_compensation_after_external_edit(self):
        self.supplier.quote.return_value = Decimal("0.5")
        await self.enable(self.key)
        self.patch_error = 422
        self.external_edit = True
        await self.pricer.tick(self.key)
        self.assertEqual(len(self.changes), 2)
        self.assertEqual(self.variants[1]["price"], 88)
        self.assertIn("вручную", self.pricer.rule(self.key)[4])

    async def test_no_compensation_after_uncertain_patch(self):
        self.supplier.quote.return_value = Decimal("0.5")
        await self.enable(self.key)
        self.patch_error = 502
        await self.pricer.tick(self.key)
        self.assertEqual(len(self.changes), 2)
        self.assertEqual(self.pricer.rule(self.key)[1], 0)
