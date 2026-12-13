import asyncio
from decimal import Decimal
import logging
import time

from .plugins.suppliers.base import CatalogEntry, SupplierError, Unavailable, matches

from .fulfillment import CARD_STATUS, INSTRUCTION
from .models import offer_id, validate_template


BRANDS = {"dpgame": "DPGame", "approute": "AppRoute", "fazercards": "FazerCards"}
BUTTONS = [["Основной поставщик", "Режим выдачи"], ["Инструкция покупателю", "Журнал закупок"], ["Где отвечать", "Меню"]]


class SupplierMenu:
    def __init__(self, flow):
        self.flow = flow
        self.step = None
        self.provider = None
        self.entries = []
        self.filtered = []
        self.options = {}
        self.page = 0
        self.offer = None
        self.selected = None

    def search_hint(self):
        if self.provider == "dpgame":
            return "Введите название позиции, например 50 Robux."
        return "Введите название бренда, например Roblox. Затем выберите регион и номинал."

    def save(self, sku, label=""):
        self.flow.providers[self.provider].validate(sku)
        self.flow.db.execute("INSERT OR REPLACE INTO supplier_items(offer,provider,sku,label) VALUES(?,?,?,?)",
                             (self.offer, self.provider, sku, label))
        self.step = None

    def page_view(self):
        self.options = {}
        start = self.page * 8
        for i, entry in enumerate(self.filtered[start:start + 8], start + 1):
            self.options[f"{i}. {entry.name[:75]}"] = entry
        buttons = [[name] for name in self.options]
        nav = []
        if start:
            nav.append("Предыдущие")
        if start + 8 < len(self.filtered):
            nav.append("Следующие")
        if nav:
            buttons.append(nav)
        buttons.append(["Новый поиск", "Меню"])
        text = f"Найдено: {len(self.filtered)}. Выберите строку или введите фильтр, например 50."
        return text, buttons

    @staticmethod
    def usd(amount):
        return format(amount.normalize(), "f").replace(".", ",") + " USD"

    @classmethod
    async def purchase_terms(cls, provider, sku):
        reads = [provider.quote(sku, 1)]
        if provider.name == "dpgame":
            reads.append(provider.balance())
        price, *balances = await asyncio.gather(*reads, return_exceptions=True)
        lines = []
        if isinstance(price, Decimal):
            lines.append("Закупка 1 кода: " + cls.usd(price))
        elif isinstance(price, Unavailable):
            lines.append("Закупка 1 кода сейчас недоступна.")
        else:
            lines.append("Не удалось получить цену за код.")
        if balances:
            balance = balances[0]
            if isinstance(balance, Decimal):
                lines.append("Баланс DPGame: " + cls.usd(balance))
                if isinstance(price, Decimal):
                    if balance >= price:
                        lines.append("После покупки 1 кода останется: " + cls.usd(balance - price))
                    else:
                        lines.append("Для покупки 1 кода не хватает: " + cls.usd(price - balance))
            else:
                lines.append("Баланс DPGame: не удалось получить.")
        return lines

    async def item_preview(self):
        provider = self.flow.providers[self.provider]
        lines = [BRANDS[self.provider] + " · " + (self.selected.name or "Товар для привязки"),
                 f"Номер товара в каталоге: {self.selected.sku}",
                 f"https://starvell.com/offers/{self.offer}", ""]
        lines.extend(await self.purchase_terms(provider, self.selected.sku))
        lines.append("\nПривязка бесплатна. Закупка выполняется при обработке заказа.")
        return "\n".join(lines), [["Подтвердить привязку"], ["Обновить данные", "Новый поиск"], ["Меню"]]

    async def browse(self, value):
        provider = self.flow.providers[self.provider]
        if value == "Новый поиск":
            self.step = "search"
            return self.search_hint(), [["Меню"]]
        try:
            if self.step == "search":
                self.entries = await provider.search(value)
                if not self.entries:
                    return "Совпадений нет. " + self.search_hint(), [["Меню"]]
                self.step = "results"
            elif value in self.options:
                entry = self.options[value]
                if not entry.category:
                    provider.validate(entry.sku)
                    self.selected = entry
                    self.step = "confirm_sku"
                    return await self.item_preview()
                self.entries = await provider.variants(entry)
            elif value == "Предыдущие" or value == "Следующие":
                last = max(0, (len(self.filtered) - 1) // 8)
                self.page = max(0, min(last, self.page + (1 if value == "Следующие" else -1)))
                return self.page_view()
            else:
                self.filtered = [entry for entry in self.entries if matches(entry.name, value)]
                self.page = 0
                return self.page_view()
        except (ValueError, KeyError, TypeError, SupplierError) as exc:
            detail = str(exc) if isinstance(exc, SupplierError) else type(exc).__name__
            logging.warning("Каталог %s: %s", self.provider, detail)
            return f"Не удалось прочитать каталог {self.provider} ({detail}). Повторите поиск.", [["Новый поиск", "Меню"]]
        self.filtered = self.entries
        self.page = 0
        return self.page_view()

    def handle(self, value):
        store = self.flow.store
        providers = self.flow.providers
        if value in ("Настройки выдачи", "Поставщики"):
            self.step = None
            mode = "автоматический" if store.get("supplier_mode") == "auto" else "с подтверждением"
            default = store.get("default_supplier")
            return f"Настройки выдачи\n\nРежим — {mode}\nОсновной поставщик — {BRANDS.get(default, default or 'не выбран')}", BUTTONS
        if self.step == "confirm_sku":
            if value == "Новый поиск":
                self.step = "search"
                return "Введите название из каталога.", [["Меню"]]
            if value != "Подтвердить привязку":
                return "Подтвердите выбранную позицию или начните новый поиск.", [["Подтвердить привязку"], ["Новый поиск", "Меню"]]
            self.save(self.selected.sku, self.selected.name)
            return f"Сохранено: {BRANDS[self.provider]} · {self.selected.name or self.selected.sku} для объявления {self.offer}.", BUTTONS
        if self.step in ("link", "unlink"):
            if self.step == "link":
                url, _, sku = value.partition(" ")
                self.offer = offer_id(url)
                if not sku.strip():
                    self.step = "search"
                    return self.search_hint(), [["Меню"]]
                sku = sku.strip()
                providers[self.provider].validate(sku)
                self.selected = CatalogEntry(sku, "")
                self.step = "confirm_sku"
                return "Проверьте выбранный товар.", [["Подтвердить привязку"], ["Меню"]]
            else:
                self.flow.db.execute("DELETE FROM supplier_items WHERE offer=? AND provider=?", (offer_id(value), self.provider))
            self.step = None
            return "Привязки сохранены.", BUTTONS
        if self.step == "default":
            name = value.lower()
            if name not in providers:
                raise ValueError("Выберите подключённого поставщика")
            store.put("default_supplier", name)
            self.step = None
            return "Основной поставщик сохранён.", BUTTONS
        if self.step == "instruction":
            validate_template(value, 1600)
            store.put("instruction", value)
            self.step = None
            return "Инструкция для выдачи сохранена.", BUTTONS
        if self.step == "mode":
            if value not in ("По подтверждению", "Авто у основного"):
                raise ValueError("Выберите режим выдачи")
            if value == "Авто у основного" and store.get("default_supplier") not in providers:
                raise ValueError("Сначала выберите подключённого основного поставщика")
            store.put("auto_since", time.time())
            store.put("supplier_mode", "auto" if value == "Авто у основного" else "manual")
            self.step = None
            return "Режим сохранён.", BUTTONS
        if value == "Основной поставщик":
            if not providers:
                return "Сначала подключите один из API в разделе «Плагины».", BUTTONS
            self.step = "default"
            return "Выберите основной сервис для выдачи.", [[BRANDS.get(n,n)] for n in sorted(providers)] + [["Меню"]]
        if value == "Режим выдачи":
            self.step = "mode"
            return "Авто разрешает покупку у основного поставщика для новых заказов.", [["По подтверждению", "Авто у основного"], ["Меню"]]
        if value == "Инструкция покупателю":
            self.step = "instruction"
            return "Введите текст после кодов. Сейчас:\n" + store.get("instruction", INSTRUCTION), [["Меню"]]
        if value == "Повторить запросы выбора":
            self.flow.db.execute("UPDATE purchases SET revision=revision+1,options='{}' WHERE stage='offers'")
            return "Бот повторно пришлёт предложения на следующем опросе.", BUTTONS
        if value == "Журнал закупок":
            rows = self.flow.db.execute("""SELECT oid,stage,provider,remote,reason FROM purchases ORDER BY id DESC LIMIT 20""")
            lines = [" · ".join(filter(None, (oid, CARD_STATUS.get(stage, "Ожидает выбора поставщика"),
                                               provider, remote, reason))) for oid, stage, provider, remote, reason in rows]
            waiting = self.flow.db.execute("SELECT COUNT(*) FROM purchases WHERE stage='offers'").fetchone()[0]
            text = "\n".join(lines) or "Закупок пока нет."
            if waiting:
                text += f"\n\nЖдут выбора: {waiting}. Можно повторно прислать кнопки с ценами для этих заказов."
                return text, [["Повторить запросы выбора"], ["Настройки выдачи", "Меню"]]
            return text, BUTTONS
        return None
