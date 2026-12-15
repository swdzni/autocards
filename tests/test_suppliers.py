import asyncio
from dataclasses import replace
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from autocards.admin import Admin
from autocards.api import ApiError
from autocards.engine import Engine
from autocards.fulfillment import Fulfillment
from autocards.models import Order
from autocards.plugins.suppliers import AppRoute, DPGame, FazerCards
from autocards.plugins.suppliers.base import CatalogEntry, SupplierError, Unavailable
from autocards.store import Store


class Suppliers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.respond)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        self.providers = {}
        for cls in (DPGame, AppRoute, FazerCards):
            obj = cls(session, "https://example.test", "fixture")
            obj.base = str(server.make_url("/")).rstrip("/")
            self.providers[obj.name] = obj
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state"
        self.order = Order("sale1", "A1", "user2", "Alice", "Steam", "Gift card", "lot1", 23000,
                           1700000000, "CREATED", "c2", None, None, 2)
        self.skus = {"dpgame": "42", "fazercards": "steam/card-us", "approute": "steam/us"}
        self.api = AsyncMock()
        self.tg = AsyncMock()
        self.tg.owner = 123
        self.tg.offer.return_value = 555
        self.api.chats.return_value = {"user2": {"c2"}}
        self.price = "9.875"
        self.stock = 2
        self.charges = []
        self.reads = []
        self.simulate_timeout = False
        self.pending_dp = False
        self.available = "25.10"
        self.rejection = None
        self.by_reference = []
        self.boot()
        for name, sku in self.skus.items():
            self.store.db.execute("INSERT INTO supplier_items(offer,provider,sku) VALUES('lot1',?,?)", (name, sku))

    def boot(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.engine = Engine(self.api, self.tg, self.store, {})
        self.engine.seller = "1"
        self.engine.details = AsyncMock(return_value=self.order)
        self.flow = self.engine.fulfillment = Fulfillment(self.engine, self.providers)
        self.admin = Admin(self.tg, self.engine)

    async def respond(self, request):
        self.assertEqual(request.headers["X-API-Key"], "fixture")
        path = request.path
        if request.method == "POST":
            self.charges.append((path, await request.json(), request.headers.get("Idempotency-Key")))
            if self.simulate_timeout:
                return web.Response(status=502)
        else:
            self.reads.append((path, dict(request.query)))
        position = {"id": 42, "price": self.price, "products_available": self.stock, "fulfillment_type": "auto"}
        if path == "/api/store/catalog":
            self.assertIn(request.query["q"], ("Roblox", "50"))
            rows = [{"id": n, "name": f"{amount} Robux", "category": {"name": "Roblox"},
                     "region": {"name_en": "Global"}} for n, amount in [(42, 50), (43, 500)]]
            data = {"success": True, "positions": rows, "total": len(rows)}
        elif path == "/giftcards":
            data = {"ok": True, "items": [{"category_id": "steam", "name": "Roblox Global"}],
                    "meta": {"has_more": False}}
        elif path == "/api/v1/accounts":
            data = {"statusCode": 0, "data": {"items": [{"currency": "USD", "balance": 500, "available": self.available}]}}
        elif path == "/api/v1/services":
            data = {"statusCode": 0, "data": {"items": [{"type": "voucher", "id": "steam", "name": "Roblox Global"}]}}
        elif path == "/api/profile/me":
            data = {"success": True, "user": {"balance": "12.375"}}
        elif path == "/api/store/positions/42":
            data = {"success": True, "position": position}
        elif path == "/api/store/positions/purchase":
            data = {"success": True, "order_id": "dp-8", "purchase": {"id": 8, "position": position,
                    "quantity": 2, "products": [] if self.pending_dp else ["dp1", "dp2"]}}
        elif path == "/api/orders/dp-8":
            data = {"success": True, "order_id": "dp-8", "status": "completed", "items": [
                {"position_id": 42, "quantity": 2, "status": "completed", "products": ["dp1", "dp2"]}]}
        elif path == "/giftcards/cards":
            self.assertEqual(request.query["category_id"], "steam")
            data = {"ok": True, "category_id": "steam", "offers": [{"card_id": "card-us", "stock": self.stock,
                    "min_order_quantity": 1, "max_order_quantity": 3, "price_usd": self.price, "name": "50 Robux"},
                    {"card_id": "card-500", "name": "500 Robux", "stock": 10, "price_usd": "8",
                     "min_order_quantity": 1, "max_order_quantity": 10}]}
        elif path == "/giftcards/order":
            data = {"ok": True, "order": {"kind": "gift_card", "id": "ord-12", "status": "processing"}}
        elif path == "/orders/ord-12":
            data = {"ok": True, "order": {"kind": "gift_card", "id": "ord-12", "status": "completed", "cards": ["fz1", "fz2"]}}
        elif path == "/api/v1/services/steam":
            item = {"id": "us", "inStock": self.stock, "price": self.price, "currency": "USD"}
            data = {"statusCode": 0, "data": {"id": "steam", "type": "voucher", "items": [item | {"name": "50 Robux"},
                        {"id": "large", "name": "500 Robux"}]}}
        elif path == "/api/v1/orders" and request.method == "POST":
            if self.rejection is not None:
                return web.json_response(self.rejection, status=422)
            return web.json_response({"statusCode": 1, "data": {"orderId": "ar-5", "status": "IN_PROGRESS"}}, status=202)
        elif path == "/api/v1/orders" and "referenceId" in request.query:
            self.assertNotIn("unhide", request.query)
            data = {"statusCode": 0, "data": {"page": {"items": self.by_reference, "hasNext": False}}}
        elif path == "/api/v1/orders":
            self.assertEqual(request.query["orderId"], "ar-5")
            revealed = request.query.get("unhide") == "true"
            item = {"orderId": "ar-5", "status": "completed", "itemId": "us", "quantity": 2,
                    "vouchers": [{"pin": p if revealed else "****", "serialNumber": "hidden-serial"} for p in ("ar1", "ar2")]}
            data = {"statusCode": 0, "data": {"page": {"items": [item]}}}
        else:
            self.fail(path)
        return web.json_response(data)

    async def prompt(self):
        await self.engine.accept(self.order)
        return self.tg.offer.await_args.args[1]

    async def select(self, name):
        buttons = await self.prompt()
        self.assertEqual(len(buttons), 4)
        self.assertEqual(buttons[-1][0]["text"], "Отменить")
        button = next(row[0] for row in buttons if row[0]["text"].startswith(name))
        self.assertIn("$19.75", button["text"])
        callback = {"id": "query", "from": {"id": 123}, "message": {"chat": {"type": "private", "id": 123}},
                    "data": button["callback_data"]}
        await self.admin.callback(callback | {"from": {"id": 10}})
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")
        await self.admin.callback(callback)
        await self.admin.callback(callback)
        return button["callback_data"]

    async def completed(self, name):
        await self.select(name)
        await self.engine.accept(self.order)
        row = self.flow.row("sale1")
        if row["stage"] == "waiting":
            self.store.db.close()
            self.boot()
            await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["stage"], "done")
        await self.engine.accept(self.order)
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(self.api.send.await_count, 2)
        self.assertTrue(all(c.args[0] == "c2" for c in self.api.send.await_args_list))
        return self.charges[0]

    async def test_dp_instant(self):
        path, body, key = await self.completed("dpgame")
        self.assertEqual((path, body, key), ("/api/store/positions/purchase", {"position_id": 42, "quantity": 2}, None))

    async def test_dp_delayed(self):
        self.pending_dp = True
        await self.completed("dpgame")
        self.assertIn(("/api/orders/dp-8", {}), self.reads)

    async def test_fazer(self):
        path, body, key = await self.completed("fazercards")
        self.assertEqual(key, self.flow.row("sale1")["reference"])
        self.assertEqual(body, {"category_id": "steam", "card_id": "card-us", "quantity": 2})

    async def test_approute(self):
        path, body, key = await self.completed("approute")
        self.assertEqual(body["referenceId"], self.flow.row("sale1")["reference"])
        self.assertEqual(body["orders"], [{"denominationId": "us", "quantity": 2, "isLongOrder": False, "fields": []}])
        self.assertIn(("/api/v1/orders", {"orderId": "ar-5", "unhide": "true"}), self.reads)
        text = self.api.send.await_args.args[2]
        self.assertTrue(text.startswith("Код 2 из 2\n\nar2\n\n"))
        self.assertNotIn("hidden-serial", text)
        self.assertNotIn("S/N", text)

    async def test_approute_low_available_balance(self):
        self.available = "0.4677"
        self.price = "0.5355"
        self.store.put("supplier_mode", "auto")
        self.store.put("default_supplier", "approute")
        buttons = await self.prompt()
        self.assertNotIn("approute", str(buttons))
        self.assertIn("dpgame", str(buttons))
        self.assertIn("не хватает $0.6033", self.tg.offer.await_args.args[0])
        self.assertFalse(self.charges)
        await self.owner_menu("Плагины")
        preview, _ = await self.owner_menu("AppRoute")
        self.assertIn("Баланс AppRoute: 0,4677 USD", preview)

    async def test_approute_balance_changes_after_click(self):
        old = await self.select("approute")
        self.available = "1.5"
        await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")
        self.assertNotIn("approute", str(await self.prompt()))
        self.flow.choose(old)
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")
        self.assertFalse(self.charges)

    async def test_approute_decline_manual_recovery(self):
        self.rejection = {"statusCode": 10, "traceId": "test-123", "statusMessage": "private"}
        token = await self.select("approute")
        await self.engine.accept(self.order)
        old = self.flow.row("sale1")
        self.assertEqual(old["stage"], "hold")
        self.assertIn("недостаточно средств", old["reason"])
        self.assertIn("test-123", old["reason"])
        self.assertNotIn("private", old["reason"])
        self.assertEqual(old["reference"], old["rejected_reference"])
        self.store.db.close()
        self.boot()
        self.store.put("supplier_mode", "auto")
        self.store.put("default_supplier", "dpgame")
        await self.owner_menu("Настройки выдачи")
        _, buttons = await self.owner_menu("Журнал закупок")
        action = buttons[0][0]
        self.assertIn("Сверить", action)
        self.by_reference = [{"orderId": "already-exists"}]
        text, _ = await self.owner_menu(action)
        self.assertIn("заблокирована", text)
        self.assertEqual(self.flow.row("sale1")["stage"], "hold")
        self.by_reference = []
        self.engine.details.return_value = replace(self.order, status="REFUND")
        await self.owner_menu("Журнал закупок")
        text, _ = await self.owner_menu(action)
        self.assertIn("недоступен", text)
        self.engine.details.return_value = self.order
        await self.owner_menu("Журнал закупок")
        text, _ = await self.owner_menu(action)
        self.assertIn("До вашего выбора", text)
        self.assertIn(("/api/v1/orders", {"referenceId": old["reference"]}), self.reads)
        self.assertNotEqual(self.flow.row("sale1")["reference"], old["reference"])
        self.tg.offer.return_value = 556
        await self.engine.accept(self.order)
        self.flow.choose(token)
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")
        self.assertEqual(len(self.charges), 1)
        await self.select_current("dpgame")
        await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["stage"], "done")
        self.assertEqual(len(self.charges), 2)

    async def test_approute_unknown_error_stays_blocked(self):
        self.rejection = {"statusCode": 99, "data": {"pin": "private"}}
        await self.select("approute")
        await self.engine.accept(self.order)
        row = self.flow.row("sale1")
        self.assertIsNone(row["rejected_reference"])
        self.assertNotIn("private", row["reason"])
        await self.flow.reopen_approute("sale1", row["reference"])
        self.assertEqual(self.flow.row("sale1")["stage"], "hold")
        self.assertEqual(len(self.charges), 1)

    async def test_requote_then_cancel(self):
        stale = await self.select("dpgame")
        self.price = "12"
        await self.engine.accept(self.order)
        await self.prompt()
        self.flow.choose(stale)
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")
        await self.select_current("dpgame")
        self.engine.details.return_value = replace(self.order, status="REFUND")
        await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["stage"], "cancelled")
        self.assertFalse(self.charges)

    async def select_current(self, name):
        row = self.flow.row("sale1")
        self.flow.choose(f"buy:{row['id']}:{row['revision']}:{name}")

    async def test_ambiguous_purchase_survives_restart(self):
        self.simulate_timeout = True
        await self.select("dpgame")
        await self.engine.accept(self.order)
        self.store.db.close()
        self.boot()
        await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["stage"], "hold")
        self.assertEqual(len(self.charges), 1)
        self.api.send.assert_not_awaited()

    async def test_cheapest_auto_uses_available_total(self):
        for action in ("Настройки выдачи", "Основной поставщик", "Самый дешёвый",
                       "Режим выдачи", "Авто у основного"):
            await self.owner_menu(action)
        self.store.put("auto_since", self.order.created-1)
        self.providers["approute"].quote = AsyncMock(return_value=Decimal("3"))
        self.available = "2"
        self.providers["dpgame"].quote = AsyncMock(return_value=Decimal("4"))
        await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["provider"], "dpgame")
        self.providers["approute"].quote.assert_awaited_once_with("steam/us", 2)
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(self.charges[0][0], "/api/store/positions/purchase")

    async def test_legacy_instruction_blocks_debit_until_shortened(self):
        await self.select("dpgame")
        self.store.put("instruction", "🙂" * 460)
        for _ in range(2):
            await self.engine.accept(self.order)
        self.assertFalse(self.charges)
        self.assertEqual(self.flow.row("sale1")["stage"], "selected")
        self.assertEqual(sum("Сократите" in args.args[0] for args in self.tg.send.await_args_list), 1)
        self.store.put("instruction", "Спасибо!")
        await self.engine.accept(self.order)
        self.assertEqual(len(self.charges), 1)
        self.assertIn("Спасибо!", self.api.send.await_args.args[2])

    async def test_auto_and_instruction(self):
        self.store.put("supplier_mode", "auto")
        self.store.put("auto_since", self.order.created-1)
        self.store.put("default_supplier", "dpgame")
        self.store.put("instruction", "Отзыв о заказе {order}")
        await self.engine.accept(self.order)
        self.tg.offer.assert_not_awaited()
        self.assertIn("Отзыв о заказе A1", self.api.send.await_args.args[2])
        self.assertIsNone(self.flow.row("sale1")["delivery"])

    async def test_out_of_stock(self):
        self.stock = 1
        for name, provider in self.providers.items():
            with self.assertRaises(Unavailable):
                await provider.quote(self.skus[name], 2)
        self.assertEqual([r[0]["text"] for r in await self.prompt()], ["Отменить"])
        self.assertFalse(self.charges)

    async def test_ambiguous_chat(self):
        await self.select("dpgame")
        self.api.chats.return_value = {"user2": {"other", "c2"}}
        await self.engine.accept(self.order)
        self.assertFalse(self.charges)

    async def test_click_during_repricing(self):
        await self.prompt()
        row = self.flow.row("sale1")
        entered = asyncio.Event()
        resume = asyncio.Event()
        async def quote(sku, quantity):
            entered.set()
            await resume.wait()
            return Decimal("99")
        self.providers["dpgame"].quote = quote
        cycle = asyncio.create_task(self.engine.accept(self.order))
        await entered.wait()
        self.flow.choose(f"buy:{row['id']}:{row['revision']}:dpgame")
        resume.set()
        await cycle
        self.assertFalse(self.charges)
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")

    async def test_delivery_interrupted_after_first_code(self):
        await self.select("dpgame")
        self.api.send.side_effect = [None, ApiError("Starvell", "/v1/messages/send", 502)]
        await self.engine.accept(self.order)
        self.store.db.close()
        self.boot()
        await self.engine.accept(self.order)
        row = self.flow.row("sale1")
        self.assertEqual((row["stage"], row["sent"]), ("hold", 1))
        self.assertEqual(self.api.send.await_count, 2)
        self.assertEqual(len(self.charges), 1)

    async def test_supplier_menu(self):
        def click(text):
            return self.admin.handle({"message": {"from": {"id": 123}, "chat": {"type": "private", "id": 123}, "text": text}})
        for text in ("Плагины", "FazerCards", "Привязать объявление", "https://starvell.com/offers/lot2 cat/card", "Подтвердить привязку",
                     "Настройки выдачи", "Основной поставщик", "FazerCards", "Режим выдачи", "Авто у основного",
                     "Инструкция покупателю", "Отзыв для {order}"):
            click(text)
        self.assertEqual(self.store.get("default_supplier"), "fazercards")
        self.assertEqual(self.store.get("supplier_mode"), "auto")
        self.assertEqual(self.store.get("instruction"), "Отзыв для {order}")
        self.assertEqual(self.flow.mappings("lot2"), {"fazercards": "cat/card"})
        for text in ("Плагины", "FazerCards", "Отвязать объявление", "https://starvell.com/offers/lot2"):
            click(text)
        self.assertFalse(self.flow.mappings("lot2"))

    async def test_catalog_binding_for_all_three_suppliers(self):
        async def click(text, sender=123):
            return await self.admin.receive({"message": {"from": {"id": sender}, "chat": {"type": "private", "id": 123},
                                                         "text": text}})
        for provider in self.providers:
            with self.subTest(provider=provider):
                for value in ("Плагины", {"dpgame":"DPGame", "fazercards":"FazerCards", "approute":"AppRoute"}[provider], "Привязать объявление", "https://starvell.com/offers/roblox-50"):
                    await click(value)
                self.assertIsNone(await click("Roblox", sender=789))
                _, buttons = await click("Roblox")
                if provider != "dpgame":
                    await click(buttons[0][0])
                _, buttons = await click("50")
                self.assertIn("50 Robux", buttons[0][0])
                self.assertNotIn("500 Robux", str(buttons))
                preview, _ = await click(buttons[0][0])
                self.assertIn("roblox-50", preview)
                self.assertIn("Закупка 1 кода: 9,875 USD", preview)
                if provider == "dpgame":
                    self.assertIn("Баланс DPGame: 12,375 USD", preview)
                    self.assertIn("После покупки 1 кода останется: 2,5 USD", preview)
                    self.price = "15"
                    updated, _ = await click("Обновить данные")
                    self.assertIn("не хватает: 2,625 USD", updated)
                    self.price = "9.875"
                self.assertNotIn(provider, self.flow.mappings("roblox-50"))
                await click("Подтвердить привязку")
        self.assertEqual(self.flow.mappings("roblox-50"), self.skus)
        self.assertFalse(self.charges)
        labels = [r[0] for r in self.store.db.execute("SELECT label FROM supplier_items WHERE offer='roblox-50'")]
        self.assertTrue(all("50 Robux" in label for label in labels))

    async def owner_menu(self, text):
        return await self.admin.receive({"message": {"from": {"id": 123}, "chat": {"type": "private", "id": 123},
                                                     "text": text}})

    async def test_listing_directory_and_bulk_binding(self):
        click = self.owner_menu
        self.store.bind("lot1", "demo")
        self.store.bind("module-only", "demo")
        text, buttons = await click("Объявления")
        self.assertIn("Отслеживаемые объявления: 2", text)
        text, _ = await click(buttons[0][0])
        for line in ("lot1", "Модуль demo — привязан", "DPGame", "AppRoute", "FazerCards"):
            self.assertIn(line, text)
        await click("Объявления")
        await click("Добавить объявление")
        await click("https://starvell.com/offers/cart50")
        await click("Подобрать товары")
        text, buttons = await click("Roblox / 50 Robux Global")
        self.assertEqual(text.count("50 Robux"), 3)
        self.assertNotIn("500 Robux", text)
        self.assertEqual(text.count("9,875 USD"), 3)
        self.assertIn("Баланс DPGame: 12,375 USD", text)
        self.assertFalse(self.store.is_bound("cart50"))
        await click("Привязать найденные")
        self.assertEqual(self.flow.mappings("cart50"), self.skus)
        self.store.db.close()
        self.boot()
        text, buttons = await click("Объявления")
        self.assertIn("Отслеживаемые объявления: 3", text)
        await click(buttons[0][0])
        await click("FazerCards")
        await click("Удалить привязку")
        await click("К объявлению")
        self.assertEqual(self.flow.mappings("cart50"), self.skus)
        await click("FazerCards")
        await click("Удалить привязку")
        await click("Да, удалить")
        self.assertEqual(set(self.flow.mappings("cart50")), {"approute", "dpgame"})
        await click("Подобрать товары")
        text, _ = await click("Roblox / 50 Robux Global")
        self.assertIn("FazerCards", text)
        self.assertNotIn("AppRoute", text)
        self.assertNotIn("DPGame", text)
        await click("Привязать найденные")
        self.assertEqual(self.flow.mappings("cart50"), self.skus)
        await click("FazerCards")
        await click("Заменить товар")
        _, categories = await click("Roblox")
        _, variants = await click(categories[0][0])
        await click(variants[1][0])
        await click("Подтвердить привязку")
        self.assertEqual(self.flow.mappings("cart50"), self.skus | {"fazercards": "steam/card-500"})
        self.assertFalse(self.charges)

    async def test_listing_partial_matches_and_removing_last_binding(self):
        click = self.owner_menu
        for value in ("Объявления", "Добавить объявление", "https://starvell.com/offers/cart50", "Подобрать товары"):
            await click(value)
        self.providers["dpgame"].search = AsyncMock(return_value=[
            CatalogEntry("11", "Roblox · 50 Robux · Russia"), CatalogEntry("12", "Roblox · 50.5 Robux · US")])
        self.providers["fazercards"].search = AsyncMock(side_effect=SupplierError("offline"))
        text, buttons = await click("Roblox / 50 Robux US")
        self.assertNotIn(["Привязать найденные"], buttons)
        self.assertIn("каталог недоступен", text)
        self.assertFalse(self.store.is_bound("cart50"))
        self.providers["dpgame"].search.return_value = [
            CatalogEntry("11", "Roblox · 50 Robux · Global"), CatalogEntry("12", "Roblox · 50 Robux · Global")]
        await click("Изменить запрос")
        text, _ = await click("Roblox / 50 Robux Global")
        self.assertIn("несколько вариантов", text)
        await click("Привязать найденные")
        self.assertEqual(self.flow.mappings("cart50"), {"approute": "steam/us"})
        await click("AppRoute")
        await click("Удалить привязку")
        await click("Да, удалить")
        self.assertFalse(self.store.is_bound("cart50"))
        text, buttons = await click("Объявления")
        self.assertIn("Отслеживаемые объявления: 1", text)
        self.assertNotIn("cart50", str(buttons))
        self.assertFalse(self.charges)

    async def test_unconfigured_plugin_card(self):
        del self.providers["approute"]
        def click(text):
            return self.admin.handle({"message": {"from": {"id": 123}, "chat": {"type": "private", "id": 123}, "text": text}})
        _, buttons = click("Плагины")
        self.assertIn(["DPGame"], buttons)
        self.assertIn(["AppRoute · не подключён"], buttons)
        text, actions = click("AppRoute · не подключён")
        self.assertIn("APPROUTE_API_KEY", text)
        self.assertNotIn(["Привязать объявление"], actions)
        self.assertIn(["Отвязать объявление"], actions)
        self.assertNotIn("lot-A1", text)

    async def test_unbinding_retires_selection_and_rebinding_requires_new_quote(self):
        old_token = await self.select("dpgame")
        self.store.db.execute("DELETE FROM supplier_items")
        await self.flow.reconcile({})
        self.assertEqual(self.flow.row("sale1")["stage"], "unbound")
        self.store.db.execute("INSERT INTO supplier_items(offer,provider,sku) VALUES ('lot1','dpgame','42')")
        await self.engine.accept(self.order)
        self.flow.choose(old_token)
        self.assertEqual(self.flow.row("sale1")["stage"], "offers")
        self.assertFalse(self.charges)

    async def test_unbinding_after_charge_surfaces_order_for_review(self):
        await self.select("fazercards")
        await self.engine.accept(self.order)
        self.assertEqual(self.flow.row("sale1")["stage"], "waiting")
        self.store.db.execute("DELETE FROM supplier_items")
        await self.flow.reconcile({})
        self.assertEqual(self.flow.row("sale1")["stage"], "hold")
        self.assertEqual(len(self.charges), 1)

    async def test_offer_card_updates_through_restart(self):
        await self.select("fazercards")
        await self.engine.accept(self.order)
        await self.flow.reconcile({self.order.id})
        mid, text = self.tg.edit_card.await_args.args
        self.assertEqual(mid, 555)
        self.assertIn("Ожидаем коды", text)
        self.store.db.close()
        self.boot()
        await self.engine.accept(self.order)
        self.tg.edit_card.side_effect = [ApiError("Telegram", "editMessageText", 502), None]
        await self.flow.reconcile(set())
        await self.flow.reconcile(set())
        await self.flow.reconcile(set())
        self.assertEqual(self.tg.edit_card.await_count, 3)
        mid, text = self.tg.edit_card.await_args.args
        self.assertEqual(mid, 555)
        for label in ("#A1", "Успешная выдача", "2 из 2"):
            self.assertIn(label, text)
        self.assertNotIn("fz1", text)
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(self.api.send.await_count, 2)

    async def test_click_on_completed_legacy_card(self):
        token = await self.select("dpgame")
        await self.engine.accept(self.order)
        self.store.db.execute("DELETE FROM purchase_cards")
        self.store.db.execute("UPDATE purchases SET receipt_title=NULL")
        callback = {"id": "legacy", "from": {"id": 123}, "data": token,
                    "message": {"chat": {"type": "private", "id": 123}, "message_id": 88,
                                "text": "#A1 · Alice\nВыберите поставщика. Цена в USD за весь заказ."}}
        await self.admin.callback(callback)
        await self.flow.reconcile(set())
        mid, text = self.tg.edit_card.await_args.args
        self.assertEqual(mid, 88)
        self.assertIn("Успешная выдача", text)
        self.assertNotIn("Выберите поставщика", text)
        self.assertEqual(len(self.charges), 1)
        self.assertEqual(self.api.send.await_count, 2)

    async def test_auto_delivery_receipt_without_card(self):
        self.store.put("supplier_mode", "auto")
        self.store.put("default_supplier", "dpgame")
        await self.engine.accept(self.order)
        self.tg.send.reset_mock()
        await self.flow.reconcile(set())
        await self.flow.reconcile(set())
        self.tg.send.assert_awaited_once()
        self.assertIn("Успешная выдача", self.tg.send.await_args.args[0])
        self.assertEqual(len(self.charges), 1)

    async def test_history_keeps_order_after_unbinding(self):
        await self.select("dpgame")
        await self.engine.accept(self.order)
        self.store.unbind_supplier("lot1", "dpgame")
        self.store.db.execute("UPDATE purchases SET receipt_title=NULL")
        self.store.db.execute("DELETE FROM purchase_cards")
        _, buttons = await self.owner_menu("Заказы")
        detail, _ = await self.owner_menu(buttons[0][0])
        for value in ("Starvell · #A1", "Gift card × 2", "К зачислению · 230,00 ₽", "DPGame", "Закупка · $"):
            self.assertIn(value, detail)

    async def test_legacy_numeric_buyer_keeps_purchase_reference(self):
        await self.select("dpgame")
        self.pending_dp = True
        await self.engine.accept(self.order)
        row = self.flow.row("sale1")
        self.assertEqual(row["stage"], "waiting")
        self.store.put("seller", "old")
        self.store.put("starvell_public_id", self.engine.seller)
        self.store.db.execute("UPDATE purchases SET buyer='123' WHERE oid='sale1'")
        await self.engine.accept(self.order)
        updated = self.flow.row("sale1")
        self.assertEqual(updated["reference"], row["reference"])
        self.assertEqual(updated["buyer"], self.order.buyer_id)
        self.assertEqual(updated["stage"], "done")
        self.assertEqual(len(self.charges), 1)
