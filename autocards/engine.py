import asyncio
from collections import defaultdict
from dataclasses import replace
import logging
import time

from .api import ApiError
from .plugins.suppliers.base import SupplierError
from .models import ContractError, Order, identifier, instant


async def isolated(label, operation):
    try:
        return await operation
    except Exception as exc:
        # Keep identifiers and contract errors, never dump remote payloads.
        reason = str(exc) if isinstance(exc, (ApiError, ContractError, SupplierError)) else type(exc).__name__
        logging.error("%s: %s", label, reason)
        return False


class OrderWorker:
    """One sequential queue per order for plugins, notices and chat replies."""
    def __init__(self, oid):
        self.queue = asyncio.Queue()
        self.task = asyncio.create_task(self.run(), name=f"order/{oid}")

    async def submit(self, operation, *args):
        finished = asyncio.get_running_loop().create_future()
        self.queue.put_nowait((operation, args, finished))
        return await finished

    async def run(self):
        while True:
            job = await self.queue.get()
            if job is None:
                return
            operation, args, finished = job
            try:
                result = await operation(*args)
            except Exception as exc:
                if not finished.done():
                    finished.set_exception(exc)
            else:
                if not finished.done():
                    finished.set_result(result)

    async def close(self):
        self.queue.put_nowait(None)
        await self.task


class Engine:
    def __init__(self, api, telegram, store, plugins):
        self.api = api
        self.telegram = telegram
        self.store = store
        self.plugins = plugins
        self.fulfillment = None
        self.seller = None
        self.active = {}
        self.workers = {}
        self.start = float(store.get("start"))

    async def identify(self):
        seller, public = await self.api.profile()
        if self.store.get("seller", seller) != seller:
            raise ContractError("Файл состояния принадлежит другому аккаунту Starvell")
        self.store.put("seller", seller)
        self.seller, self.public = seller, public
        logging.info("Starvell: сессия продавца подтверждена")

    async def once(self, key, operation, *, single_request=True):
        if not self.store.reserve(key):
            return self.store.status(key) == "done"
        try:
            await operation()
        except ApiError as exc:
            if single_request and exc.status == 429:
                self.store.release(key)  # Server explicitly rejected this request.
                raise
            logging.error("Требуется проверка операции %s: %s", key, exc)
            return False
        except Exception as exc:
            logging.error("Требуется проверка операции %s: %s", key, type(exc).__name__)
            return False
        self.store.complete(key)
        action, _, event_id = key.partition("/")
        labels = {"order": "Уведомление о заказе отправлено", "call": "Вызов продавца отправлен",
                  "message": "Ответ на команду отправлен", "review": "Ответ на отзыв опубликован",
                  "supplier-offers": "Цены отправлены владельцу", "supplier-hold": "Владелец уведомлён о проверке закупки",
                  "plugin": "Плагин обработал заказ"}
        logging.info("%s · %s", labels.get(action, action), event_id)
        return True

    async def details(self, oid):
        order = Order.parse(await self.api.order(oid), self.seller)
        if order.id != oid:
            raise ContractError("ID в ответе отличается от запрошенного заказа")
        return order

    async def accept(self, order):
        if not self.store.is_bound(order.offer):
            return
        notice = order.render("Заказ #{order}\nПокупатель: {buyer}\nГруппа: {group}\nТовар: {product}\n"
                              "К получению до вывода: {proceeds}", 4096)
        await self.once(f"order/{order.id}", lambda: self.telegram.send(notice))
        if self.fulfillment:
            await isolated(f"Выдача {order.id}", self.fulfillment.process(order))
        for offer, name in self.store.bindings():
            if offer != order.offer or name not in self.plugins:
                continue
            key = f"plugin/{name}/{order.id}"
            if self.store.status(key) is None:
                current = await self.details(order.id)
                if current.status == "CREATED" and current.offer == offer:
                    async def invoke():
                        async with asyncio.timeout(45):
                            await self.plugins[name].on_order(current)
                    await self.once(key, invoke, single_request=False)

    async def sales(self):
        raw = await self.api.orders(status="CREATED")
        orders = {}
        chat_orders = {}
        all_commands = self.store.get("command_scope", "all") == "all"
        for item in raw:
            try:
                oid = identifier(item.get("id"))
                offer = item.get("offerPublicId")
                if offer and not all_commands and not self.store.is_bound(str(offer)):
                    continue
                has_buyer = item.get("buyer") or item.get("user")
                if not offer or not has_buyer or any(item.get(k) is None for k in ("buyerId", "sellerId", "createdAt", "offerDetails")):
                    order = await self.details(oid)
                else:
                    order = Order.parse(item, self.seller)
                if order.status == "CREATED":
                    bound = self.store.is_bound(order.offer)
                    if bound:
                        orders[order.id] = order
                    if bound or all_commands:
                        chat_orders[order.id] = order
                        self.store.opening(order.id, order.paid or time.time())
            except (ContractError, ApiError) as exc:
                logging.error("Чтение заказа %s: %s", item.get("id", "?"), exc)
        for oid in self.workers.keys() - orders.keys():
            await self.workers.pop(oid).close()
        for oid in orders.keys() - self.workers.keys():
            self.workers[oid] = OrderWorker(oid)
        self.active = orders
        # Order actors have separate immutable contexts. Read a shared buyer chat once.
        await asyncio.gather(isolated("Чаты", self.dispatch_chats(chat_orders)),
                             *(isolated(f"Заказ {o.id}", self.workers[o.id].submit(self.accept, o)) for o in orders.values()))

        if self.fulfillment:
            await self.fulfillment.reconcile(orders)
        return f"отслеживаемых заказов: {len(orders)}"

    async def dispatch_chats(self, orders):
        chat_map = await self.api.chats(self.seller) if any(not o.chat for o in orders.values()) else {}
        chats = defaultdict(list)
        for o in orders.values():
            ids = {o.chat} if o.chat else chat_map.get(o.buyer_id, set())
            if len(ids) == 1:
                chat = next(iter(ids))
                chats[chat].append(replace(o, chat=chat))
            else:
                logging.warning("Заказ %s: не найден однозначный чат покупателя", o.short)
        await asyncio.gather(*(isolated(f"Чат {chat}", self.chat(chat, group)) for chat, group in chats.items()))

    async def route(self, group, message, command_ref):
        when = instant(message["createdAt"])
        buyer = str(message.get("authorId"))
        possible = [o for o in group if o.buyer_id == buyer and o.created <= when]
        linked = message.get("orderId") or (message.get("order") or {}).get("id")
        if linked is not None:
            possible = [o for o in possible if o.id == str(linked)]
        if command_ref:
            possible = [o for o in possible if command_ref in (o.id, o.short)]
        if len(possible) != 1:
            return None
        order = possible[0]
        if self.store.get("gate/" + order.id) == "closed":
            return None
        if when < self.store.opening(order.id, order.paid or time.time()):
            return None
        if not linked and not command_ref:
            # Also account for orders which closed between polls, including while offline.
            filters = {"username": order.buyer} if order.buyer != buyer else {}
            for raw in await self.api.orders(**filters):
                if str(raw.get("buyerId")) != buyer or raw.get("status") in ("PRE_CREATED", "FAILED"):
                    continue
                other = Order.parse(raw, self.seller)
                if other.id != order.id and other.created <= when and (other.ended is None or when <= other.ended):
                    return None
        return order

    async def chat(self, chat, group):
        key = "chat/" + chat
        messages = await self.api.messages(chat, self.store.get(key), max(self.start, min(o.created for o in group)))
        commands = self.store.commands()
        for message in messages:
            if str(message.get("chatId")) != chat:
                raise ContractError("Сообщение без подтверждённого chatId")
            metadata = message.get("metadata") or {}
            if message.get("type") == "NOTIFICATION":
                event = metadata.get("notificationType")
                oid = str((message.get("order") or {}).get("id") or message.get("orderId") or "")
                if any(o.id == oid for o in group):
                    if event in ("ORDER_PAYMENT", "ORDER_REOPENED"):
                        self.store.put("gate/" + oid, "open")
                        self.store.opening(oid, instant(message["createdAt"]))
                    elif event in ("ORDER_COMPLETED", "ORDER_REFUND"):
                        self.store.put("gate/" + oid, "closed")
            if message.get("type") == "DEFAULT" and not (metadata.get("isAuto") or metadata.get("isAutoResponse")):
                parts = (message.get("content") or "").strip().split()
                if parts and parts[0].casefold() in commands and (len(parts) == 1 or
                        (len(parts) == 2 and parts[1].startswith("#") and len(parts[1]) > 1)):
                    name = parts[0].casefold()
                    ref = parts[1][1:] if len(parts) == 2 else None
                    order = await self.route(group, message, ref)
                    if order:
                        worker = self.workers.get(order.id)
                        if worker:
                            await worker.submit(self.reply, order, message["id"], name, commands[name])
                        else:
                            # "All listings" applies to commands independently of sales tracking.
                            await self.reply(order, message["id"], name, commands[name])
            self.store.put(key, message["id"])

    async def reply(self, order, mid, command, template):
        current = await self.details(order.id)
        if current.status != "CREATED" or current.buyer_id != order.buyer_id or (current.chat and current.chat != order.chat):
            return
        if not self.store.allows_reply("command_scope", current.offer):
            logging.info("Команда %s пропущена: заказ %s без привязки объявления", command, current.id)
            return
        try:
            text = order.render(template, 2048)
        except ValueError as exc:
            logging.error("Заказ %s, шаблон %s: %s", order.short, command, exc)
            return
        if command == "!позвать":
            notice = order.render("Покупатель {buyer} зовёт продавца по заказу #{order} ({product}).", 4096)
            if not await self.once(f"call/{mid}", lambda: self.telegram.send(notice)):
                return
        await self.once(f"message/{mid}", lambda: self.api.send(order.chat, mid, text))

    async def review(self, review):
        rid = identifier(review.get("id"))
        key = "review/" + rid
        if self.store.status(key) or review.get("reviewResponse") or review.get("isHidden") or review.get("isNotCounted"):
            return
        if str(review.get("recipientId", self.seller)) != self.seller:
            return
        oid = identifier(review.get("orderId") or (review.get("order") or {}).get("id"), "review.orderId")
        order = await self.details(oid)
        if order.status not in {"CREATED", "COMPLETED"}:
            return
        if not self.store.allows_reply("review_scope", order.offer):
            self.store.skip(key)
            logging.info("Отзыв %s пропущен: заказ %s без привязки объявления", rid, oid)
            return
        text = order.render(self.store.get("review"), 1000)
        await self.once(key, lambda: self.api.review_reply(rid, text))

    async def reviews(self):
        cutoff = float(self.store.get("reviews_since", self.start))
        latest = cutoff
        valid = True
        scanned = 0
        async for page in self.api.pages("/reviews/list", "reviews", {"filter": {"recipientPublicId": self.public}},
                                         30, 600, nested=True):
            scanned += len(page)
            reached = False
            for review in page:
                created = instant(review.get("createdAt"))
                if created < cutoff:
                    reached = True
                    continue
                latest = max(latest, created)
                if await isolated("Отзыв " + identifier(review.get("id")), self.review(review)) is False:
                    valid = False
            if reached:
                break
        if valid:
            self.store.put("reviews_since", latest)
        return f"просмотрено отзывов: {scanned}"

    async def run(self, interval):
        while self.seller is None:
            await isolated("Авторизация Starvell", self.identify())
            if self.seller is None:
                await asyncio.sleep(interval)
        async def poll(label, operation):
            next_report = 0
            while True:
                summary = await isolated(label, operation())
                now = time.monotonic()
                if summary is not False and now >= next_report:
                    logging.info("%s: %s", label, summary)
                    next_report = now + 60
                await asyncio.sleep(interval)
        await asyncio.gather(poll("Продажи", self.sales), poll("Отзывы", self.reviews))
