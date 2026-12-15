import asyncio
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
import logging
import time

from .api import ApiError
from .ggsel import number
from .ggsel_pricing import money
from .rates import cached_usd, cached_star
from .pricing import Repricer
from .plugins.suppliers.base import SupplierError
from .models import ContractError, Order, identifier, instant, marketplace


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
    def __init__(self, api, telegram, store, plugins, ggsel=None, usd_rub=None):
        self.api = api
        self.ggsel = ggsel
        self.usd_rub = usd_rub
        self.connections = {
            "Starvell": "подключение" if api else "не настроен · заполните STARVELL_API_KEY",
            "GGsel": "подключение" if ggsel else "не настроен · заполните GGSEL_SELLER_ID и GGSEL_API_KEY",
        }
        self.stopped = {name: asyncio.Event() for name in self.connections}
        self.last_poll = {}
        if ggsel and not store.get("ggsel_start"):
            store.put("ggsel_start", time.time())
        self.telegram = telegram
        self.store = store
        self.pricer = Repricer(self)
        self.plugins = plugins
        self.fulfillment = None
        self.seller = None
        self.star_offers = {}
        self.active = {}
        self.workers = {}
        self.waiting_orders = {}
        self.start = float(store.get("start"))

    @property
    def manual_rate(self):
        value = self.store.get("manual_conversion")
        if value == "auto":
            return None
        return Decimal(value) if value else self.usd_rub

    @property
    def rate(self):
        return self.manual_rate or cached_usd(self.store)

    @property
    def rate_label(self):
        if not self.rate:
            return "Курс недоступен"
        source = "вручную" if self.manual_rate else "GGsel"
        return f"{self.rate:.2f} ₽/$ · {source}".replace(".", ",")

    def rate_for(self, platform):
        if platform == "Starvell":
            return self.manual_rate or cached_star(self.store)
        return self.rate

    @property
    def star_rate_label(self):
        rate = self.rate_for("Starvell")
        if not rate:
            return "Starvell · нет курса вывода"
        unit = "₽/$ · вручную" if self.manual_rate else "₽/USDT · вывод"
        return f"Starvell · {rate:.2f} {unit}".replace(".", ",")

    @property
    def card_factor(self):
        return Decimal("1.02") if self.store.get("card_fee", "1") == "1" else Decimal(1)

    async def identify(self):
        public = await self.api.profile()
        previous = self.store.get("starvell_public_id")
        if previous and previous != public:
            raise ContractError("Файл состояния принадлежит другому аккаунту Starvell")
        if not previous and self.store.get("seller"):
            # Legacy stored a numeric seller ID. Verify ownership through an existing sale.
            old = self.store.db.execute("""SELECT oid,offer FROM purchases WHERE oid NOT LIKE 'ggsel:%'
                                         ORDER BY id DESC LIMIT 1""").fetchone()
            if old:
                try:
                    sale = await self.api.order(old[0])
                except ApiError as exc:
                    if exc.status == 404:
                        raise ContractError("Ключ Starvell не видит заказ из прежней базы. Проверьте аккаунт.") from exc
                    raise
                if sale.get("id") != old[0] or sale.get("offerPublicId") not in (None, old[1]):
                    raise ContractError("Не совпадает заказ из прежней базы Starvell")
        self.store.put("starvell_public_id", public)
        self.seller = public
        self.connected("Starvell")

    def connected(self, name):
        self.connections[name] = "подключён"
        logging.info("%s: %s", name, "ключ Seller API v1 подтверждён" if name == "Starvell"
                     else "доступ к продажам v1 и чатам v2 подтверждён")

    def stop_market(self, name, error):
        if self.stopped[name].is_set():
            return
        self.stopped[name].set()
        reason = str(error)
        if name == "GGsel" and isinstance(error, ApiError):
            reason += " · проверьте GGSEL_SELLER_ID, GGSEL_API_KEY и права ключа"
        self.connections[name] = "опрос остановлен · " + reason.removeprefix(name + " ")
        logging.error("%s: %s", name, self.connections[name])

    def denied(self, error):
        if isinstance(error, ApiError) and error.denied and error.service in self.connections:
            self.stop_market(error.service, error)
            return True
        return False

    async def isolated(self, label, operation):
        try:
            return await operation
        except Exception as exc:
            if not self.denied(exc):
                # Never dump raw transport errors or service payloads.
                reason = str(exc) if isinstance(exc, (ApiError, ContractError, SupplierError)) else type(exc).__name__
                logging.error("%s: %s", label, reason)
            return False

    async def once(self, key, operation, *, single_request=True):
        if not self.store.reserve(key):
            return self.store.status(key) == "done"
        try:
            await operation()
        except ApiError as exc:
            if key.startswith("review/") and exc.code in ("REVIEW_HIDDEN", "REVIEW_ALREADY_RESPONDED", "REVIEW_NOT_FOUND"):
                self.store.complete(key)
                logging.info("Отзыв Starvell пропущен · %s", exc.code)
                return True
            if self.denied(exc):
                if single_request:
                    self.store.release(key)
                raise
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
        if marketplace(oid) == "GGsel":
            order = await self.ggsel.order(oid)
            if order.currency == "RUB" and order.credited is not None:
                saved = self.store.db.execute("SELECT usd_rub FROM gg_invoices WHERE invoice=?", (order.short,)).fetchone()
                if saved and saved[0]:
                    order = replace(order, estimated_usd=money(order.credited / Decimal(saved[0])))
            listing = self.store.db.execute("SELECT title,category FROM gg_listings WHERE offer=?", (order.offer,)).fetchone()
            if listing:
                return replace(order, product=listing[0], group=listing[1])
            return order
        order = Order.parse(await self.api.order(oid), self.seller)
        if order.id != oid:
            raise ContractError("ID в ответе отличается от запрошенного заказа")
        return order

    async def accept(self, order):
        if not self.store.is_bound(order.offer):
            return
        if not self.store.status(f"order/{order.id}"):
            logging.info("Заказ %s · найдена привязка %s", order.id, order.offer)
        notice = order.platform + " · " + order.render(
            "Заказ #{order}\nПокупатель: {buyer}\nГруппа: {group}\nТовар: {product}", 3800)
        notice += "\n" + order.payment_summary()
        if order.platform == "GGsel" and not order.quantity:
            notice += "\nGGsel не указал целое количество. Проверьте заказ вручную."
        if self.fulfillment:
            await self.isolated(f"Выдача {order.id}", self.fulfillment.process(order))
        shown = self.store.db.execute("""SELECT 1 FROM purchase_cards c JOIN purchases p ON p.id=c.job
                                         WHERE p.oid=? LIMIT 1""", (order.id,)).fetchone()
        if shown:
            if self.store.reserve(f"order/{order.id}"):
                self.store.complete(f"order/{order.id}")
        else:
            await self.once(f"order/{order.id}", lambda: self.telegram.send(notice))
        for offer, name in self.store.bindings():
            if offer != order.offer or name not in self.plugins:
                continue
            key = f"plugin/{name}/{order.id}"
            if self.store.status(key) is None:
                current = await self.details(order.id)
                if current.status == "CREATED" and current.fulfillable and current.offer == offer:
                    async def invoke():
                        async with asyncio.timeout(45):
                            await self.plugins[name].on_order(current)
                    await self.once(key, invoke, single_request=False)

    async def sales(self):
        orders = {}
        chat_orders = {}
        all_commands = self.store.get("command_scope") == "all"
        raw = await self.api.orders(status="CREATED") if all_commands or self.store.has_starvell_bindings() else []
        # The list has no offerPublicId. Resolve each new active sale once, then
        # skip unrelated sales until the bindings or the set of active IDs change.
        active_ids = {identifier(item.get("id")) for item in raw}
        self.star_offers = {k: v for k, v in self.star_offers.items() if k in active_ids}
        failed = set()
        for item in raw:
            oid = identifier(item.get("id"))
            try:
                if oid in self.star_offers and not all_commands and not self.store.is_bound(self.star_offers[oid]):
                    continue
                if not isinstance(item.get("buyer"), dict):
                    continue
                order = await self.details(oid)
                if order.offer:
                    self.star_offers[oid] = order.offer
                if order.buyer_id != (item.get("buyer") or {}).get("publicId"):
                    raise ContractError("Покупатель в списке и заказе различается")
                if order.status == "CREATED" and order.paid is not None:
                    bound = self.store.is_bound(order.offer)
                    if bound:
                        orders[order.id] = order
                    if bound or all_commands:
                        chat_orders[order.id] = order
                        self.store.opening(order.id, order.paid or time.time())
            except (ContractError, ApiError) as exc:
                if self.denied(exc):
                    return False
                failed.add(oid)
                logging.error("Чтение заказа %s: %s", item.get("id", "?"), exc)
        unchanged = {oid for oid, order in orders.items() if order == self.active.get(oid)
                     and self.waiting_unchanged(oid, order.offer)}
        return await self.run_orders("Starvell", orders, lambda: self.dispatch_chats(chat_orders), failed=failed, unchanged=unchanged)

    async def run_orders(self, platform, orders, chats, failed=frozenset(), unchanged=frozenset()):
        previous = {oid for oid in self.active if marketplace(oid) == platform}
        for oid in previous - orders.keys():
            self.active.pop(oid)
            self.waiting_orders.pop(oid, None)
            await self.workers.pop(oid).close()
        for oid in orders.keys() - self.workers.keys():
            self.workers[oid] = OrderWorker(oid)
        self.active.update(orders)

        async def dispatch():
            await self.isolated(f"Чаты {platform}", chats())

        await asyncio.gather(dispatch(),
                             *(self.isolated(f"Заказ {o.id}", self.workers[o.id].submit(self.accept, o))
                               for o in orders.values() if o.id not in unchanged))
        if self.fulfillment and not self.stopped[platform].is_set():
            await self.fulfillment.reconcile(orders.keys() | failed, platform)
        for oid in orders.keys() - unchanged:
            signature = self.waiting_signature(oid, orders[oid].offer)
            if signature and (signature[0] or not signature[1]):
                self.waiting_orders[oid] = (time.monotonic() + 300, signature)
            else:
                self.waiting_orders.pop(oid, None)
        return f"отслеживаемых заказов: {len(orders)}"

    async def gg_incoming(self, products):
        # The feed is ordered by payment time. Only widen the window on a new head.
        last = self.store.get("ggsel_latest")
        top = 1 if last else 100
        if last:
            invoices = await self.ggsel.sales(top)
            if not invoices or next(iter(invoices)) == last:
                return 0
        else:
            invoices = await self.ggsel.sales(top, since=float(self.store.get("ggsel_start")))
        while last and last not in invoices and len(invoices) >= top:
            top = 10 if top == 1 else max(100, top * 2)
            more = await self.ggsel.sales(top)
            if not more:
                raise ContractError("GGsel: продажи исчезли при расширении выборки")
            if len(more) <= len(invoices):
                if len(more) >= top:
                    logging.warning("GGsel ограничил историю продаж, проверьте пропуск между опросами")
                invoices = more
                break
            invoices = more
        if not invoices:
            self.store.put("ggsel_latest", "0")
            return 0
        pending = []
        for invoice, (product, rate) in invoices.items():
            if invoice == last:
                break
            if product in products:
                pending.append((invoice, product, str(rate) if rate else None))
        # Persist only potentially bound orders, atomically with the feed cursor.
        with self.store.db as db:
            db.execute("BEGIN")
            db.executemany("""INSERT OR IGNORE INTO gg_invoices(invoice,product,usd_rub,tracked)
                              VALUES(?,?,?,1)""", pending)
            self.store.put("ggsel_latest", next(iter(invoices)))
        return len(pending)

    def waiting_unchanged(self, oid, offer):
        cached = self.waiting_orders.get(oid)
        return (cached and oid in self.active and time.monotonic() < cached[0]
                and self.waiting_signature(oid, offer) == cached[1])

    def waiting_signature(self, oid, offer):
        row = self.store.db.execute("SELECT stage, revision FROM purchases WHERE oid=?", (oid,)).fetchone()
        if row and row[0] != "offers":
            return None
        links = tuple(self.store.db.execute("SELECT provider,sku FROM supplier_items WHERE offer=? ORDER BY provider", (offer,)))
        modules = tuple(self.store.db.execute("SELECT plugin FROM bindings WHERE offer=? ORDER BY plugin", (offer,)))
        return row, links, modules, self.rate_for(marketplace(oid)), self.card_factor, self.store.get("supplier_mode"), self.store.get("default_supplier")

    async def gg_sales(self):
        db = self.store.db
        bound = {key for (key,) in db.execute("""SELECT offer FROM supplier_items WHERE offer LIKE 'ggsel:%'
                                               UNION SELECT offer FROM bindings WHERE offer LIKE 'ggsel:%'""")}
        products = {key.split(":")[1] for key in bound}
        incoming = await self.gg_incoming(products)
        pending = []
        orders = {}
        unchanged = set()
        failed = set()
        active = db.execute("""SELECT i.invoice,i.product,i.variant,p.stage FROM gg_invoices i
                LEFT JOIN purchases p ON p.oid='ggsel:' || i.invoice
                WHERE i.tracked=1 AND i.closed=0""").fetchall()
        for invoice, product, variant, stage in active:
            if stage in ("done", "cancelled") or (product and product not in products) or (variant and variant not in bound):
                db.execute("UPDATE gg_invoices SET tracked=0 WHERE invoice=?", (invoice,))
                continue
            if stage == "hold":
                continue
            oid = "ggsel:" + invoice
            if self.waiting_unchanged(oid, variant):
                orders[oid] = self.active[oid]
                unchanged.add(oid)
                continue
            pending.append(invoice)

        async def read(invoice):
            order = await self.details("ggsel:" + invoice)
            # GGsel can keep invoice_state=3 even after delivery/confirmation.
            if order.status in ("COMPLETED", "FAILED", "REFUND") or not order.fulfillable:
                db.execute("UPDATE gg_invoices SET closed=1 WHERE invoice=?", (invoice,))
                return
            if order.status != "CREATED":
                return
            db.execute("""UPDATE gg_invoices SET product=?,variant=? WHERE invoice=? AND variant IS NOT ?""",
                       (order.offer.split(":")[1], order.offer, invoice, order.offer))
            if self.store.is_bound(order.offer):
                orders[order.id] = order
            else:
                db.execute("UPDATE gg_invoices SET tracked=0 WHERE invoice=?", (invoice,))
                logging.info("GGsel · счёт %s пропущен · нет привязки варианта %s", invoice, order.offer)

        # Keep the number of outstanding reads small and stop scheduling on access denial.
        for offset in range(0, len(pending), 3):
            batch = pending[offset:offset+3]
            results = await asyncio.gather(*(self.isolated(f"GGsel, счёт {i}", read(i)) for i in batch))
            if self.stopped["GGsel"].is_set():
                return False
            failed.update("ggsel:" + i for i, result in zip(batch, results) if result is False)
        tracked = await self.run_orders("GGsel", orders, lambda: self.gg_chats(orders, products), failed, unchanged)
        return (f"новых по привязанным товарам: {incoming}, проверено счетов: {len(pending) - len(failed)}, "
                f"ошибок: {len(failed)}, {tracked}")

    async def gg_chats(self, orders, products):
        scope = self.store.get("command_scope", "all")
        if scope != "all" and not products:
            return
        key = "ggsel_chat_cursor/" + scope
        since = float(self.store.get(key, self.store.get("ggsel_start")))
        successful = True
        async for batch, latest in self.ggsel.chat_updates(since, products if scope == "bound" else None):
            for chat in batch:
                if not chat.get("order_id") or not chat.get("last_message"):
                    continue
                oid = "ggsel:" + number(chat["order_id"])
                if scope != "all" and str((chat.get("offer") or {}).get("id")) not in products:
                    continue
                if scope != "all":
                    saved = self.store.db.execute("SELECT variant FROM gg_invoices WHERE invoice=?", (oid[6:],)).fetchone()
                    if saved and saved[0] and not self.store.is_bound(saved[0]):
                        continue
                cid = number(chat.get("id"))
                mid = number(chat["last_message"].get("id"))
                seen = f"{key}/{cid}"
                if self.store.get(seen) == mid:
                    continue
                if int(mid) > int(self.store.get(f"chat/{oid}/{cid}", "0")):
                    ok = await self.isolated(f"Чат {oid}", self.gg_chat_update(oid, orders))
                    if self.stopped["GGsel"].is_set():
                        return
                    if ok is False:
                        successful = False
                        continue
                self.store.put(seen, mid)
            if successful and latest and latest > since:
                self.store.put(key, latest)
                since = latest

    async def gg_chat_update(self, oid, orders):
        order = orders.get(oid) or await self.details(oid)
        if order.status == "CREATED" and self.store.allows_reply("command_scope", order.offer):
            return await self.gg_chat(order)

    async def gg_chat(self, order):
        chat = await self.ggsel.chat(order)
        if not chat:
            return False
        order = replace(order, chat=chat)
        key = f"chat/{order.id}/{chat}"
        since = max(float(self.store.get("ggsel_start")), order.paid)
        commands = self.store.commands()
        for message in await self.ggsel.messages(chat, self.store.get(key), since):
            mid = str(message["id"])
            if message.get("author") == "buyer":
                await self.gg_command(order, f"{order.id}/{chat}/{mid}", message.get("text"), commands)
            self.store.put(key, mid)

    async def gg_command(self, order, mid, content, commands):
        parts = (content or "").strip().split()
        if not parts or parts[0].casefold() not in commands:
            return
        if len(parts) != 1 and parts[1:] != ["#" + order.short]:
            return
        name = parts[0].casefold()
        await self.dispatch_reply(order, mid, name, commands[name])

    async def dispatch_reply(self, order, mid, name, template):
        worker = self.workers.get(order.id)
        if worker:
            await worker.submit(self.reply, order, mid, name, template)
        else:
            await self.reply(order, mid, name, template)

    async def dispatch_chats(self, orders):
        buyers = {o.buyer_id for o in orders.values() if not o.chat}
        chat_map = await self.api.chats(self.seller, buyers) if buyers else {}
        chats = defaultdict(list)
        for o in orders.values():
            ids = {o.chat} if o.chat else chat_map.get(o.buyer_id, set())
            if len(ids) == 1:
                chat = next(iter(ids))
                chats[chat].append(replace(o, chat=chat))
            else:
                logging.warning("Заказ %s: не найден однозначный чат покупателя", o.short)
        await asyncio.gather(*(self.isolated(f"Чат {chat}", self.chat(chat, group)) for chat, group in chats.items()))

    async def route(self, group, message, command_ref):
        when = instant(message["createdAt"])
        buyer = str(message.get("authorPublicId"))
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
                if (raw.get("buyer") or {}).get("publicId") != buyer or raw.get("status") in ("PRE_CREATED", "FAILED"):
                    continue
                if raw.get("id") == order.id or instant(raw.get("createdAt")) > when:
                    continue
                if raw.get("status") == "CREATED":
                    return None
                other = await self.details(identifier(raw.get("id")))
                if other.ended is None or when <= other.ended:
                    return None
        return order

    async def chat(self, chat, group):
        key = "chat/" + chat
        messages = await self.api.messages(chat, self.store.get(key), max(self.start, min(o.created for o in group)))
        commands = self.store.commands()
        for message in messages:
            if message.get("chatId", chat) != chat:
                raise ContractError("Сообщение без подтверждённого chatId")
            metadata = message.get("metadata") or {}
            if message.get("type") == "NOTIFICATION":
                event = metadata.get("notificationType")
                oid = str((message.get("order") or {}).get("id") or metadata.get("orderId") or "")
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
                        await self.dispatch_reply(order, message["id"], name, commands[name])
            self.store.put(key, message["id"])

    async def reply(self, order, mid, command, template):
        current = await self.details(order.id)
        if current.status != "CREATED" or current.buyer_id != order.buyer_id or (current.chat and current.chat != order.chat):
            return
        if current.offer != order.offer:
            return
        if order.platform == "GGsel" and await self.ggsel.chat(current) != order.chat:
            return
        if not self.store.allows_reply("command_scope", current.offer):
            logging.info("Команда %s пропущена: заказ %s без привязки объявления", command, current.id)
            return
        try:
            text = order.render(template, 1000 if order.platform == "Starvell" else 2048)
        except ValueError as exc:
            logging.error("Заказ %s, шаблон %s: %s", order.short, command, exc)
            return
        if command == "!позвать":
            notice = order.platform + " · " + order.render("Покупатель {buyer} зовёт продавца по заказу #{order} ({product}).", 4096)
            if not await self.once(f"call/{mid}", lambda: self.telegram.send(notice)):
                return
        service = self.ggsel if order.platform == "GGsel" else self.api
        await self.once(f"message/{mid}", lambda: service.send(order.chat, mid, text))

    async def review(self, review):
        rid = identifier(review.get("id"))
        key = "review/" + rid
        if self.store.status(key):
            return
        if review.get("response") or not review.get("orderId"):
            self.store.skip(key)
            return
        oid = identifier(review["orderId"], "review.orderId")
        order = await self.details(oid)
        if order.status not in {"CREATED", "COMPLETED"}:
            self.store.skip(key)
            return
        if not self.store.allows_reply("review_scope", order.offer):
            self.store.skip(key)
            logging.info("Отзыв %s пропущен: заказ %s без привязки объявления", rid, oid)
            return
        try:
            detail = await self.api.review_for_order(oid)
        except ApiError as exc:
            if exc.code != "REVIEW_NOT_FOUND":
                raise
            self.store.skip(key)
            return
        if detail.get("id") != rid or detail.get("response") or detail["isHidden"]:
            self.store.skip(key)
            return
        text = order.render(self.store.get("review"), 1000)
        await self.once(key, lambda: self.api.review_reply(rid, text))

    async def reviews(self):
        if self.store.get("review_scope") == "bound" and not self.store.has_starvell_bindings():
            return "нет привязанных объявлений"
        # V1 rounds createdAt to Monday UTC. Snapshot IDs on first connection,
        # then include equal timestamps so a second review that week is not lost.
        baseline = self.store.get("starvell_review_week") is None
        cutoff = float(self.store.get("starvell_review_week", 0))
        latest = cutoff
        valid = True
        scanned = 0
        async for page in self.api.review_pages():
            scanned += len(page)
            reached = False
            for review in page:
                created = instant(review.get("createdAt"))
                rid = identifier(review.get("id"))
                if created < cutoff:
                    reached = True
                    continue
                latest = max(latest, created)
                if baseline:
                    self.store.skip("review/" + rid)
                elif await self.isolated("Отзыв " + rid, self.review(review)) is False:
                    valid = False
                    if self.stopped["Starvell"].is_set():
                        return False
            if reached or (baseline and page and instant(page[-1]["createdAt"]) < latest):
                break
        if valid:
            self.store.put("starvell_review_week", latest)
        return f"просмотрено отзывов: {scanned}"

    async def connect(self, name):
        try:
            if name == "Starvell":
                await self.identify()
            else:
                if self.store.get("ggsel_seller", self.ggsel.seller) != self.ggsel.seller:
                    raise ContractError("Файл состояния принадлежит другому аккаунту GGsel")
                await self.ggsel.check_access()
                self.store.put("ggsel_seller", self.ggsel.seller)
                self.connected(name)
            return True
        except (ApiError, ContractError) as exc:
            if self.denied(exc):
                return False
            if isinstance(exc, ContractError):
                self.stop_market(name, exc)
                return False
            self.connections[name] = "временно недоступен · повтор подключения"
            logging.warning("%s", exc)
            return False

    async def poll(self, name, label, operation, interval, *, sales=True):
        next_report = 0
        previous = None
        stopped = self.stopped[name]
        while not stopped.is_set():
            summary = await self.isolated(label, operation())
            if stopped.is_set():
                return
            now = time.monotonic()
            if summary is not False:
                if sales:
                    self.last_poll[name] = time.time()
                    self.connections[name] = "подключён"
                if summary != previous or now >= next_report:
                    logging.info("%s: %s", label, summary)
                    previous = summary
                    next_report = now + 3600
            elif sales:
                self.connections[name] = "ошибка опроса · повтор подключения"
            try:
                await asyncio.wait_for(stopped.wait(), timeout=interval)
            except TimeoutError:
                pass

    async def run_market(self, name, interval):
        while not await self.connect(name):
            if self.stopped[name].is_set():
                return
            await asyncio.sleep(interval)
        if name == "Starvell":
            await asyncio.gather(self.poll(name, "Продажи Starvell", self.sales, interval),
                                 self.poll(name, "Отзывы Starvell", self.reviews, interval, sales=False))
        else:
            await self.poll(name, "Продажи GGsel", self.gg_sales, interval)
        for oid in list(self.workers):
            if marketplace(oid) == name:
                self.active.pop(oid, None)
                await self.workers.pop(oid).close()

    async def run(self, interval):
        self.store.log_bindings()
        tasks = []
        for name, service in (("Starvell", self.api), ("GGsel", self.ggsel)):
            logging.info("%s: %s", name, self.connections[name])
            if service:
                tasks.append(self.run_market(name, interval))
        await asyncio.gather(*tasks)
        raise ValueError("Нет доступных площадок. Проверьте .env и перезапустите бота")
