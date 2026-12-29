import hashlib
import json
import time
from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from autocards.admin import Admin
from autocards.engine import Engine
from autocards.fulfillment import Fulfillment
from autocards.ggsel import GGsel, parse_order
from autocards.ggsel_pricing import ListingPrice
from autocards.models import ContractError, offer_id
from autocards.plugins.suppliers.base import Receipt
from autocards.store import Store
from autocards.rates import day


URL = "https://ggsel.net/en/catalog/product/roblox-123?ref=owner"
INVOICE = {"owner": 42, "content_id": 41, "item_id": 123, "invoice_state": 3, "amount": "2.75", "profit": "2.50",
           "currency_type": "USD", "cnt_goods": "2.00", "date_pay": "2026-12-10T10:00:00Z",
           "purchase_date": "2026-12-10T09:50:00Z", "name": "Roblox", "buyer_info": {"email": "buyer@example.com"},
           "options": [{"id": 5, "user_data_id": 6}]}


class GGselIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_route("*", "/api_sellers/{path:.*}", self.respond)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        self.gg = GGsel(session, "42", "test-key")
        self.gg.base = str(server.make_url("/api_sellers"))
        self.invoice = INVOICE.copy()
        self.sale_product = {"id": 123}
        self.invoice_reads = 0
        self.sales_errors = []
        self.extra_sales = []
        self.history = []
        self.sent = {}
        self.logins = 0
        self.expired = False
        self.autoselling = False
        self.offer_price = 100
        self.category = {"title": "Подарочные карты", "fee": 0.065, "payment_fee": 0.027}
        self.options = [{"id": 5, "title_ru": "Номинал", "type": "radio_button", "is_required": True,
                         "status": "active", "variants": [
                             {"id": 6, "title_ru": "50 Robux", "status": "active", "price": 0, "is_default": True},
                             {"id": 7, "title_ru": "500 Robux", "status": "active", "price": 900,
                              "discount_type": "fixed", "impact_type": "increase"}]}]
        self.chat_order = 41
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put("ggsel_start", 1)
        self.tg = AsyncMock()
        self.tg.owner = 9
        self.tg.offer.return_value = 55
        self.engine = Engine(AsyncMock(), self.tg, self.store, {}, self.gg, Decimal(90))
        self.supplier = AsyncMock()
        self.supplier.name = "dpgame"
        self.supplier.quote.return_value = Decimal("1.2")
        self.supplier.purchase.return_value = Receipt("remote", ("code1", "code2"))
        self.flow = self.engine.fulfillment = Fulfillment(self.engine, {"dpgame": self.supplier})
        self.admin = Admin(self.tg, self.engine)
        self.addAsyncCleanup(self.close_workers)

    async def close_workers(self):
        for worker in self.engine.workers.values():
            await worker.close()

    async def respond(self, request):
        path = request.match_info["path"]
        if path.startswith("api/"):
            self.assertNotIn("Authorization", request.headers)
            if path == "api/apilogin":
                body = await request.json()
                self.assertEqual(body["seller_id"], 42)
                self.assertEqual(body["sign"], hashlib.sha256(("test-key" + body["timestamp"]).encode()).hexdigest())
                self.logins += 1
                return web.json_response({"retval": 0, "seller_id": 42, "token": "token"})
            self.assertEqual(request.query["token"], "token")
            if self.expired:
                self.expired = False
                return web.Response(status=401)
            if path == "api/seller-last-sales":
                if self.sales_errors:
                    return web.Response(status=self.sales_errors.pop())
                return web.json_response({"retval": 0, "sales": self.extra_sales + [
                    {"invoice_id": 41, "product": self.sale_product}, {"invoice_id": 41}]})
            if path == "api/purchase/info/41":
                self.invoice_reads += 1
                return web.json_response({"retval": 0, "content": self.invoice})
            self.fail(path)
        self.assertEqual(request.headers["Authorization"], "test-key")
        self.assertNotIn("token", request.query)
        if path == "v2/offers/123":
            return web.json_response({"data": {"id": 123, "title_ru": "Roblox", "is_autoselling": self.autoselling,
                                               "price": self.offer_price, "currency": "RUB", "category": self.category}})
        if path == "v2/offers/123/options":
            return web.json_response({"data": self.options})
        if path == "v2/chats":
            if "filter[order_ids]" in request.query:
                self.assertEqual(request.query["filter[order_ids]"], "41")
            return web.json_response({"data": [{"id": 90, "order_id": self.chat_order, "offer": {"id": 123},
                                                 "last_message": self.history[-1] if self.history else None}]})
        if path == "v2/chats/90/messages":
            if request.method == "POST":
                text = (await request.json())["text"]
                key = request.headers["Idempotency-Key"]
                self.assertNotIn(key, self.sent)
                self.sent[key] = text
                return web.json_response({"data": {"id": 100, "author": "seller", "text": text}}, status=201)
            before = int(request.query.get("before_id", 10000))
            after = int(request.query.get("after_id", 0))
            data = [m for m in self.history if after < m["id"] < before]
            return web.json_response({"data": data[:2] if after else data[-2:],
                                      "pagination": {"has_older_messages": not after and len(data) > 2,
                                                     "has_newer_messages": bool(after) and len(data) > 2}})
        self.fail(path)

    async def menu(self, text):
        return await self.admin.receive({"message": {"chat": {"type": "private", "id": 9}, "from": {"id": 9}, "text": text}})

    def bind(self):
        self.store.db.execute("INSERT INTO supplier_items(offer,provider,sku) VALUES ('ggsel:123:5=6','dpgame','269')")

    async def test_pricing_preview_revalidation_and_reload(self):
        self.engine.plugins["sample"] = AsyncMock()
        await self.menu("Объявления")
        await self.menu("Добавить объявление")
        _, buttons = await self.menu(URL)
        self.assertIn("без доплаты", buttons[0][0])
        self.assertIn("+900,00 ₽", buttons[1][0])
        text, _ = await self.menu(buttons[1][0])
        text, _ = await self.menu("Расчёт")
        for expected in ("1000,00 ₽", "6,50% + оплата 2,70% = 9,20%", "92,00 ₽", "908,00 ₽"):
            self.assertIn(expected, text)
        await self.menu("Модуль sample")
        self.category["fee"] = 0.073
        text, _ = await self.menu("Привязать модуль")
        self.assertIn("изменились", text)
        self.assertIn("900,00 ₽", text)
        self.assertFalse(self.store.is_bound("ggsel:123:5=7"))
        await self.menu("Модуль sample")
        await self.menu("Привязать модуль")
        self.assertTrue(self.store.is_bound("ggsel:123:5=7"))
        self.offer_price = 200
        _, buttons = await self.menu("Объявления")
        text, _ = await self.menu(buttons[0][0])
        self.assertIn("990,00 ₽", text)
        self.options[0]["variants"][1]["status"] = "hidden"
        text, buttons = await self.menu("Обновить расчёт")
        self.assertIn("Параметры GGsel изменились", text)
        self.assertNotIn(["Подобрать товары"], buttons)
        self.assertFalse(await self.gg.valid_variant("ggsel:123:5=7"))
        self.supplier.purchase.assert_not_awaited()

    async def test_multiple_variants_and_optional_parameter(self):
        self.options.append({"id": 8, "type": "check_box", "status": "active", "is_required": False,
                             "variants": [{"id": 1, "status": "active", "title_ru": "Скидка", "price": 10,
                                           "impact_type": "decrease", "discount_type": "percent"},
                                          {"id": 2, "status": "active", "title_ru": "Бонус", "price": 20,
                                           "impact_type": "increase", "discount_type": "fixed"}]})
        await self.menu("Объявления")
        await self.menu("Добавить объявление")
        _, buttons = await self.menu(URL)
        _, buttons = await self.menu(buttons[0][0])
        self.assertIn(["Без этого параметра"], buttons)
        _, buttons = await self.menu(buttons[0][0])
        await self.menu(buttons[1][0])
        text, _ = await self.menu("Применить выбранные")
        self.assertIn("110,00 ₽", text)
        self.assertIn("99,88 ₽", text)
        self.assertEqual(self.admin.listings.offer, "ggsel:123:5=6:8=1:8=2")
        self.assertTrue(await self.gg.valid_variant(self.admin.listings.offer))
        self.assertTrue(await self.gg.valid_variant("ggsel:123:5=6"))
        self.assertFalse(await self.gg.valid_variant("ggsel:123"))

    def test_fee_formats_and_incomplete_prices(self):
        offer = {"currency": "RUB", "price": 100, "category": {"fee": "6.50", "payment_fee": "2.7"}}
        self.assertEqual(ListingPrice.calculate(offer, []).net, Decimal("90.80"))
        self.assertIsNone(ListingPrice.calculate(offer, [{"price": 9}]).net)
        self.assertIsNone(ListingPrice.calculate(offer | {"category": {"fee": 0.1}}, []).net)
        self.assertIsNone(ListingPrice.calculate(offer | {"price": "NaN"}, []).net)

    async def test_directory_variant_and_marketplace_isolation(self):
        self.assertEqual(offer_id(URL), "ggsel:123")
        with self.assertRaises(ValueError):
            offer_id("https://ggsel.net.evil.example/catalog/product/foo-123")
        self.store.bind("123", "sample")
        self.engine.plugins["sample"] = AsyncMock()
        await self.menu("Объявления")
        await self.menu("Добавить объявление")
        _, buttons = await self.menu(URL)
        self.assertIn("50 Robux", buttons[0][0])
        text, _ = await self.menu(buttons[0][0])
        self.assertIn("GGsel · Roblox · 50 Robux", text)
        await self.menu("Модуль sample")
        await self.menu("Привязать модуль")
        self.assertTrue(self.store.is_bound("ggsel:123:5=6"))
        self.assertFalse(self.store.is_bound("ggsel:123:5=7"))
        _, buttons = await self.menu("Объявления")
        self.assertIn("Starvell", buttons[0][0])
        self.assertEqual(buttons[1][0], "2. 50 Robux · GGsel · Roblox")
        await self.engine.gg_sales()
        self.engine.plugins["sample"].on_order.assert_awaited_once()
        self.assertEqual(self.engine.active["ggsel:41"].group, "Подарочные карты")
        self.invoice["options"] = [{"id": 5, "user_data_id": 7}]
        self.engine.waiting_orders.clear()  # Simulate the periodic status refresh.
        await self.engine.gg_sales()
        self.assertEqual(self.engine.active, {})

    async def test_purchase_delivery_and_repeated_poll(self):
        self.bind()
        await self.engine.gg_sales()
        text, buttons = self.tg.offer.await_args.args
        self.assertIn("51,0%", text)
        self.assertIn("карта 2%", text)
        self.assertIn("GGsel", text)
        self.assertNotIn("buyer@example.com", text)
        token = buttons[0][0]["callback_data"]
        self.flow.choose(token)
        await self.engine.gg_sales()
        self.flow.choose(token)
        await self.engine.gg_sales()
        self.supplier.purchase.assert_awaited_once()
        self.assertEqual(self.supplier.purchase.await_args.args[:2], ("269", 2))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("code1", list(self.sent.values())[0])
        self.assertIn("code2", list(self.sent.values())[1])
        self.assertIn("Успешная выдача", self.tg.edit_card.await_args.args[1])
        self.assertEqual(self.logins, 1)
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "done")
        self.assertIsNone(self.flow.row("41"))
        self.engine.api.send.assert_not_awaited()

    async def test_commissions_withdrawal_and_existing_card(self):
        self.bind()
        self.sale_product.update(price_rub=90, price_usd="1.09")
        self.invoice.update(amount="90", profit="81.72", currency_type="RUB", cnt_goods="1")
        self.supplier.quote.return_value = Decimal("0.599")
        await self.engine.gg_sales()
        text = self.tg.offer.await_args.args[0]
        for snippet in ("Оплата 90,00 ₽", "Удержано 8,28 ₽", "После комиссий: 81,72 ₽", "Баланс ≈ $0.91",
                        "≈ +26,38 ₽", "32,9%", "90,0000 ₽/$ (вручную)"):
            self.assertIn(snippet, text)
        self.assertNotIn("82.57", text)
        self.tg.send.assert_not_awaited()  # The offer card is also the order notification.
        self.store.db.execute("UPDATE purchase_cards SET preview=NULL")
        await self.menu("Настройки выдачи")
        await self.menu("Курс вывода GGsel")
        await self.menu("87,91")
        await self.engine.gg_sales()
        await self.engine.gg_sales()
        self.tg.offer.assert_awaited_once()
        self.tg.edit_card.assert_awaited_once()
        mid, text, buttons = self.tg.edit_card.await_args.args
        self.assertEqual(mid, 55)
        self.assertIn("87,9100 ₽/$ (вручную)", text)
        self.assertEqual(buttons[-1][0]["text"], "Отменить")
        self.supplier.purchase.assert_not_awaited()

    async def test_real_example_credit_withdrawal_and_settlement(self):
        self.bind()
        self.invoice.update(amount="790", profit="705.47", currency_type="RUB", cnt_goods="1",
                            date_pay="2026-12-29T16:23:00+03:00")
        self.engine.usd_rub = Decimal("81.9726")
        self.supplier.quote.return_value = Decimal("6")
        self.supplier.purchase.return_value = Receipt("remote", ("ABC-TEST",))
        await self.engine.gg_sales()
        text, buttons = self.tg.offer.await_args.args
        for field in ("790,00 ₽", "84,53 ₽", "705,47 ₽", "$8.61", "691,95 ₽", "+200,11 ₽"):
            self.assertIn(field, text)
        self.flow.choose(buttons[0][0]["callback_data"])
        await self.engine.gg_sales()
        original = self.flow.row("ggsel:41")
        self.assertEqual(original["stage"], "done")
        self.engine.usd_rub = Decimal(90)
        _, buttons = await self.menu("Заказы GGsel")
        detail, _ = await self.menu(buttons[0][0])
        for field in ("$8.61", "759,71 ₽", "+267,87 ₽", "81,9726 ₽/$"):
            self.assertIn(field, detail)
        await self.menu("Уточнить зачисление")
        await self.menu("8,60")
        self.assertEqual(self.flow.row("ggsel:41")["history"], original["history"])
        detail, _ = await self.menu("Сохранить суммы")
        self.assertIn("$8.60", detail)
        self.assertIn("758,82 ₽", detail)
        await self.menu("Учесть выплату")
        error, _ = await self.menu("-1 99")
        self.assertIn("две суммы", error)
        await self.menu("750,55 500")
        detail, _ = await self.menu("Сохранить суммы")
        self.assertIn("250,55 ₽", detail)
        self.engine.usd_rub = Decimal("100")
        _, buttons = await self.menu("Заказы GGsel")
        detail, _ = await self.menu(buttons[0][0])
        self.assertIn("250,55 ₽", detail)
        self.assertNotIn("Прогноз", detail)
        self.assertEqual(self.flow.row("ggsel:41")["receipt_title"], original["receipt_title"])
        self.assertEqual(len(self.sent), 1)
        self.supplier.purchase.assert_awaited_once()

    async def test_old_gg_history_uses_rate_for_sale_day_once(self):
        history = json.dumps(dict(date="10.12.2026", credit="81,72 ₽", cost="$0.599", profit="legacy"))
        self.store.db.execute("""INSERT INTO purchases(oid,reference,offer,buyer,quantity,stage,history)
            VALUES('ggsel:41','ref','ggsel:123','buyer',1,'done',?)""", (history,))
        self.engine.usd_rub = None
        self.store.put("cbr/" + day().isoformat(), "90")
        with patch("autocards.rates.fetch_cbr", return_value=(day(), Decimal(80))) as fetch:
            for _ in range(2):
                _, buttons = await self.menu("Заказы GGsel")
                text, buttons = await self.menu(buttons[0][0])
                self.assertIn("$1.02", text)
                self.assertIn("90,00 ₽", text)
                self.assertIn("ЦБ 10.12", text)
                self.assertIn(["Уточнить зачисление"], buttons)
            fetch.assert_awaited_once()
            self.assertEqual(fetch.await_args.args[1].isoformat(), "2026-12-10")
        self.assertEqual(self.flow.row("ggsel:41")["history"], history)
        self.assertEqual(self.invoice_reads, 0)

    def test_missing_net_is_never_replaced_by_gross(self):
        order = parse_order(INVOICE | {"profit": None}, "41", "42")
        self.assertIsNone(order.revenue)
        self.assertIn("нет данных", order.payment_summary())
        self.assertNotIn("прибыль", self.flow.margin(order, "1"))
        self.assertEqual(parse_order(INVOICE | {"profit": 0}, "41", "42").revenue, 0)

    async def test_cancel_before_selection_only(self):
        self.bind()
        await self.engine.gg_sales()
        buttons = self.tg.offer.await_args.args[1]
        token = buttons[-1][0]["callback_data"]
        query = {"id": "cancel", "from": {"id": 9}, "message": {"chat": {"type": "private", "id": 9},
                 "message_id": 55}, "data": token}
        await self.admin.callback(query | {"from": {"id": 10}})
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "offers")
        await self.admin.callback(query)
        await self.admin.callback(query)
        self.flow.choose(buttons[0][0]["callback_data"])
        await self.engine.gg_sales()
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "cancelled")
        self.tg.edit_card.assert_awaited_once()
        self.assertIn("снят с выдачи", self.tg.edit_card.await_args.args[1])
        self.supplier.purchase.assert_not_awaited()
        self.assertFalse(self.sent)

    async def test_poll_only_incoming_bound_sales(self):
        self.extra_sales = [{"invoice_id": i, "product": {"id": 999}} for i in range(100, 185)]
        self.store.bind("ggsel:123:5=7", "example")
        await self.engine.gg_sales()
        await self.engine.gg_sales()
        self.assertEqual(self.invoice_reads, 1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM gg_invoices").fetchone()[0], 1)
        self.bind()
        await self.engine.gg_sales()
        self.assertEqual(self.invoice_reads, 1)  # No backfill when a binding is created later.
        self.tg.offer.assert_not_awaited()

    async def test_idle_uses_head_only_and_no_new_quotes(self):
        self.bind()
        self.store.db.execute("INSERT INTO gg_invoices(invoice,product) VALUES('999','123')")
        self.gg.sales = AsyncMock(wraps=self.gg.sales)
        for _ in range(4):
            await self.engine.gg_sales()
        self.assertEqual(self.invoice_reads, 1)
        self.assertEqual([c.args[0] for c in self.gg.sales.await_args_list], [100, 1, 1, 1])
        self.supplier.quote.assert_awaited_once()
        self.assertIn("ggsel:41", self.engine.active)
        self.store.unbind_supplier("ggsel:123:5=6", "dpgame")
        await self.engine.gg_sales()
        self.assertFalse(self.engine.active)
        self.assertEqual(self.invoice_reads, 1)

    async def test_single_code_clean_message(self):
        self.bind()
        self.invoice["cnt_goods"] = "1"
        self.store.put("instruction", "Спасибо за покупку!")
        self.supplier.purchase.return_value = Receipt("remote", ("ABC-TEST",))
        await self.engine.gg_sales()
        self.flow.choose(self.tg.offer.await_args.args[1][0][0]["callback_data"])
        await self.engine.gg_sales()
        self.assertEqual(list(self.sent.values()), ["Ваш код\n\nABC-TEST\n\nСпасибо за покупку!"])

    async def test_profit_visible_on_listing(self):
        self.bind()
        self.store.put("cbr/" + day().isoformat(), "80")
        self.engine.usd_rub = None
        self.supplier.quote.return_value = Decimal("0.6")
        _, buttons = await self.menu("Объявления")
        text, _ = await self.menu(buttons[0][0])
        self.assertIn("≈ +41,41 ₽", text)
        self.assertNotIn("безубыточности", text)
        text, _ = await self.menu("Расчёт")
        self.assertIn("Цена безубыточности ≈ 54,18 ₽", text)
        self.assertIn("Зачисление ≈ 80,0000", text)
        self.supplier.purchase.assert_not_awaited()

    def test_log_bindings(self):
        offer = "ggsel:123:5=6"
        with self.assertLogs(level="INFO") as logs:
            self.store.bind_suppliers(offer, [("dpgame", "269", "50")])
            self.store.bind_suppliers(offer, [("dpgame", "270", "100")], replace=True)
            self.store.log_bindings()
            self.store.unbind_supplier(offer, "dpgame")
            self.store.bind(offer, "extra")
            self.store.bind(offer, "extra", remove=True)
        text = "\n".join(logs.output)
        for fragment in ("создана", "обновлена", "269 → 270", "удалена", "модуль extra", "при запуске: 1", offer):
            self.assertIn(fragment, text)

    async def test_delivered_invoice_with_paid_status_is_not_polled_again(self):
        self.bind()
        self.invoice["unique_code_state"] = {"date_delivery": "2026-12-10T11:00:00Z"}
        await self.engine.gg_sales()
        await self.engine.gg_sales()
        self.assertEqual(self.invoice_reads, 1)
        self.tg.offer.assert_not_awaited()
        self.tg.send.assert_not_awaited()

    async def test_cancel_stale_and_selected(self):
        self.bind()
        await self.engine.gg_sales()
        old = self.tg.offer.await_args.args[1][-1][0]["callback_data"]
        self.supplier.quote.return_value = Decimal("1.3")
        self.engine.waiting_orders.clear()
        await self.engine.gg_sales()
        self.assertIn("устарело", self.flow.choose(old))
        buttons = self.tg.offer.await_args.args[1]
        self.flow.choose(buttons[0][0]["callback_data"])
        self.flow.choose(buttons[-1][0]["callback_data"])
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "selected")

    async def test_sales_window_expands_after_gap(self):
        self.store.put("ggsel_latest", "10")
        self.gg.sales = AsyncMock(side_effect=[
            {"20": "999"},
            {str(i): "999" for i in range(20, 10, -1)},
            {str(i): "999" for i in range(20, 9, -1)}])
        await self.engine.gg_sales()
        self.assertEqual([call.args for call in self.gg.sales.await_args_list], [(1,), (10,), (100,)])
        self.assertEqual(self.store.get("ggsel_latest"), "20")

    async def test_chat_cursor_pagination(self):
        page = {"data": [{"id": 8}], "pagination": {"has_next_page": True, "next_filter": {
            "last_message_at_from": "2026-12-10T10:00:05.123456Z", "after_id": 8}}}
        self.gg.request = AsyncMock(side_effect=[page, {"data": [], "pagination": {"next_filter": None}}])
        pages = [result async for result in self.gg.chat_updates(10)]
        self.assertEqual(len(pages), 2)
        filters = [c.kwargs["params"] for c in self.gg.request.await_args_list]
        self.assertEqual(filters[0]["filter[last_message_at_from]"], "1970-01-01T00:00:05.000000+00:00")
        self.assertEqual(filters[1]["filter[after_id]"], "8")
        self.assertEqual(filters[1]["filter[last_message_at_from]"], "2026-12-10T10:00:05.123456Z")

    async def test_transient_get_retries(self):
        self.sales_errors = [503]
        with self.assertLogs(level="WARNING") as logs:
            await self.engine.gg_sales()
        self.assertIn("503", logs.output[0])
        self.assertNotIn("token", logs.output[0])

    async def test_catalog_currency_pair_does_not_set_credit(self):
        self.bind()
        self.sale_product.update(price_rub=90, price_usd="0.01")
        self.invoice.update(amount="90", profit="81.72", currency_type="RUB", cnt_goods="1")
        await self.engine.gg_sales()
        self.assertIn("Баланс ≈ $0.91", self.tg.offer.await_args.args[0])
        self.assertFalse(self.store.db.execute("SELECT usd_rub FROM gg_invoices").fetchone()[0])

    async def test_auto_and_unsafe_delivery(self):
        self.bind()
        self.store.put("supplier_mode", "auto")
        self.store.put("default_supplier", "dpgame")
        self.autoselling = True
        await self.engine.gg_sales()
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "hold")
        self.supplier.purchase.assert_not_awaited()

    async def test_relogin_and_cross_platform_sales(self):
        self.expired = True
        self.bind()
        await self.engine.gg_sales()
        self.assertEqual(self.logins, 2)
        self.store.bind("123", "sample")
        self.engine.seller = "1"
        self.engine.api.orders.return_value = [{
            "id": "41", "buyer": {"publicId": "7"},
            "chatId": "90", "offerPublicId": "123", "offerDetails": {}, "status": "CREATED",
            "createdAt": INVOICE["date_pay"], "paidAt": INVOICE["date_pay"],
            "deliveredGoods": [], "dispute": None, "refundRequest": None, "sellerCompletedAt": None}]
        self.engine.api.order.return_value = self.engine.api.orders.return_value[0]
        self.engine.api.chats.return_value = {"7": {"90"}}
        self.engine.api.messages.return_value = []
        await self.engine.sales()
        self.assertEqual(set(self.engine.active), {"41", "ggsel:41"})
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "offers")
        self.assertEqual(self.store.status("order/41"), "done")
        self.assertEqual(self.store.status("order/ggsel:41"), "done")
        self.invoice["invoice_state"] = 4
        self.engine.waiting_orders.clear()
        await self.engine.gg_sales()
        self.assertEqual(set(self.engine.active), {"41"})

    async def test_plugin_direct_binding_and_automatic_receipt(self):
        self.supplier.validate = Mock()
        self.supplier.balance.return_value = Decimal("12")
        for action in ("Плагины", "DPGame", "Привязать объявление", URL + " 269"):
            _, buttons = await self.menu(action)
        preview, _ = await self.menu(buttons[0][0])
        self.assertIn("50 Robux", preview)
        self.assertFalse(self.store.is_bound("ggsel:123:5=6"))
        await self.menu("Подтвердить привязку")
        self.assertEqual(self.flow.mappings("ggsel:123:5=6"), {"dpgame": "269"})
        self.store.put("supplier_mode", "auto")
        self.store.put("default_supplier", "dpgame")
        await self.engine.gg_sales()
        await self.engine.gg_sales()
        self.tg.offer.assert_not_awaited()
        self.supplier.purchase.assert_awaited_once()
        self.assertIn("Успешная выдача", self.tg.send.await_args.args[0])

    async def test_existing_paid_invoice_needs_confirmation(self):
        self.bind()
        self.store.put("ggsel_start", 2000000000)
        self.store.put("supplier_mode", "auto")
        self.store.put("default_supplier", "dpgame")
        await self.engine.gg_sales()
        self.tg.offer.assert_awaited_once()
        self.supplier.purchase.assert_not_awaited()

    async def test_refund_after_click(self):
        self.bind()
        await self.engine.gg_sales()
        self.flow.choose(self.tg.offer.await_args.args[1][0][0]["callback_data"])
        self.invoice["invoice_state"] = 5
        await self.engine.gg_sales()
        self.assertEqual(self.flow.row("ggsel:41")["stage"], "cancelled")
        self.supplier.purchase.assert_not_awaited()
        self.assertFalse(self.sent)

    async def test_check_pagination_commands_and_scope(self):
        self.assertTrue(await self.gg.check())
        self.assertFalse(self.sent)
        self.assertFalse(self.tg.send.called)
        self.store.put("command_scope", "bound")
        self.history = [{"id": i, "author": "seller" if i == 3 else "buyer", "text": "!позвать",
                         "created_at": f"2026-12-10T{9 if i == 1 else 11:02}:00:00Z"} for i in range(1, 5)]
        await self.engine.gg_sales()
        self.assertFalse(self.sent)
        self.store.put("command_scope", "all")
        await self.engine.gg_sales()
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.engine.active)
        self.history.extend([self.history[-1] | {"id": i} for i in (5, 6, 7)])
        await self.engine.gg_sales()
        await self.engine.gg_sales()
        self.assertEqual(len(self.sent), 5)
        self.assertEqual(self.tg.send.await_count, 5)
        self.assertEqual(self.store.get("chat/ggsel:41/90"), "7")
        self.assertFalse(self.tg.offer.called)

    async def test_order_and_chat_validation(self):
        for change in ({"owner": 43}, {"content_id": 42}, {"date_pay": None}):
            with self.assertRaises(ContractError):
                parse_order(INVOICE | change, "41", "42")
        order = parse_order(INVOICE, "41", "42")
        self.assertEqual(self.flow.margin(replace(order, credited=Decimal("180"), currency="RUB"), "1"),
                         "≈ +86,47 ₽  ·  49,0%")
        self.chat_order = 999
        with self.assertRaises(ContractError):
            await self.gg.chat(order)
        self.assertFalse(self.sent)
