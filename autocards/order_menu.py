"""Owner order history. Never load the delivery payload into a screen."""
import json
import logging
import re
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from .fulfillment import CARD_STATUS
from .ggsel_pricing import display
from .models import ContractError, marketplace
from .rates import MOSCOW, day, ensure_quote
from .supplier_menu import BRANDS


# Never write reconstructed text back to receipt_title. That field also drives
# the notification outbox and changing it could resend old delivery notices.
FIELDS = """oid,stage,provider,quantity,offer,history,sent,remote,reason,options,
            COALESCE(NULLIF(receipt_title,''), (SELECT title FROM purchase_cards
            WHERE job=purchases.id ORDER BY message_id DESC LIMIT 1))"""


def legacy_history(title):
    data = {}
    lines = (title or "").splitlines()
    if not lines:
        return data
    header = re.match(r"^(?:(?:Starvell|GGsel) · )?#([\w-]+)(?: · (.+))?$", lines[0])
    if header:
        data["short"], data["buyer"] = header.groups()
        if len(lines) > 1 and " × " in lines[1]:
            data["product"] = lines[1].rsplit(" × ", 1)[0]
    for line in lines[2:]:
        if line.startswith(("После комиссий: ", "К получению до вывода: ")):
            data["credit"] = line.partition(": ")[2]
        elif line.startswith("Оплата "):
            data["gross"], _, data["fees"] = line[7:].partition(" · Удержано ")
        elif line.startswith("Закупка "):
            cost, _, profit = line[8:].partition(" · ")
            data["cost"] = "$" + cost[:-4] if cost.endswith(" USD") else cost
            data["profit"] = profit.removeprefix("прибыль ")
        elif line.startswith(("≈ ", "Вывод на карту ", "Курс ")) or re.match(r"^\d+[,.]\d+ ₽/\$", line):
            data["note"] = line
    return data


class OrderMenu:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.actions = {}
        self.editing = None
        self.selected = None

    def open(self, platform=None, view="Все", page=0):
        self.selected = self.editing = None
        self.location = platform, view, page
        self.actions = {}
        where = ["1"]
        if platform:
            where.append("oid LIKE 'ggsel:%'" if platform == "GGsel" else "oid NOT LIKE 'ggsel:%'")
        if view == "Выданные":
            where.append("stage='done'")
        elif view == "В работе":
            where.append("stage NOT IN ('done','cancelled','unbound')")
        query = " FROM purchases WHERE " + " AND ".join(where)
        db = self.store.db
        count = db.execute("SELECT COUNT(*)" + query).fetchone()[0]
        rows = db.execute("SELECT " + FIELDS + query +
                          " ORDER BY id DESC LIMIT 7 OFFSET ?", (page * 6,)).fetchall()
        title = platform + " — " + self.engine.connections[platform].split(" · ")[0] if platform else "Заказы"
        lines = [title, f"{view} · {count}"]
        buttons = []
        if not page and view != "Выданные":
            for o in self.engine.active.values():
                if (not platform or o.platform == platform) and not db.execute(
                        "SELECT 1 FROM purchases WHERE oid=?", (o.id,)).fetchone():
                    lines.append(f"\n{o.platform} · #{o.short} · {o.product[:60]} × {o.quantity or '—'}")
        for row in rows[:6]:
            item = self.describe(row)
            label = item["label"]
            lines.append(f'\n{label} · {item["brand"]}\n{item["product"][:70]} × {row[3]}\n{item["status"]}')
            action = f"{len(buttons)+1}. {label} ›"
            self.actions[action] = row[0]
            buttons.append([action])
        if not count and len(lines) == 2:
            lines.append("\nВыданных заказов пока нет." if view == "Выданные" else "\nЗдесь пока нет заказов.")
        if page or len(rows) > 6:
            buttons.append((["‹ Новее"] if page else []) + (["Старее ›"] if len(rows) > 6 else []))
        buttons.append(["Все", "В работе", "Выданные"])
        if not platform:
            buttons.append(["Заказы Starvell", "Заказы GGsel"])
            if self.store.unresolved():
                buttons.append(["Проверить отправки"])
            if db.execute("SELECT 1 FROM purchases WHERE stage='offers'").fetchone():
                buttons.append(["Повторить запросы выбора"])
        buttons.append(["Площадки" if platform else "Меню"] + (["Заказы"] if platform else []))
        return "\n".join(lines), buttons

    def describe(self, row):
        oid, stage, provider, qty, offer, history, sent, remote, reason, options, title = row
        data = json.loads(history) if history else legacy_history(title)
        quote = json.loads(options).get(provider)
        if not isinstance(quote, list) or len(quote) != 2:
            quote = None
        if not data.get("product"):
            saved = self.store.db.execute("""SELECT label FROM supplier_items
                WHERE offer=? AND provider=? AND sku=? AND label<>''""",
                (offer, provider, quote[0] if quote else None)).fetchone()
            if not saved:
                saved = self.store.db.execute("SELECT title FROM gg_listings WHERE offer=?", (offer,)).fetchone()
            data["product"] = saved[0] if saved else "Название не сохранено"
        data["product"] = " ".join(data["product"].split())
        if stage == "done" and not data.get("cost") and quote:
            data["cost"] = f"${quote[1]}"
        short = data.get("short") or oid.removeprefix("ggsel:")[:10]
        data.update(label=f"{marketplace(oid)} · #{short}", brand=BRANDS.get(provider, provider or "не выбран"),
                    status=CARD_STATUS.get(stage, "Ожидает выбора"), sent=sent, quantity=qty, remote=remote, reason=reason)
        return data

    @staticmethod
    def estimate_inputs(item):
        if item.get("estimate"):
            return item["estimate"]
        # Older structured snapshots contain formatted amounts and a Moscow date.
        # Never try to infer prices from product names, chat messages or codes.
        credit = re.fullmatch(r"([0-9]+(?:[.,][0-9]+)?) (₽|USD)", item.get("credit") or "")
        cost = re.fullmatch(r"\$([0-9]+(?:[.,][0-9]+)?)", item.get("cost") or "")
        if not credit or not cost or not item.get("date"):
            return None
        try:
            paid = datetime.strptime(item["date"], "%d.%m.%Y").replace(tzinfo=MOSCOW).timestamp()
        except ValueError:
            return None
        return dict(currency="RUB" if credit[2] == "₽" else "USD", paid=paid,
                    revenue=credit[1].replace(",", "."), cost=cost[1].replace(",", "."))

    async def prepare(self, value):
        oid = self.actions.get(value)
        if not oid or marketplace(oid) != "GGsel":
            return
        row = self.store.db.execute("SELECT history FROM purchases WHERE oid=?", (oid,)).fetchone()
        if not row or not row[0]:
            return
        data = json.loads(row[0])
        estimate = self.estimate_inputs(data)
        if not estimate or data.get("settled"):
            return
        try:
            if not estimate.get("credit"):
                await ensure_quote(self.engine, day(estimate["paid"]))
            await ensure_quote(self.engine, day())
        except ContractError as exc:
            logging.warning("История GGsel · %s", exc)

    def financial_details(self, item):
        if item.get("settled"):
            received, spent = map(Decimal, item["settled"])
            profit = received - spent
            margin = f" · {profit / received:.1%}".replace(".", ",") if received else ""
            item.update(payout=f"Получено · {display(received)} ₽",
                        cost=f"{display(spent)} ₽", profit=f"{display(profit)} ₽{margin}",
                        note="По фактическим суммам владельца")
            return
        estimate = self.estimate_inputs(item)
        if not estimate:
            return
        item["estimate"] = estimate
        fx = self.engine.gg_fx() if estimate.get("credit") else self.engine.gg_fx(estimate["paid"])
        if not fx:
            item["note"] = "Нет свежего курса. Показаны данные при выдаче."
            if item.get("credited_usd"):
                item["payout"] = f'Баланс · ${item["credited_usd"]}'
                item.pop("profit", None)
            return
        if estimate.get("credit"):
            fx = replace(fx, credit=Decimal(estimate["credit"]), source=estimate["source"])
        if estimate.get("purchase"):
            fx = replace(fx, purchase=Decimal(estimate["purchase"]))
        revenue, currency = Decimal(estimate["revenue"]), estimate["currency"]
        if item.get("credited_usd"):
            revenue, currency = Decimal(item["credited_usd"]), "USD"
        item["payout"] = fx.balance_line(revenue, currency)
        if item.get("credited_usd"):
            item["payout"] = item["payout"].replace("Баланс ≈", "Баланс по вводу ·")
        item["note"] = "Прогноз при выводе сегодня\n" + fx.note(currency)
        if estimate.get("cost"):
            item["profit"] = fx.profit(revenue, currency, Decimal(estimate["cost"]))

    def settlement(self, value):
        back = [["‹ К заказу", "Меню"]]
        if value == "‹ К заказу":
            self.editing = None
            return self.detail(self.selected)
        if value == "Учесть выплату":
            self.editing = "amounts"
            return ("Фактическая прибыль GGsel\n\nВведите две суммы в рублях через пробел за весь заказ. "
                    "Сначала сколько пришло на карту после всех комиссий, затем сколько стоила закупка.\n\n"
                    "Например 275,50 180,00\nЭто только запись в истории.", back)
        if value == "Уточнить зачисление":
            self.editing = "usd"
            return ("Укажите сумму в долларах за весь заказ из строки «К зачислению на счёт» GGsel. "
                    "Например 8,61. Если сумма примерная, её можно уточнить позже.", back)
        if self.editing in ("amounts", "usd"):
            fields = value.replace(",", ".").split()
            if self.editing == "usd":
                if len(fields) != 1 or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", fields[0]):
                    return "Введите сумму в долларах, например 8,61.", back
                self.editing = fields
                return (f"GGsel · #{self.selected.removeprefix('ggsel:')}\nНа баланс · ${fields[0]}\n"
                        "Использовать эту сумму для расчёта вывода?", [["Сохранить суммы"]] + back)
            if len(fields) != 2 or not all(re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", f) for f in fields):
                return "Нужны две суммы в рублях, например 275,50 180,00.", back
            received, spent = map(Decimal, fields)
            self.editing = fields
            return (f"GGsel · #{self.selected.removeprefix('ggsel:')}\nПолучено · {display(received)} ₽\n"
                    f"Закупка · {display(spent)} ₽\nПрибыль · {display(received - spent)} ₽\n\n"
                    "Сохранить эти суммы в истории заказа?", [["Сохранить суммы"]] + back)
        if value == "Сохранить суммы" and isinstance(self.editing, list):
            db = self.store.db
            row = db.execute("SELECT " + FIELDS + " FROM purchases WHERE oid=? AND stage='done'",
                             (self.selected,)).fetchone()
            if not row:
                return self.open(*self.location)
            data = json.loads(row[5]) if row[5] else legacy_history(row[-1])
            if len(self.editing) == 1:
                data["credited_usd"] = self.editing[0]
            else:
                data["settled"] = self.editing
            db.execute("UPDATE purchases SET history=? WHERE oid=? AND stage='done'",
                       (json.dumps(data, ensure_ascii=False), self.selected))
            self.editing = None
            return self.detail(self.selected)

    def handle(self, value):
        platform, view, page = self.location
        if value in ("Все", "В работе", "Выданные"):
            return self.open(platform, value)
        if value in ("‹ Новее", "Старее ›"):
            return self.open(platform, view, max(0, page + (1 if value == "Старее ›" else -1)))
        if value == "‹ К заказам":
            return self.open(*self.location)
        if (self.selected and self.selected.startswith("ggsel:") and value and
                (value in ("Учесть выплату", "Уточнить зачисление", "‹ К заказу", "Сохранить суммы") or
                 (self.editing in ("amounts", "usd") and re.match(r"[\d+.,-]", value)))):
            return self.settlement(value)
        oid = self.actions.get(value)
        if not oid:
            return None
        self.editing = None
        return self.detail(oid)

    def detail(self, oid):
        row = self.store.db.execute("SELECT " + FIELDS + " FROM purchases WHERE oid=?", (oid,)).fetchone()
        if not row:
            return self.open(*self.location)
        item = self.describe(row)
        buttons = [["‹ К заказам", "Меню"]]
        self.selected = None
        if marketplace(oid) == "GGsel":
            self.financial_details(item)
            if row[1] == "done":
                self.selected = oid
                buttons.insert(0, ["Учесть выплату"])
                if item.get("estimate") and not item.get("settled"):
                    buttons.insert(0, ["Уточнить зачисление"])
        lines = [item["label"], item["status"], "", f'{item["product"]} × {item["quantity"]}']
        for field, label in (("date", "Дата заказа"), ("buyer", "Покупатель")):
            if item.get(field):
                lines.append(f"{label} · {item[field]}")
        lines.extend(["", f'Поставщик · {item["brand"]}', f'Кодов отправлено · {item["sent"]} из {item["quantity"]}', ""])
        fee_label = "Комиссии покупателя" if marketplace(oid) == "Starvell" else "Удержано"
        for field, label in (("gross", "Оплата"), ("fees", fee_label), ("credit", "К зачислению"),
                             ("cost", "Закупка"), ("profit", "Прибыль")):
            if item.get(field):
                lines.append(f"{label} · {item[field]}")
            elif row[1] == "done" and field in ("credit", "cost", "profit"):
                lines.append(f"{label} · нет данных")
            if field == "credit" and item.get("payout"):
                lines.append(item["payout"])
        if item.get("note"):
            lines.append(item["note"])
        if item["remote"]:
            lines.append(f'\nНомер закупки · {item["remote"]}')
        if item["reason"]:
            lines.append("\n" + item["reason"])
        return "\n".join(lines), buttons
