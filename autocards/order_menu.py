"""Owner order history. Never load the delivery payload into a screen."""
import json
import re

from .fulfillment import CARD_STATUS
from .models import marketplace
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

    def open(self, platform=None, view="Все", page=0):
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

    def handle(self, value):
        platform, view, page = self.location
        if value in ("Все", "В работе", "Выданные"):
            return self.open(platform, value)
        if value in ("‹ Новее", "Старее ›"):
            return self.open(platform, view, max(0, page + (1 if value == "Старее ›" else -1)))
        if value == "‹ К заказам":
            return self.open(*self.location)
        oid = self.actions.get(value)
        if not oid:
            return None
        row = self.store.db.execute("SELECT " + FIELDS + " FROM purchases WHERE oid=?", (oid,)).fetchone()
        if not row:
            return self.open(*self.location)
        item = self.describe(row)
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
                if field == "credit" and item.get("payout"):
                    lines.append(item["payout"])
            elif row[1] == "done" and field in ("credit", "cost", "profit"):
                lines.append(f"{label} · нет данных")
        if item.get("note"):
            lines.append(item["note"])
        if item["remote"]:
            lines.append(f'\nНомер закупки · {item["remote"]}')
        if item["reason"]:
            lines.append("\n" + item["reason"])
        return "\n".join(lines), [["‹ К заказам", "Меню"]]
