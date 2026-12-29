import asyncio
from decimal import Decimal
import hashlib
import json
import logging
import sqlite3
import time
from uuid import uuid4

from .api import ApiError
from .models import ContractError, marketplace
from .starvell_pricing import payout, payout_summary
from .plugins.suppliers.approute import AppRouteRejected
from .plugins.suppliers.base import FailedOrder, SupplierError, Unavailable


INSTRUCTION = "Спасибо за покупку! Если возникнут вопросы, напишите в этот чат."


CARD_STATUS = {
    "selected": "Поставщик выбран", "charging": "Закупка начата",
    "waiting": "Ожидаем коды от поставщика", "ready": "Коды готовы к отправке",
    "sending": "Отправляем коды покупателю", "done": "✅ Успешная выдача",
    "hold": "Выдача требует проверки", "cancelled": "Заказ снят с выдачи",
    "unbound": "Привязка объявления снята",
}


class Fulfillment:
    def __init__(self, engine, providers):
        self.engine = engine
        self.store = engine.store
        self.db = self.store.db
        self.providers = providers
        self.cards_lock = asyncio.Lock()

    def history_snapshot(self, order, cost=None):
        values = order.values()
        data = {"short": order.short, "product": order.product, "buyer": order.buyer,
                "date": values["date"], "credit": values["proceeds"]}
        if order.platform == "Starvell" and order.revenue is not None:
            data["payout"] = payout_summary(order.revenue)
        if order.platform == "GGsel" and order.currency in ("RUB", "USD") and order.revenue is not None:
            fx = self.engine.gg_fx(order.paid)
            data["estimate"] = dict(currency=order.currency, paid=order.paid, revenue=str(order.revenue),
                                    cost=str(cost) if cost is not None else None,
                                    purchase=str(fx.purchase) if fx else None,
                                    credit=str(fx.credit) if fx else None, source=fx.source if fx else None)
            if fx:
                data["payout"] = fx.balance_line(order.revenue, order.currency)
        if order.gross is not None:
            unit = "₽" if order.currency == "RUB" else order.currency
            data["gross"] = f"{order.gross:.2f} {unit}".replace(".", ",")
            if order.revenue is not None and order.revenue <= order.gross:
                data["fees"] = f"{order.gross-order.revenue:.2f} {unit}".replace(".", ",")
        if cost is not None:
            data.update(cost=f"${cost}", profit=self.margin(order, cost), note=self.cost_note(order))
        return json.dumps(data, ensure_ascii=False)

    def margin(self, order, cost):
        revenue = order.revenue
        if revenue is None:
            return "нет данных о зачислении"
        price = Decimal(cost)
        if order.platform == "GGsel":
            fx = self.engine.gg_fx(order.paid)
            if order.currency not in ("RUB", "USD"):
                return "валюта не поддерживается"
            if fx:
                return fx.profit(revenue, order.currency, price)
            return "нет курса ЦБ для расчёта"
        rate = self.engine.rate_for("Starvell")
        if not rate:
            return "нет курса для расчёта"
        net = payout(revenue)
        profit = net - price * rate
        share = f"  ·  {profit / net:.1%}" if net else ""
        return "≈ " + (f"{profit:+.2f} ₽" + share).replace(".", ",")

    def cost_note(self, order):
        if order.platform == "GGsel":
            fx = self.engine.gg_fx(order.paid)
            return fx.note(order.currency) if fx else ""
        return self.engine.star_rate_label if self.engine.rate_for("Starvell") else ""

    def mappings(self, offer):
        return dict(self.db.execute("SELECT provider,sku FROM supplier_items WHERE offer=?", (offer,)))

    def row(self, oid):
        cursor = self.db.cursor()
        cursor.row_factory = sqlite3.Row
        return cursor.execute("SELECT * FROM purchases WHERE oid=?", (oid,)).fetchone()

    def choose(self, token, message=None):
        # The button references an immutable revision of quantity, SKU and price.
        try:
            prefix, job, rev, provider = token.split(":")
            if prefix != "buy" and not (prefix == "cancel" and provider == "order"):
                raise ValueError
            job, rev = int(job), int(rev)
            row = self.db.execute("SELECT options,stage,revision,oid FROM purchases WHERE id=?", (job,)).fetchone()
        except (ValueError, AttributeError):
            return "Некорректная кнопка"
        if row and message and type(message.get("message_id")) is int:
            # Older versions did not save the sendMessage result. A button click
            # carries its original message ID even after the order is complete.
            title = (message.get("text") or "").split("\nВыберите поставщика.")[0][:2200]
            self.remember_card(job, message["message_id"], title)
        if row and row[1] != "offers":
            return CARD_STATUS.get(row[1], "Заказ уже принят")
        if prefix == "cancel":
            changed = self.db.execute("""UPDATE purchases SET stage='cancelled', revision=revision+1,
                reason='Закупка отменена владельцем' WHERE id=? AND revision=? AND stage='offers'""", (job, rev))
            if not changed.rowcount:
                return "Предложение устарело или заказ уже принят"
            logging.info("Заказ %s · владелец отменил закупку до списания", row[3])
            return "Закупка отменена. Заказ на площадке остался без изменений."
        if not row or rev != row[2] or provider not in json.loads(row[0]) or provider not in self.providers:
            return "Предложение устарело или заказ уже принят"
        self.db.execute("UPDATE purchases SET stage='selected',provider=? WHERE id=? AND revision=? AND stage='offers'",
                        (provider, job, rev))
        return "Выбор принят. Проверяю заказ, цену и наличие."

    def hold(self, row, why, *, rejected=False):
        self.db.execute("""UPDATE purchases SET stage='hold',reason=?,
            rejected_reference=CASE WHEN ? THEN reference ELSE rejected_reference END WHERE id=?""",
            (why, rejected, row["id"]))
        logging.error("Заказ %s, поставщик %s: %s", row["oid"], row["provider"], why)

    async def hold_notice(self, row):
        key = f"supplier-hold/{row['id']}"
        if row["rejected_reference"]:
            key += "/" + row["reference"]
        label = "Номер поставщика" if row["remote"] else "ID запроса"
        text = (f"Проверьте заказ {row['oid']} ({row['provider']}). {row['reason']}. "
                f"{label}: {row['remote'] or row['reference']}.")
        if row["rejected_reference"] == row["reference"]:
            text += "\nСверить отказ AppRoute можно в «Заказы» → карточка заказа."
        await self.engine.once(key, lambda: self.engine.telegram.send(text))

    async def reopen_approute(self, oid, reference):
        row = self.row(oid)
        provider = self.providers.get("approute")
        if not provider:
            return "Для сверки подключите AppRoute."
        if (not row or row["stage"] != "hold" or row["provider"] != "approute"
                or row["reference"] != reference or row["rejected_reference"] != reference
                or row["sent"] or row["delivery"] is not None or row["remote"] is not None):
            return "Состояние заказа изменилось. Обновите журнал."
        channel = marketplace(oid)
        api = self.engine.ggsel if channel == "GGsel" else self.engine.api
        if not api or self.engine.stopped[channel].is_set():
            return f"Для сверки подключите {channel}."
        try:
            if not await provider.no_order(reference):
                return "AppRoute не подтвердил отсутствие заказа. Проверьте историю вручную. Закупка заблокирована."
            order = await self.engine.details(oid)
        except Exception as exc:
            self.engine.denied(exc)
            return "Сверка не удалась. Закупка заблокирована. " + self.error(exc)
        if not self.eligible(order, row) or not self.mappings(row["offer"]):
            return "Заказ изменился, закрыт или нет привязки поставщика. Выбор недоступен."
        # AppRoute caches the original response by reference. Keep the failed reference
        # and require an explicit owner selection even if auto mode is enabled.
        changed = self.db.execute("""UPDATE purchases SET stage='offers',provider=NULL,reason=NULL,
            options='{}',revision=revision+1,reference=? WHERE id=? AND reference=? AND stage='hold'
            AND rejected_reference=reference AND sent=0 AND delivery IS NULL AND remote IS NULL""",
            (str(uuid4()), row["id"], reference))
        if not changed.rowcount:
            return "Состояние заказа изменилось. Обновите журнал."
        logging.info("Заказ %s · AppRoute не нашёл заказ по %s · возвращён ручной выбор", oid, reference)
        return (f"{oid} · AppRoute не нашёл заказ по ID запроса. При следующем опросе появится выбор поставщика. "
                "До вашего выбора закупки не будет.")

    async def checked_quote(self, name, sku, quantity, *, for_pricing=False):
        provider = self.providers[name]
        price = await provider.quote(sku, quantity)
        if name == "approute" or (name == "dpgame" and (for_pricing or self.store.get("default_supplier") == "cheapest")):
            available = await provider.balance()
            if available < price:
                raise Unavailable(f"доступно ${available}, нужно ${price}, не хватает ${price - available}")
        return price

    async def offers(self, order, row, mappings):
        problems = {}

        async def quote(name, sku):
            try:
                price = await self.checked_quote(name, sku, order.quantity)
                return name, [sku, format(price.normalize(), "f")]
            except Unavailable as exc:
                problems[name] = str(exc)
                return name, None
            except Exception as exc:
                problems[name] = self.error(exc)
                logging.warning("Котировка %s, заказ %s: %s", name, order.short,
                                str(exc) if isinstance(exc, SupplierError) else type(exc).__name__)
                return name, None

        pairs = await asyncio.gather(*(quote(n, s) for n, s in mappings.items() if n in self.providers))
        options = {name: result for name, result in pairs if result}
        encoded = json.dumps(options, sort_keys=True)
        changed = encoded != row["options"] or row["revision"] == 0
        rev = row["revision"] + int(changed)
        if changed:
            updated = self.db.execute("""UPDATE purchases SET options=?,revision=?
                                         WHERE id=? AND stage='offers' AND revision=?""",
                                      (encoded, rev, row["id"], row["revision"]))
            if not updated.rowcount:
                return
        default = self.store.get("default_supplier")
        auto = self.store.get("supplier_mode") == "auto" and order.created >= float(self.store.get("auto_since", 0))
        if order.platform == "GGsel" and order.created < float(self.store.get("ggsel_start")):
            auto = False
        if default == "cheapest" and options:
            default = min(options, key=lambda n: (Decimal(options[n][1]), n))
        if auto and not row["rejected_reference"] and default in options:
            self.choose(f"buy:{row['id']}:{rev}:{default}")
            return
        names = sorted(options, key=lambda n: (n != default, Decimal(options[n][1]), n))
        buttons = [[{"text": f"{n} · ${options[n][1]}", "callback_data": f"buy:{row['id']}:{rev}:{n}"}] for n in names]
        buttons.append([{"text": "Отменить", "callback_data": f"cancel:{row['id']}:{rev}:order"}])
        text = order.platform + " · " + order.render("#{order} · {buyer}\n{group} · {product}", 2000) + f" × {order.quantity}"
        text += "\n" + order.payment_summary(self.engine.gg_fx(order.paid) if order.platform == "GGsel" else None)
        title = text
        text += "\n\nПрибыль и маржа" if options else "\n\nНет доступных предложений"
        for name in names:
            margin = self.margin(order, options[name][1])
            brand = {"dpgame": "DPGame", "approute": "AppRoute", "fazercards": "FazerCards"}.get(name, name)
            text += f"\n{brand}  {margin}"
        if options and self.cost_note(order):
            text += "\n" + self.cost_note(order)
        unavailable = sorted(set(mappings) - options.keys())
        for name in unavailable:
            text += f"\n{name} · {problems.get(name, 'не подключён')}"

        job = row["id"]
        key = f"supplier-offers/{job}/{rev}"
        preview = hashlib.sha256((text + json.dumps(buttons)).encode()).hexdigest()

        async def send_offer():
            message_id = await self.engine.telegram.offer(text, buttons)
            self.remember_card(job, message_id, title, preview)

        async with self.cards_lock:
            current = self.row(order.id)
            if current["stage"] != "offers" or current["revision"] != rev:
                return
            if self.store.status(key) != "done":
                await self.engine.once(key, send_offer)
                return
            # Same quote, but financial data or the interface may have changed.
            card = self.db.execute("""SELECT message_id,preview FROM purchase_cards WHERE job=? AND shown='offers'
                                      ORDER BY message_id DESC LIMIT 1""", (job,)).fetchone()
            if card and card[1] != preview:
                try:
                    await self.engine.telegram.edit_card(card[0], text, buttons)
                except ApiError as exc:
                    if exc.status != 400:
                        raise
                    self.db.execute("DELETE FROM purchase_cards WHERE message_id=?", (card[0],))
                    logging.warning("Карточка %s недоступна · отправим новый выбор", card[0])
                else:
                    self.db.execute("UPDATE purchase_cards SET title=?,preview=? WHERE message_id=?",
                                    (title, preview, card[0]))
                    return
            elif card:
                return
            await self.engine.once(key + "/replacement", send_offer)

    def remember_card(self, job, message_id, title, preview=None):
        self.db.execute("""INSERT OR IGNORE INTO purchase_cards(message_id,job,title,shown,preview)
                           VALUES(?,?,?,'offers',?)""", (message_id, job, title, preview))

    @staticmethod
    def status_text(title, stage, provider, sent, quantity):
        lines = [title, CARD_STATUS[stage]]
        if provider:
            lines.append("Поставщик: " + provider)
        if stage in ("done", "hold"):
            lines.append(f"Отправлено кодов: {sent} из {quantity}")
        return "\n".join(filter(None, lines))

    async def sync_cards(self):
        # UI delivery is independent from debit/code delivery. Edits can be
        # replayed after a crash, including for orders already closed on Starvell.
        rows = self.db.execute("""SELECT c.message_id,c.title,p.stage,p.provider,p.sent,p.quantity,p.reason
            FROM purchase_cards c JOIN purchases p ON p.id=c.job
            WHERE c.shown != p.stage AND p.stage != 'offers'""").fetchall()
        for mid, title, stage, provider, sent, qty, reason in rows:
            text = self.status_text(title, stage, provider, sent, qty)
            if stage == "hold" and reason:
                text += "\n" + reason
            try:
                await self.engine.telegram.edit_card(mid, text)
            except ApiError as exc:
                logging.warning("Не удалось обновить карточку Telegram %s: %s", mid, exc)
                if exc.status != 400:
                    continue
                # A deleted/uneditable card cannot carry the completion receipt.
                self.db.execute("""UPDATE purchases SET receipt_title=COALESCE(receipt_title,?)
                                   WHERE stage='done' AND id=(SELECT job FROM purchase_cards WHERE message_id=?)""",
                                (title, mid))
                self.db.execute("DELETE FROM purchase_cards WHERE message_id=?", (mid,))
                continue
            self.db.execute("UPDATE purchase_cards SET shown=? WHERE message_id=?", (stage, mid))

        receipts = self.db.execute("""SELECT id,receipt_title,provider,sent,quantity FROM purchases p
            WHERE stage='done' AND receipt_title IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM purchase_cards c WHERE c.job=p.id)
              AND NOT EXISTS (SELECT 1 FROM actions a WHERE a.name='delivery-notice/' || p.id)""").fetchall()
        for job, title, provider, sent, qty in receipts:
            text = self.status_text(title, "done", provider, sent, qty)
            await self.engine.once(f"delivery-notice/{job}", lambda: self.engine.telegram.send(text))

    async def chat(self, order):
        if order.platform == "GGsel":
            return await self.engine.ggsel.chat(order)
        # Only a buyer/seller conversation is suitable for sending redeemable codes.
        ids = (await self.engine.api.chats(self.engine.seller, {order.buyer_id})).get(order.buyer_id, set())
        if len(ids) != 1 or (order.chat and order.chat not in ids):
            return None
        return next(iter(ids))

    def eligible(self, order, row):
        return (order.status == "CREATED" and order.fulfillable and order.offer == row["offer"]
                and order.buyer_id == row["buyer"] and order.quantity == row["quantity"])

    async def start_purchase(self, order, row):
        if order.platform == "Starvell":
            # Old instructions may exceed the new limit. Leave room for the PIN and heading.
            try:
                order.render(self.store.get("instruction", INSTRUCTION), 900)
            except ValueError:
                await self.engine.once(f"instruction/{order.id}", lambda: self.engine.telegram.send(
                    f"Starvell · заказ #{order.short}\nЗакупка ожидает исправления текста. "
                    "Сократите «Автоответы → После выдачи» до 900 символов с учётом подстановок. "
                    "После исправления бот продолжит автоматически."))
                return
        provider = self.providers.get(row["provider"])
        sku, approved = json.loads(row["options"])[row["provider"]]
        mapped = self.mappings(order.offer).get(row["provider"])
        if provider and mapped == sku:
            try:
                price = await self.checked_quote(row["provider"], sku, order.quantity)
            except SupplierError as exc:
                logging.warning("Заказ %s · %s недоступен · %s", order.id, row["provider"], exc)
                price = None
            if price == Decimal(approved):
                if not await self.chat(order):
                    raise ContractError("Не удалось подтвердить чат для выдачи")
                if order.platform == "GGsel":
                    offer = await self.engine.ggsel.offer(order.offer)
                    if offer.get("is_autoselling") is not False or offer.get("post_payment_url"):
                        self.hold(row, "У GGsel включена сторонняя выдача или её статус неизвестен")
                        return
                    if not await self.engine.ggsel.valid_variant(order.offer):
                        self.hold(row, "Проверьте выбранный вариант товара GGsel")
                        return
                current = await self.engine.details(order.id)
                if (self.eligible(current, row) and self.mappings(order.offer).get(row["provider"]) == sku):
                    # Persist the intent before the only call which can debit money.
                    claim = self.db.execute("UPDATE purchases SET stage='charging' WHERE id=? AND stage='selected'",
                                            (row["id"],))
                    if claim.rowcount:
                        try:
                            logging.info("Заказ %s: закупка у %s, количество %s, цена по котировке %s USD",
                                         order.id, provider.name, order.quantity, approved)
                            result = await provider.purchase(sku, order.quantity, row["reference"])
                            self.save_receipt(row, result)
                        except AppRouteRejected as exc:
                            self.hold(row, str(exc), rejected=True)
                        except Exception as exc:
                            self.hold(row, "Результат покупки требует сверки: " + self.error(exc))
                    return
        self.db.execute("UPDATE purchases SET stage='offers',revision=revision+1,options='{}',provider=NULL WHERE id=?", (row["id"],))

    @staticmethod
    def error(exc):
        return str(exc) if isinstance(exc, (SupplierError, ContractError, ApiError)) else type(exc).__name__

    def save_receipt(self, row, result):
        # Save codes before any further network call. Keep them for manual recovery on an ambiguous send.
        self.db.execute("UPDATE purchases SET stage=?,remote=?,delivery=? WHERE id=?",
                        ("ready" if result.codes else "waiting", result.remote,
                         json.dumps(result.codes) if result.codes else None, row["id"]))

    async def deliver(self, order, row):
        chat = await self.chat(order)
        if not chat:
            raise ContractError("Не найден однозначный чат покупателя для выдачи")
        values = json.loads(row["delivery"])
        for idx in range(row["sent"], len(values)):
            current = await self.engine.details(order.id)
            if not self.eligible(current, row) or (current.chat and current.chat != chat):
                self.hold(row, "Статус заказа или чат изменился до выдачи")
                return
            code = values[idx]
            if row["provider"] == "approute":
                # Old ready jobs stored the serial as a suffix of the PIN.
                code = code.partition(" (S/N ")[0].strip()
            if not code:
                self.hold(row, "Пустой код поставщика")
                return
            heading = "Ваш код" if len(values) == 1 else f"Код {idx + 1} из {len(values)}"
            message = f"{heading}\n\n{code}"
            if idx == len(values)-1:
                message += "\n\n" + current.render(self.store.get("instruction", INSTRUCTION), 1600).strip()
            limit = 1000 if current.platform == "Starvell" else 2048
            if len(message.encode("utf-16-le")) // 2 > limit:
                self.hold(row, "Код и инструкция превышают лимит сообщения")
                return
            self.db.execute("UPDATE purchases SET stage='sending' WHERE id=?", (row["id"],))
            try:
                if current.platform == "GGsel":
                    await self.engine.ggsel.send(chat, f"delivery/{row['reference']}/{idx}", message)
                else:
                    await self.engine.api.send(chat, None, message)
            except ApiError as exc:
                self.engine.denied(exc)
                if exc.status == 429:
                    self.db.execute("UPDATE purchases SET stage='ready' WHERE id=?", (row["id"],))
                    raise
                self.hold(row, "Проверьте доставку в чат: " + self.error(exc))
                return
            self.db.execute("UPDATE purchases SET stage='ready',sent=? WHERE id=?", (idx + 1, row["id"]))
        cost = json.loads(row["options"])[row["provider"]][1]
        summary = f"{order.platform} · #{order.short} · {order.buyer}\n{order.product} × {order.quantity}"
        summary += "\n" + order.payment_summary(self.engine.gg_fx(order.paid) if order.platform == "GGsel" else None) + f"\nЗакупка {cost} USD"
        margin = self.margin(order, cost)
        if margin:
            summary += " · " + margin
        if self.cost_note(order):
            summary += "\n" + self.cost_note(order)
        self.db.execute("UPDATE purchases SET stage='done',delivery=NULL,receipt_title=?,history=? WHERE id=?",
                        (summary[:2000], self.history_snapshot(order, cost), row["id"]))
        self.db.execute("UPDATE purchase_cards SET title=? WHERE job=?", (summary[:2000], row["id"]))
        logging.info("Заказ %s: доставка подтверждена, отправлено кодов: %s", order.id, len(values))

    async def process(self, order):
        row = self.row(order.id)
        mappings = self.mappings(order.offer)
        if not row and not mappings:
            return
        if row and row["stage"] == "unbound":
            if not mappings:
                return
            self.db.execute("UPDATE purchases SET stage='offers',revision=revision+1,options='{}',provider=NULL WHERE id=?", (row["id"],))
            row = self.row(order.id)
        if row and row["stage"] in ("done", "cancelled"):
            return
        if row and row["stage"] == "hold":
            await self.hold_notice(row)
            return
        if row and row["stage"] in ("charging", "sending"):
            self.hold(row, "Процесс был прерван во время покупки или отправки. Сверьте историю")
            return
        # GGsel's polling result already comes from purchase/info. Recheck before any debit or send.
        current = order if order.platform == "GGsel" else await self.engine.details(order.id)
        if not row:
            if current.status != "CREATED" or not current.fulfillable or current.offer != order.offer:
                return
            if not current.quantity:
                raise ContractError("В заказе отсутствует корректное количество")
            self.db.execute("""INSERT OR IGNORE INTO purchases(oid,reference,offer,buyer,quantity,history)
                               VALUES(?,?,?,?,?,?)""", (order.id, str(uuid4()), order.offer, current.buyer_id,
                                                      current.quantity, self.history_snapshot(current)))
            row = self.row(order.id)
        # Old Starvell jobs stored buyer's numeric ID. Only re-key a matching
        # authenticated order, never create a second job or change its stage.
        if (current.platform == "Starvell" and row["buyer"].isdigit() and not current.buyer_id.isdigit()
                and current.id == row["oid"] and current.offer == row["offer"] and current.quantity == row["quantity"]
                and self.store.get("seller") and self.store.get("starvell_public_id") == self.engine.seller):
            self.db.execute("UPDATE purchases SET buyer=? WHERE id=? AND buyer=?",
                            (current.buyer_id, row["id"], row["buyer"]))
            row = self.row(order.id)
        if not self.eligible(current, row):
            if row["stage"] in ("offers", "selected"):
                self.db.execute("UPDATE purchases SET stage='cancelled' WHERE id=?", (row["id"],))
            else:
                self.hold(row, "Оплаченный поставщику заказ изменился на площадке")
            return
        if row["stage"] == "offers":
            await self.offers(current, row, mappings)
            row = self.row(order.id)
        if row["stage"] == "selected":
            await self.start_purchase(current, row)
        elif row["stage"] == "waiting":
            provider = self.providers.get(row["provider"])
            if not provider:
                raise ContractError("Верните настройки выбранного поставщика для получения кодов")
            sku = json.loads(row["options"])[row["provider"]][0]
            try:
                self.save_receipt(row, await provider.poll(row["remote"], sku, row["quantity"]))
            except FailedOrder as exc:
                self.hold(row, self.error(exc))
        row = self.row(order.id)
        if row["stage"] == "ready":
            await self.deliver(current, row)
        elif row["stage"] == "hold":
            await self.hold_notice(row)

    async def reconcile(self, active, platform="Starvell"):
        async with self.cards_lock:
            await self.sync_cards()
        # Also surface orders closed/refunded while the process was offline.
        for oid, stage in self.db.execute("SELECT oid,stage FROM purchases WHERE stage NOT IN ('done','cancelled','unbound')").fetchall():
            if marketplace(oid) != platform or oid in active:
                continue
            row = self.row(oid)
            if stage == "hold":
                await self.hold_notice(row)
                continue
            if not self.store.is_bound(row["offer"]):
                if stage in ("offers", "selected"):
                    # No charge was attempted. Invalidate this job and all its old buttons.
                    # Keep its ID so an unrelated future job cannot reuse the button token.
                    self.db.execute("UPDATE purchases SET stage='unbound', revision=revision+1 WHERE id=?", (row["id"],))
                else:
                    self.hold(row, "Привязка снята после начала закупки. Сверьте выдачу")
                    await self.hold_notice(self.row(oid))
                continue
            current = await self.engine.details(oid)
            if current.status != "CREATED" or not current.fulfillable:
                if stage in ("offers", "selected"):
                    self.db.execute("UPDATE purchases SET stage='cancelled' WHERE oid=?", (oid,))
                else:
                    self.hold(row, "Заказ закрыт. Проверьте уже начатую закупку")
