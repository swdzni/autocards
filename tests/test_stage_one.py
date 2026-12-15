import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from autocards.admin import Admin
from autocards.api import ApiError, Starvell, Telegram
from autocards.rates import refresh_star
from decimal import Decimal
from autocards.engine import Engine, OrderWorker
from autocards.models import ContractError, Order, offer_id, validate_template
from autocards.store import Store


BASE = datetime(2026, 12, 10, 8, tzinfo=timezone.utc)


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def sale(oid, short, buyer=2, status="CREATED"):
    return {"id": oid, "shortId": short, "quantity": 1, "deliveredGoods": [], "paidAt": at(3), "sellerCompletedAt": None, "refundRequest": None, "dispute": None,
            "buyer": {"publicId": f"user{buyer}", "username": f"buyer{buyer}"}, "createdAt": at(0),
            "status": status, "basePrice": 12345, "totalPrice": 14000, "offerPublicId": "lot-" + short,
            "offerDetails": {"game": {"name": "Roblox"}, "category": {"name": "Валюта"},
                             "descriptions": {"rus": {"briefDescription": "50 Robux"}}}}


def message(mid, when, content="!позвать", buyer=2, **extra):
    return dict(id=mid, createdAt=at(when), type="DEFAULT", chatId=f"chat{buyer}",
                authorPublicId=f"user{buyer}", content=content) | extra


def paid(oid, when, buyer=2):
    return message("paid-" + oid, when, buyer=buyer, type="NOTIFICATION", authorPublicId=None,
                   order={"id": oid}, metadata={"notificationType": "ORDER_PAYMENT"})


class StageOne(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state"
        self.orders = [sale("one", "A1")]
        self.messages = [paid("one", 3)]
        self.reviews = []
        self.review_id = "good"
        self.hidden = False
        self.order_reads = []
        self.sent, self.telegram_sent, self.review_sent = [], [], []
        self.attempts = []
        self.send_status = 200
        app = web.Application()
        app.router.add_route("*", "/{endpoint:.*}", self.respond)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        self.api = Starvell(session, "stv_example")
        self.tg = Telegram(session, "test", 42)
        self.api.http.base = str(self.server.make_url("/api")).rstrip("/")
        self.tg.http.base = str(self.server.make_url("/tg/"))
        self.plugins = {}
        await self.boot()

    async def boot(self):
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.put("start", BASE.timestamp() - 10)
        # These fixtures cover the optional all-listings command/review mode.
        self.store.put("command_scope", "all")
        self.store.put("review_scope", "all")
        self.engine = Engine(self.api, self.tg, self.store, self.plugins)
        await self.engine.identify()
        self.addAsyncCleanup(self.stop_workers, self.engine)

    @staticmethod
    async def stop_workers(engine):
        for worker in engine.workers.values():
            if not worker.task.done():
                await worker.close()

    async def respond(self, request):
        path = request.path
        body = await request.json() if request.method == "POST" else {}
        if path.startswith("/api/"):
            self.assertNotIn("Cookie", request.headers)
            self.assertEqual(request.headers["X-Api-Key"], "stv_example")
        if path == "/api/v1/me":
            data = {"publicId": "seller", "username": "shop"}
        elif path == "/api/v1/orders/list":
            f = body
            self.assertNotIn("filter", body)
            self.assertNotIn("userType", body)
            data = [o for o in self.orders if f.get("status", o["status"]) == o["status"]
                    and f.get("username", o["buyer"]["username"]) == o["buyer"]["username"]]
            data = [{k: v for k, v in o.items() if k not in ("offerPublicId", "paidAt", "completedAt", "deliveredGoods")}
                    for o in data[body["offset"]:][:body["limit"]]]
            data = {"data": data, "hasMore": False}
        elif path.startswith("/api/v1/orders/"):
            self.order_reads.append(path.split("/")[-1])
            data = next(o for o in self.orders if path.endswith("/" + o["id"]))
        elif path == "/api/v1/chats/list":
            self.assertEqual(set(body), {"offset", "limit"})
            data = {"data": [{"id": f"chat{i}", "participants": [{"publicId": "seller"}, {"publicId": f"user{i}"}]}
                             for i in (2, 3)], "hasMore": False}
        elif path == "/api/v1/messages/list":
            items = [m for m in reversed(self.messages) if m["chatId"] == body["chatId"]]
            if "beforeId" in body:
                i = next(i for i, m in enumerate(items) if m["id"] == body["beforeId"])
                items = items[i+1:]
            page = items[:body["limit"]]
            data = dict(data=[{k: v for k, v in m.items() if k != "chatId"} for m in page],
                        hasMoreBefore=len(page) < len(items), hasMoreAfter=False)
        elif path == "/api/v1/messages/send":
            self.attempts.append(body)
            if self.send_status != 200:
                return web.json_response({"error": {"code": "CHAT_READ_ONLY" if self.send_status == 403 else "ERROR"}},
                                         status=self.send_status, headers={"Retry-After": "1"})
            self.sent.append(body)
            data = {"id": "reply", "chatId": body["chatId"], "createdAt": at(4)}
        elif path == "/api/v1/reviews/list":
            self.assertEqual(set(body), {"offset", "limit"})
            data = {"data": self.reviews[body["offset"]:][:body["limit"]],
                    "hasMore": body["offset"] + body["limit"] < len(self.reviews)}
        elif path.startswith("/api/v1/reviews/by-order/"):
            data = {"id": self.review_id, "orderId": path.split("/")[-1], "response": None, "isHidden": self.hidden}
        elif path == "/api/v1/review-responses/create":
            self.review_sent.append(body)
            data = {"id": "response", "reviewId": body["reviewId"]}
        elif path == "/api/v1/exchange-rates/usdt-rub-payout":
            data = {"course": 95.25}
        elif path == "/tg/sendMessage":
            self.telegram_sent.append(body)
            data = {"ok": True, "result": {}}
        else:
            self.fail(f"Метод вне первой стадии: {path}")
        return web.json_response(data)

    async def test_chat_boundaries_and_same_buyer(self):
        self.store.bind("lot-A1", "demo")
        self.orders.extend([sale("two", "A2"), sale("three", "B1", 3)])
        self.messages = [message("early", 1), paid("one", 3), paid("two", 4), paid("three", 4, 3),
                         message("ambiguous", 5), message("unknown", 6, "!новая"),
                         message("seller", 6, authorPublicId="seller"), message("auto", 6, metadata={"isAuto": True}),
                         message("wrong", 7, "!позвать #B1"), message("correct", 8, "!позвать #A2"),
                         message("other", 9, buyer=3)]
        await self.engine.sales()
        self.assertCountEqual([(m["chatId"], m["replyToMessageId"]) for m in self.sent],
                              [("chat2", "correct"), ("chat3", "other")])
        self.assertIn("A2", next(m["content"] for m in self.sent if m["chatId"] == "chat2"))
        self.assertTrue(any("123,45 ₽" in m["text"] for m in self.telegram_sent))
        self.orders[0].update(status="COMPLETED", completedAt=at(10))
        self.messages.extend([message("after", 12, "!позвать #A1"), message("remaining", 13)])
        await self.engine.sales()
        self.assertEqual(self.sent[-1]["replyToMessageId"], "remaining")
        self.assertEqual(len(self.sent), 3)

    async def test_tracks_only_bound_sales_and_drops_unbound_workers(self):
        self.orders.extend([sale("two", "A2"), sale("three", "B1", 3)])
        await self.engine.sales()
        self.assertFalse(self.engine.active or self.engine.workers or self.telegram_sent)
        self.store.bind("lot-A1", "module")
        self.store.db.execute("INSERT INTO supplier_items(offer,provider,sku) VALUES ('lot-B1','dpgame','269')")
        await self.engine.sales()
        self.assertEqual(self.engine.active.keys(), {"one", "three"})
        self.assertEqual(self.engine.workers.keys(), {"one", "three"})
        self.assertEqual(len(self.telegram_sent), 2)
        self.store.bind("lot-A1", "module", remove=True)
        await self.engine.sales()
        self.assertEqual(self.engine.active.keys(), {"three"})
        self.assertEqual(self.engine.workers.keys(), {"three"})
        self.assertEqual(len(self.telegram_sent), 2)

    async def test_inactive_overlap_during_downtime(self):
        self.orders.append(sale("two", "A2", status="COMPLETED") | {"completedAt": at(10)})
        self.messages.extend([message("unclear", 5), message("ok", 11)])
        await self.engine.sales()
        self.assertEqual([m["replyToMessageId"] for m in self.sent], ["ok"])

    async def test_restart_review_and_plugin(self):
        plugin = AsyncMock()
        self.plugins["sample"] = plugin
        self.store.bind(offer_id("https://starvell.com/offers/lot-A1?from=chat"), "sample")
        self.messages.append(message("hello", 4, "!привет"))
        self.store.command("!привет", "Здравствуйте, {buyer}")
        self.reviews = [{"id": "old", "orderId": "one", "createdAt": at(-40)}]
        await self.engine.reviews()
        self.reviews = [{"id": "good", "orderId": "one", "createdAt": at(12)},
                        {"id": "answered", "orderId": "one", "createdAt": at(11), "response": {"id": "r"}},
                        {"id": "old", "orderId": "one", "createdAt": at(-40)}]
        await self.engine.sales()
        await self.engine.reviews()
        await self.stop_workers(self.engine)
        self.store.db.close()
        await self.boot()
        await self.engine.sales()
        await self.engine.reviews()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["content"], "Здравствуйте, buyer2")
        self.assertEqual(self.review_sent, [{"reviewId": "good", "content": "Спасибо за покупку! 10.12.2026 вы приобрели «50 Robux»."}])
        plugin.on_order.assert_awaited_once()
        self.assertEqual(plugin.on_order.await_args.args[0].id, "one")

    async def test_write_failures_and_history_pagination(self):
        self.messages.extend([message(str(n), n + 4, "текст") for n in range(60)] + [message("last", 70)])
        self.send_status = 429
        await self.engine.sales()
        self.assertIsNone(self.store.status("message/last"))
        self.send_status = 502
        await self.engine.sales()
        self.assertEqual(self.store.unresolved(), ["message/last"])
        self.store.put("chat/chat2", "59")
        self.send_status = 200
        await self.engine.sales()
        self.assertEqual(len(self.attempts), 2)
        self.assertFalse(self.sent)

    async def test_connection_check_is_read_only(self):
        self.assertTrue(await self.api.check())
        self.orders.clear()
        self.assertFalse(await self.api.check())
        self.assertEqual(self.attempts + self.review_sent + self.telegram_sent, [])

    async def test_messages_around_reopened_order(self):
        self.messages.extend([
            message("early", 1, "!позвать #A1"),
            message("closed", 4, type="NOTIFICATION", metadata={"orderId":"one", "notificationType": "ORDER_COMPLETED"}),
            message("inactive", 5),
            message("reopened", 6, type="NOTIFICATION", metadata={"orderId":"one", "notificationType": "ORDER_REOPENED"}),
            message("valid", 7),
        ])
        self.messages.sort(key=lambda m: m["createdAt"])
        await self.engine.sales()
        self.assertEqual([m["replyToMessageId"] for m in self.sent], ["valid"])

    async def test_reply_scopes(self):
        admin = Admin(self.tg, self.engine)
        def click(text):
            return admin.handle({"message": {"chat": {"type": "private", "id": 42}, "from": {"id": 42}, "text": text}})
        for t in ("Автоответы", "Где отвечать", "Команды в чате", "Только привязанные"):
            click(t)
        self.messages.append(message("m1", 5))
        await self.engine.sales()
        self.assertFalse(self.sent)
        self.assertIsNone(self.store.status("call/m1"))
        self.review_id = "r1"
        await self.engine.review({"id": "r1", "orderId": "one"})
        self.assertEqual(len(self.review_sent), 1)
        for t in ("Ответы на отзывы", "Только привязанные"):
            click(t)
        await self.engine.review({"id": "r2", "orderId": "one"})
        self.assertEqual(len(self.review_sent), 1)
        self.store.db.execute("INSERT INTO supplier_items(offer,provider,sku) VALUES ('lot-A1','dpgame','269')")
        self.messages.append(message("m2", 6))
        with self.assertLogs(level="INFO") as logs:
            await self.engine.sales()
        self.assertTrue(any("Ответ на команду отправлен" in line for line in logs.output))
        self.assertEqual(self.sent[-1]["replyToMessageId"], "m2")
        self.store.db.execute("DELETE FROM supplier_items")
        self.store.bind("lot-A1", "module")
        self.review_id = "r3"
        await self.engine.review({"id": "r3", "orderId": "one"})
        await self.engine.review({"id": "r2", "orderId": "one"})
        self.assertEqual([r["reviewId"] for r in self.review_sent], ["r1", "r3"])
        self.assertFalse(self.store.allows_reply("command_scope", None))

    async def test_menu(self):
        admin = Admin(self.tg, self.engine)
        def click(text, sender=42, kind="private"):
            return admin.handle({"message": {"chat": {"type": kind, "id": 42}, "from": {"id": sender}, "text": text}})
        self.assertIsNone(click("Автоответы", sender=12))
        self.assertIsNone(click("Ответ на отзыв", kind="group"))
        for t in ("/start", "Автоответы", "Команды чата", "Добавить команду", "!ПРИВЕТ", "Привет {buyer}",
                  "Автоответы", "Отзывы", "Изменить текст", "Спасибо за {product}!", "Автоответы", "Команды чата",
                  "!позвать", "Изменить текст", "Вызвал"):
            click(t)
        self.assertEqual(self.store.commands()["!привет"], "Привет {buyer}")
        self.assertEqual(self.store.commands()["!позвать"], "Вызвал")
        self.assertEqual(self.store.get("review"), "Спасибо за {product}!")
        self.plugins["demo"] = AsyncMock()
        for t in ("Плагины", "Модуль demo", "Привязать объявление", "https://starvell.com/offers/lot-A1"):
            click(t)
        self.assertEqual(self.store.bindings(), [("lot-A1", "demo")])
        for t in ("Отвязать объявление", "https://starvell.com/offers/lot-A1"):
            click(t)
        self.assertFalse(self.store.bindings())
        with self.assertRaises(ValueError):
            validate_template("{buyer.__class__}", 1000)
        with self.assertRaises(ValueError):
            offer_id("https://starvell.com.example/offers/123")

    async def test_independent_order_workers(self):
        first, second = OrderWorker("one"), OrderWorker("two")
        self.addAsyncCleanup(first.close)
        self.addAsyncCleanup(second.close)
        release = asyncio.Event()
        trace = []
        async def hold():
            trace.append("start")
            await release.wait()
            trace.append("end")
        async def mark(text):
            trace.append(text)
        job = asyncio.create_task(first.submit(hold))
        queued = asyncio.create_task(first.submit(mark, "next"))
        await asyncio.sleep(0)
        await asyncio.wait_for(second.submit(mark, "independent"), 1)
        release.set()
        await asyncio.gather(job, queued)
        self.assertEqual(trace, ["start", "independent", "end", "next"])

    async def test_v1_rate_separate_from_ggsel(self):
        await refresh_star(self.engine)
        self.assertEqual(self.engine.rate_for("Starvell"), Decimal("95.25"))
        self.assertIsNone(self.engine.rate)
        self.store.put("manual_conversion", "80")
        self.assertEqual(self.engine.rate_for("Starvell"), 80)
        self.assertEqual(self.engine.rate, 80)

    async def test_rounded_review_dates_and_hidden(self):
        self.reviews = [{"id": f"old{i}", "orderId": "one", "createdAt": at(0)} for i in range(31)]
        await self.engine.reviews()
        self.assertFalse(self.review_sent)
        self.reviews.insert(0, {"id": "good", "orderId": "one", "createdAt": at(0)})
        await self.engine.reviews()
        self.hidden = True
        self.review_id = "hidden"
        self.reviews.insert(0, {"id": "hidden", "orderId": "one", "createdAt": at(0)})
        await self.engine.reviews()
        self.assertEqual([x["reviewId"] for x in self.review_sent], ["good"])
        self.assertEqual(self.order_reads, ["one", "one"])

    async def test_v1_unbound_sale_read_once_and_binding_change(self):
        self.store.put("command_scope", "bound")
        self.store.bind("other", "sample")
        await self.engine.sales()
        await self.engine.sales()
        self.assertEqual(self.order_reads, ["one"])
        self.store.bind("lot-A1", "sample")
        await self.engine.sales()
        self.assertIn("one", self.engine.active)

    async def test_chat_forbidden_is_not_an_account_error(self):
        self.send_status = 403
        with self.assertRaises(ApiError) as caught:
            await self.api.send("chat2", None, "text")
        self.assertEqual(caught.exception.code, "CHAT_READ_ONLY")
        self.assertFalse(self.engine.denied(caught.exception))
        self.assertNotIn("replyToMessageId", self.attempts[0])
        with self.assertRaises(ContractError):
            await self.api.send("chat2", None, "a" * 1001)
        self.assertEqual(len(self.attempts), 1)

    async def test_account_migration_and_pin(self):
        self.store.db.execute("DELETE FROM settings WHERE name='starvell_public_id'")
        self.store.put("seller", "123")
        self.store.db.execute("""INSERT INTO purchases(oid,offer,buyer,stage,quantity,reference)
                              VALUES('one','lot-A1','2','done',1,'r')""")
        await self.engine.identify()
        self.assertEqual(self.order_reads, ["one"])
        self.assertEqual(self.store.get("starvell_public_id"), "seller")
        self.api.profile = AsyncMock(return_value="somebody")
        with self.assertRaises(ContractError):
            await self.engine.identify()
        self.assertEqual(self.store.get("starvell_public_id"), "seller")

    def test_v1_delivery_guards(self):
        item = self.orders[0]
        self.assertTrue(Order.parse(item, "seller").fulfillable)
        for field in ("sellerCompletedAt", "dispute", "refundRequest", "deliveredGoods"):
            incomplete = item.copy()
            del incomplete[field]
            self.assertFalse(Order.parse(incomplete, "seller").fulfillable)
        for override in ({"paidAt": None}, {"sellerCompletedAt": at(1)}, {"dispute": {"id": 1}},
                         {"refundRequest": {"id": 1}}, {"deliveredGoods": ["already sent"]}, {"offerPublicId": None}):
            self.assertFalse(Order.parse(item | override, "seller").fulfillable)
        with self.assertRaises(ContractError):
            Order.parse(item | {"buyer": None}, "seller")
