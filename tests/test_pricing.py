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
from autocards.models import ContractError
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
        self.star = Starvell(session, "session")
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
                self.base = body["price"]
            elif path == "/gg/v2/offers/123/options/5/variants":
                self.variants[1].update(body["variants"][0])
            elif path == "/sv/offers/lot/partial-update":
                self.star_price = body["price"]
            else:
                self.fail(path)
            return web.json_response({"data": {}})
        if path == "/gg/v2/offers/123":
            return web.json_response({"data": {"id": 123, "currency": "RUB", "price": self.base, "status": "active",
                "category": {"fee": 0.065, "payment_fee": 0.027}}})
        if path == "/gg/v2/offers/123/options":
            return web.json_response({"data": [{"id": 5, "type": "radio_button", "is_required": True,
                                              "status": "active", "variants": self.variants}]})
        if path == "/sv/offers/lot":
            return web.json_response({"publicId": "lot", "price": self.star_price})
        self.fail(path)

    async def due(self, key):
        self.store.db.execute("UPDATE price_rules SET due=0 WHERE offer=?", (key,))
        await self.pricer.tick(key)

    async def enable(self, key, margin="20", observed=None):
        plan = await self.pricer.plan(key, Decimal(margin), observed=observed)
        self.pricer.configure(plan, Decimal(margin), 900)
        await self.pricer.tick(key)
        self.assertFalse(self.changes)
        return plan

    async def test_ggsel_default_preserves_other_total_and_is_idempotent(self):
        plan = await self.enable(self.key)
        self.assertEqual(plan.target, 113)
        await self.due(self.key)
        self.assertEqual(self.changes[0], ("PATCH", "/gg/v2/offers/123", {"price": 113}))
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
        self.assertIn("33,33 ₽", plan.summary())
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
            await self.enable("lot", observed=Decimal(99))
        self.assertFalse(self.changes)

    async def test_starvell_confirm_units_and_remove(self):
        with self.assertRaises(ContractError):
            await self.enable("lot", observed=Decimal(98))
        await self.enable("lot", observed=Decimal(99))
        await self.due("lot")
        self.assertEqual(self.changes, [("POST", "/sv/offers/lot/partial-update", {"price": "10000"})])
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
