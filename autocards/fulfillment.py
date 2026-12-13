import asyncio
from decimal import Decimal
import json
import logging
import sqlite3
import time
from uuid import uuid4

from .api import ApiError
from .models import ContractError
from .plugins.suppliers.base import FailedOrder, SupplierError, Unavailable


INSTRUCTION = "Активируйте код в соответствующем сервисе. Если всё получилось, будем рады отзыву!"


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
            if prefix != "buy":
                raise ValueError
            job, rev = int(job), int(rev)
            row = self.db.execute("SELECT options,stage,revision FROM purchases WHERE id=?", (job,)).fetchone()
        except (ValueError, AttributeError):
            return "Некорректная кнопка"
        if row and message and type(message.get("message_id")) is int:
            # Older versions did not save the sendMessage result. A button click
            # carries its original message ID even after the order is complete.
            title = (message.get("text") or "").split("\nВыберите поставщика.")[0][:2200]
            self.remember_card(job, message["message_id"], title)
        if row and row[1] != "offers":
            return CARD_STATUS.get(row[1], "Заказ уже принят")
        if not row or rev != row[2] or provider not in json.loads(row[0]) or provider not in self.providers:
            return "Предложение устарело или заказ уже принят"
        self.db.execute("UPDATE purchases SET stage='selected',provider=? WHERE id=? AND revision=? AND stage='offers'",
                        (provider, job, rev))
        return "Выбор принят. Проверяю заказ, цену и наличие."

    def hold(self, row, why):
        self.db.execute("UPDATE purchases SET stage='hold',reason=? WHERE id=?", (why, row["id"]))
        logging.error("Заказ %s, поставщик %s: %s", row["oid"], row["provider"], why)

    async def hold_notice(self, row):
        await self.engine.once(f"supplier-hold/{row['id']}", lambda: self.engine.telegram.send(
            f"Проверьте заказ {row['oid']} ({row['provider']}). {row['reason']}. Номер поставщика: "
            f"{row['remote'] or row['reference']}."))

    async def offers(self, order, row, mappings):
        async def quote(name, sku):
            try:
                price = await self.providers[name].quote(sku, order.quantity)
                return name, [sku, format(price.normalize(), "f")]
            except Unavailable:
                return name, None
            except Exception as exc:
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
        if auto and default in options:
            self.choose(f"buy:{row['id']}:{rev}:{default}")
            return
        names = sorted(options, key=lambda n: (n != default, n))
        buttons = [[{"text": f"{n} · ${options[n][1]}", "callback_data": f"buy:{row['id']}:{rev}:{n}"}] for n in names]
        text = order.render("#{order} · {buyer}\n{group} · {product}", 2000) + f" × {order.quantity}"
        text += "\nК получению до вывода: " + order.values()["proceeds"]
        title = text
        text += "\nВыберите поставщика. Цена в USD за весь заказ." if options else "\nДоступных предложений пока нет."
        unavailable = sorted(set(mappings) - options.keys())
        if unavailable:
            text += "\nНедоступны: " + ", ".join(unavailable)
        async def send_offer():
            message_id = await self.engine.telegram.offer(text, buttons)
            self.remember_card(row["id"], message_id, title)

        await self.engine.once(f"supplier-offers/{row['id']}/{rev}", send_offer)

    def remember_card(self, job, message_id, title):
        self.db.execute("INSERT OR IGNORE INTO purchase_cards VALUES(?,?,?,'offers')", (message_id, job, title))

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
        rows = self.db.execute("""SELECT c.message_id,c.title,p.stage,p.provider,p.sent,p.quantity
            FROM purchase_cards c JOIN purchases p ON p.id=c.job
            WHERE c.shown != p.stage AND p.stage != 'offers'""").fetchall()
        for mid, title, stage, provider, sent, qty in rows:
            text = self.status_text(title, stage, provider, sent, qty)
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
        # Only a buyer/seller conversation is suitable for sending redeemable codes.
        ids = (await self.engine.api.chats(self.engine.seller)).get(order.buyer_id, set())
        if len(ids) != 1 or (order.chat and order.chat not in ids):
            return None
        return next(iter(ids))

    def eligible(self, order, row):
        return (order.status == "CREATED" and order.fulfillable and order.offer == row["offer"]
                and order.buyer_id == row["buyer"] and order.quantity == row["quantity"])

    async def start_purchase(self, order, row):
        provider = self.providers.get(row["provider"])
        sku, approved = json.loads(row["options"])[row["provider"]]
        mapped = self.mappings(order.offer).get(row["provider"])
        if provider and mapped == sku:
            try:
                price = await provider.quote(sku, order.quantity)
            except Unavailable:
                price = None
            if price == Decimal(approved):
                if not await self.chat(order):
                    raise ContractError("Не удалось подтвердить чат для выдачи")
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
                        except Exception as exc:
                            self.hold(row, "Результат покупки требует сверки: " + self.error(exc))
                    return
        self.db.execute("UPDATE purchases SET stage='offers',options='{}',provider=NULL WHERE id=?", (row["id"],))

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
            message = f"Заказ #{current.short} · {idx+1}/{len(values)}\n{values[idx]}"
            if idx == len(values)-1:
                message += "\n" + current.render(self.store.get("instruction", INSTRUCTION), 1600)
            if len(message.encode("utf-16-le")) // 2 > 2048:
                self.hold(row, "Код и инструкция превышают лимит сообщения")
                return
            self.db.execute("UPDATE purchases SET stage='sending' WHERE id=?", (row["id"],))
            try:
                await self.engine.api.paced("/messages/send", {"chatId": chat, "content": message})
            except ApiError as exc:
                if exc.status == 429:
                    self.db.execute("UPDATE purchases SET stage='ready' WHERE id=?", (row["id"],))
                    raise
                self.hold(row, "Проверьте доставку в чат: " + self.error(exc))
                return
            self.db.execute("UPDATE purchases SET stage='ready',sent=? WHERE id=?", (idx + 1, row["id"]))
        self.db.execute("UPDATE purchases SET stage='done',delivery=NULL,receipt_title=? WHERE id=?",
                        (f"#{order.short} · {order.buyer}\n{order.product}"[:2000], row["id"]))
        logging.info("Заказ %s: доставка подтверждена, отправлено кодов: %s", order.id, len(values))

    async def process(self, order):
        row = self.row(order.id)
        mappings = self.mappings(order.offer)
        if not row and not mappings:
            return
        if row and row["stage"] == "unbound":
            if not mappings:
                return
            self.db.execute("UPDATE purchases SET stage='offers',options='{}',provider=NULL WHERE id=?", (row["id"],))
            row = self.row(order.id)
        if row and row["stage"] in ("done", "cancelled"):
            return
        if row and row["stage"] == "hold":
            await self.hold_notice(row)
            return
        if row and row["stage"] in ("charging", "sending"):
            self.hold(row, "Процесс был прерван во время покупки или отправки. Сверьте историю")
            return
        current = await self.engine.details(order.id)
        if not row:
            if current.status != "CREATED" or not current.fulfillable or current.offer != order.offer:
                return
            if not current.quantity:
                raise ContractError("В заказе отсутствует корректное количество")
            self.db.execute("""INSERT OR IGNORE INTO purchases(oid,reference,offer,buyer,quantity)
                               VALUES(?,?,?,?,?)""", (order.id, str(uuid4()), order.offer, current.buyer_id, current.quantity))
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

    async def reconcile(self, active):
        await self.sync_cards()
        # Also surface orders closed/refunded while the process was offline.
        for oid, stage in self.db.execute("SELECT oid,stage FROM purchases WHERE stage NOT IN ('done','cancelled','unbound')").fetchall():
            if oid in active:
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
