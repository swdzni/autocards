"""Owner's listing directory and supplier catalog matching."""
import asyncio
import logging
import re
from decimal import Decimal

from .models import offer_id
from .supplier_menu import BRANDS, SupplierMenu


def catalog_terms(value):
    words = re.findall(r"\d+(?:[.,]\d+)?|[^\W\d_]+", value.casefold())
    return {Decimal(word.replace(",", ".")) if word[0].isdigit() else word for word in words}


class Listings:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.db = self.store.db
        self.flow = engine.fulfillment
        self.providers = self.flow.providers if self.flow else {}
        self.picker = SupplierMenu(self.flow) if self.flow else None
        self.step = None
        self.page = 0
        self.offer = None
        self.options = {}
        self.suggestions = {}

    def directory(self):
        rows = self.db.execute("""SELECT offer, max(label) FROM
            (SELECT offer,label FROM supplier_items UNION ALL SELECT offer,'' FROM bindings)
            GROUP BY offer ORDER BY offer""").fetchall()
        self.page = min(self.page, max(0, (len(rows) - 1) // 8))
        start = self.page * 8
        self.options = {}
        for i, (oid, label) in enumerate(rows[start:start + 8], start + 1):
            title = f"{label[:55]} · {oid[:8]}" if label else oid
            self.options[f"{i}. {title}"] = oid
        buttons = [[key] for key in self.options]
        nav = []
        if start:
            nav.append("Назад по списку")
        if start + 8 < len(rows):
            nav.append("Дальше по списку")
        if nav:
            buttons.append(nav)
        self.step = "directory"
        return f"Отслеживаемые объявления: {len(rows)}", buttons + [["Добавить объявление"], ["Меню"]]

    def card(self, notice=None):
        items = {name: (label, sku) for name, label, sku in self.db.execute(
            "SELECT provider,label,sku FROM supplier_items WHERE offer=?", (self.offer,))}
        modules = {name for oid, name in self.store.bindings() if oid == self.offer}
        lines = [f"https://starvell.com/offers/{self.offer}",
                 "Отслеживается" if items or modules else "Пока нет привязок"]
        if notice:
            lines.append(notice)
        buttons = []
        if self.providers.keys() - items.keys():
            buttons.append(["Подобрать товары"])
        self.options = {}
        for name in sorted(BRANDS.keys() | self.providers.keys() | items.keys()):
            brand = BRANDS.get(name, name)
            label, sku = items.get(name, ("", ""))
            if sku:
                status = label or "Товар № " + sku
                if name not in self.providers:
                    status += " (поставщик не подключён)"
            else:
                status = "нет привязки" if name in self.providers else "поставщик не подключён"
            lines.append(f"{brand} — {status}")
            if not sku and name not in self.providers:
                continue
            self.options[brand] = ("provider", name)
            buttons.append([brand])
        for name in sorted(self.engine.plugins.keys() | modules):
            key = "Модуль " + name
            self.options[key] = ("module", name)
            lines.append(key + (" — привязан" if name in modules else " — нет привязки"))
            buttons.append([key])
        self.step = "card"
        return "\n".join(lines), buttons + [["Объявления", "Меню"]]

    async def find(self, name, brand, product):
        provider = self.providers[name]
        found = {}
        # DPGame searches position names. Region and brand are separate fields.
        query = product.split()[0] if name == "dpgame" else brand.split()[0]
        entries = await provider.search(query)
        required = catalog_terms(brand) | catalog_terms(product)
        for entry in entries:
            variants = await provider.variants(entry) if entry.category else [entry]
            for item in variants:
                if required <= catalog_terms(item.name):
                    provider.validate(item.sku)
                    found[item.sku] = item
                    if len(found) > 1:
                        return None, "несколько вариантов — выберите вручную"
        if not found:
            return None, "совпадений нет"
        item = next(iter(found.values()))
        terms = await SupplierMenu.purchase_terms(provider, item.sku)
        return item, "\n".join([item.name, *terms])

    async def suggest(self, value):
        brand, sep, product = (part.strip() for part in value.partition("/"))
        if not sep or not all(any(c.isalnum() for c in part) for part in (brand, product)):
            return self.query_prompt()
        names = sorted(self.providers.keys() - self.flow.mappings(self.offer).keys())
        results = await asyncio.gather(*(self.find(n, brand, product) for n in names), return_exceptions=True)
        self.suggestions = {}
        lines = [f"https://starvell.com/offers/{self.offer}", "Проверьте номинал и регион перед привязкой."]
        for name, result in zip(names, results):
            if isinstance(result, Exception):
                logging.warning("Подбор для объявления %s, поставщик %s: %s",
                                self.offer, name, self.flow.error(result))
                line = "каталог недоступен"
            else:
                item, line = result
                if item:
                    self.suggestions[name] = item
            lines.append(f"\n{BRANDS[name]} — {line}")
        self.step = "suggestions"
        buttons = [["Привязать найденные"]] if self.suggestions else []
        return "\n".join(lines), buttons + [["Изменить запрос", "К объявлению"], ["Объявления"]]

    def query_prompt(self):
        self.step = "query"
        labels = self.db.execute("SELECT label FROM supplier_items WHERE offer=? AND label<>'' ORDER BY provider",
                                 (self.offer,)).fetchall()
        buttons = []
        for (label,) in labels:
            parts = label.split(" · ")
            if len(parts) >= 2:
                # Carry the full region/denomination into the editable search.
                suggestion = parts[0] + " / " + " ".join(parts[1:])
                if [suggestion] not in buttons and len(suggestion) <= 100:
                    buttons.append([suggestion])
        prompt = "Выберите готовый запрос или введите свой" if buttons else "Введите бренд и товар"
        return (f"{prompt} в формате Roblox / 50 Robux Global. "
                "Бот поищет карту у подключённых поставщиков, для которых ещё не выбран товар.",
                buttons + [["К объявлению"]])

    async def handle(self, value):
        if value == "Объявления":
            self.page = 0
            return self.directory()
        if value == "К объявлению" and self.offer:
            return self.card()
        if self.step == "directory":
            if value == "Добавить объявление":
                self.step = "url"
                return "Пришлите ссылку на объявление Starvell.", [["Объявления"]]
            if value in self.options:
                self.offer = self.options[value]
                return self.card()
            if value in ("Назад по списку", "Дальше по списку"):
                self.page = max(0, self.page + (1 if value == "Дальше по списку" else -1))
            return self.directory()
        if self.step == "url":
            try:
                self.offer = offer_id(value)
            except ValueError as exc:
                return str(exc), [["Объявления"]]
            return self.card()
        if self.step == "card":
            if value == "Подобрать товары" and self.providers:
                return self.query_prompt()
            if value not in self.options:
                return self.card()
            self.kind, self.name = self.options[value]
            if self.kind == "provider":
                item = self.db.execute("SELECT label,sku FROM supplier_items WHERE offer=? AND provider=?",
                                       (self.offer, self.name)).fetchone()
                exists = item is not None
                enabled = self.name in self.providers
            else:
                exists = (self.offer, self.name) in self.store.bindings()
                enabled = self.name in self.engine.plugins
            self.step = "manage"
            buttons = ([["Заменить товар" if exists else "Привязать товар"]] if enabled and self.kind == "provider" else [])
            if enabled and self.kind == "module" and not exists:
                buttons.append(["Привязать модуль"])
            if exists:
                buttons.append(["Удалить привязку"])
            lines = [value, f"https://starvell.com/offers/{self.offer}"]
            if self.kind == "provider" and exists:
                label, sku = item
                lines.extend(filter(None, [label, "Номер товара в каталоге: " + sku]))
                if enabled:
                    lines.extend(await SupplierMenu.purchase_terms(self.providers[self.name], sku))
            return "\n".join(lines), buttons + [["К объявлению"]]
        if self.step == "manage":
            if value == "Удалить привязку":
                self.step = "remove"
                return f"Удалить привязку {self.name} к {self.offer}?", [["Да, удалить"], ["К объявлению"]]
            if self.kind == "module" and value == "Привязать модуль" and self.name in self.engine.plugins:
                self.store.bind(self.offer, self.name)
                return self.card("Модуль привязан.")
            if self.kind == "provider" and value in ("Заменить товар", "Привязать товар") and self.name in self.providers:
                self.picker.provider = self.name
                self.picker.offer = self.offer
                self.picker.step = "search"
                self.step = "picker"
                return self.picker.search_hint(), [["К объявлению"]]
            return self.card()
        if self.step == "picker":
            if self.picker.step in ("search", "results"):
                result = await self.picker.browse(value)
            elif value == "Обновить данные" and self.picker.step == "confirm_sku":
                result = await self.picker.item_preview()
            else:
                result = self.picker.handle(value)
            if self.picker.step is None:
                return self.card("Привязка сохранена.")
            prompt, buttons = result
            return prompt, [[("К объявлению" if key == "Меню" else key) for key in row] for row in buttons]
        if self.step == "remove" and value == "Да, удалить":
            if self.kind == "provider":
                self.db.execute("DELETE FROM supplier_items WHERE offer=? AND provider=?", (self.offer, self.name))
            else:
                self.store.bind(self.offer, self.name, remove=True)
            return self.card("Привязка удалена.")
        if self.step == "query":
            return await self.suggest(value)
        if self.step == "suggestions":
            if value == "Изменить запрос":
                return self.query_prompt()
            if value == "Привязать найденные" and self.suggestions:
                self.db.execute("BEGIN")
                try:
                    self.db.executemany("INSERT OR IGNORE INTO supplier_items(offer,provider,sku,label) VALUES(?,?,?,?)",
                                        [(self.offer, n, item.sku, item.name) for n, item in self.suggestions.items()])
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                    raise
                self.suggestions = {}
                return self.card("Подтверждённые привязки сохранены.")
        return self.card()
