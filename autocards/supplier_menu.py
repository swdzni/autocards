import logging
import time

from .plugins.suppliers.base import SupplierError, matches

from .fulfillment import INSTRUCTION
from .models import offer_id, validate_template


BUTTONS = [["Связать позицию", "Убрать позицию"], ["Основной поставщик", "Режим выдачи"],
           ["Инструкция покупателю", "Журнал закупок"], ["Обновить предложения", "Меню"]]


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

    async def browse(self, value):
        provider = self.flow.providers[self.provider]
        if value == "Новый поиск":
            self.step = "search"
            return "Введите название в каталоге, например Roblox.", [["Меню"]]
        try:
            if self.step == "search":
                self.entries = await provider.search(value)
                if not self.entries:
                    return "Совпадений нет. Введите название бренда, например Roblox.", [["Меню"]]
                self.step = "results"
            elif value in self.options:
                entry = self.options[value]
                if not entry.category:
                    provider.validate(entry.sku)
                    self.selected = entry
                    self.step = "confirm_sku"
                    return (f"https://starvell.com/offers/{self.offer}\n{self.provider} · {entry.name}\n"
                            f"SKU: {entry.sku}\nОдна единица объявления = один код этой позиции.",
                            [["Подтвердить привязку"], ["Новый поиск", "Меню"]])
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
        if value == "Поставщики":
            self.step = None
            mode = "авто" if store.get("supplier_mode") == "auto" else "с подтверждением"
            links = [" · ".join(filter(None, (offer, name, label, sku))) for offer, name, sku, label in
                     self.flow.db.execute("SELECT offer,provider,sku,label FROM supplier_items ORDER BY offer,provider")]
            return ("Подключены: " + (", ".join(providers) or "заполните URL и ключи в .env") +
                    f"\nРежим: {mode}\nОсновной: {store.get('default_supplier', 'не выбран')}\n" + "\n".join(links)), BUTTONS
        if self.step == "confirm_sku":
            if value == "Новый поиск":
                self.step = "search"
                return "Введите название из каталога.", [["Меню"]]
            if value != "Подтвердить привязку":
                return "Подтвердите выбранную позицию или начните новый поиск.", [["Подтвердить привязку"], ["Новый поиск", "Меню"]]
            self.save(self.selected.sku, self.selected.name)
            return f"Сохранено: {self.provider} · {self.selected.name} для объявления {self.offer}.", BUTTONS
        if self.step in ("link", "unlink"):
            if self.step == "link":
                url, _, sku = value.partition(" ")
                self.offer = offer_id(url)
                if not sku.strip():
                    self.step = "search"
                    return "Введите название из каталога, например Roblox. Затем выберите регион и номинал.", [["Меню"]]
                self.save(sku.strip())
            else:
                self.flow.db.execute("DELETE FROM supplier_items WHERE offer=? AND provider=?", (offer_id(value), self.provider))
            self.step = None
            return "Привязки сохранены.", BUTTONS
        if self.step in ("choose_link", "choose_unlink", "default"):
            allowed = set(providers)
            if self.step == "choose_unlink":
                allowed.update(r[0] for r in self.flow.db.execute("SELECT DISTINCT provider FROM supplier_items"))
            if value not in allowed:
                raise ValueError("Выберите поставщика из списка")
            self.provider = value
            if self.step == "default":
                store.put("default_supplier", value)
                self.step = None
                return "Основной поставщик сохранён.", BUTTONS
            self.step = "link" if self.step == "choose_link" else "unlink"
            if self.step == "link":
                return f"Пришлите ссылку для выбора из каталога. Если знаете SKU, можно указать его сразу:\nhttps://starvell.com/offers/ID {providers[value].example}", [["Меню"]]
            return "Пришлите ссылку на объявление.", [["Меню"]]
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
        if value in ("Связать позицию", "Убрать позицию", "Основной поставщик"):
            names = set(providers)
            if value == "Убрать позицию":
                names.update(r[0] for r in self.flow.db.execute("SELECT DISTINCT provider FROM supplier_items"))
            if not names:
                return "Заполните настройки поставщиков в .env и перезапустите бота.", BUTTONS
            self.step = {"Связать позицию": "choose_link", "Убрать позицию": "choose_unlink",
                         "Основной поставщик": "default"}[value]
            return "Выберите поставщика.", [[n] for n in sorted(names)] + [["Меню"]]
        if value == "Режим выдачи":
            self.step = "mode"
            return "Авто разрешает покупку у основного поставщика для новых заказов.", [["По подтверждению", "Авто у основного"], ["Меню"]]
        if value == "Инструкция покупателю":
            self.step = "instruction"
            return "Введите текст после кодов. Сейчас:\n" + store.get("instruction", INSTRUCTION), [["Меню"]]
        if value == "Обновить предложения":
            self.flow.db.execute("UPDATE purchases SET revision=revision+1,options='{}' WHERE stage='offers'")
            return "Бот повторно пришлёт предложения на следующем опросе.", BUTTONS
        if value == "Журнал закупок":
            rows = self.flow.db.execute("""SELECT oid,stage,provider,remote,reason FROM purchases ORDER BY id DESC LIMIT 20""")
            lines = [" · ".join(str(v) for v in row if v) for row in rows]
            return "\n".join(lines) or "Закупок пока нет.", BUTTONS
        return None
