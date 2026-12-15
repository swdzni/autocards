"""Owner's listing directory and supplier catalog matching."""
import asyncio
import logging
import re
from decimal import Decimal

from .api import ApiError
from .pricing import PERIODS
from .starvell_pricing import WITHDRAWAL_FEE, payout_summary, profit_summary, star_buyer_summary
from .ggsel import number, selected_variants, variant_key
from .ggsel_pricing import ListingPrice, display, variant_label
from .models import ContractError, marketplace, offer_id
from .plugins.suppliers.base import CatalogEntry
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
        self.platform = None
        self.offer = None
        self.options = {}
        self.suggestions = {}
        self.pricing = None
        self.price_error = None
        self.comparisons = {}

    async def priced_card(self):
        self.comparisons = {}
        if self.pricing and self.pricing.net is not None and marketplace(self.offer) == "GGsel" and self.flow:
            mappings = self.flow.mappings(self.offer)
            names = sorted(mappings.keys() & self.providers.keys())
            prices = await asyncio.gather(*(self.providers[n].quote(mappings[n], 1) for n in names),
                                          return_exceptions=True)
            rate = self.engine.rate
            source = "вручную" if self.engine.manual_rate else "GGsel"
            for name, price in zip(names, prices):
                result = (self.pricing.comparison(price, rate, source, self.engine.card_factor) if isinstance(price, Decimal)
                          else "Цена закупки сейчас недоступна.")
                brief = result.splitlines()[1] if "\n" in result else result
                self.comparisons[name] = (self.offer, mappings[name], result, brief)
        return self.card()

    def description(self):
        title = self.store.listing(self.offer)
        if marketplace(self.offer) != "GGsel":
            return title
        return title + "\n\n" + (self.price_error or self.pricing.summary())

    async def refresh_price(self):
        self.pricing = None
        self.comparisons = {}
        self.price_error = None
        if marketplace(self.offer) != "GGsel":
            return
        if not self.engine.ggsel:
            self.price_error = "GGsel не подключён. Проверка параметров недоступна."
            return
        try:
            offer = await self.engine.ggsel.offer(self.offer)
            options = await self.engine.ggsel.options(self.offer)
            variants = selected_variants(self.offer, options)
            if variants is None:
                self.price_error = "Параметры GGsel изменились. Добавьте ссылку заново и выберите доступный вариант."
                return
            self.pricing = ListingPrice.calculate(offer, variants)
        except (ApiError, ValueError) as exc:
            self.price_error = "Не удалось проверить параметры GGsel. Обновите расчёт."
            logging.warning("Проверка объявления %s: %s", self.offer, exc)

    def open_directory(self, platform=None):
        self.platform = platform
        self.page = 0
        return self.directory()

    def directory(self):
        rows = self.db.execute("""SELECT offer, max(label) FROM
            (SELECT offer,label FROM supplier_items UNION ALL SELECT offer,'' FROM bindings)
            GROUP BY offer ORDER BY offer""").fetchall()
        if self.platform:
            rows = [(oid, label) for oid, label in rows if marketplace(oid) == self.platform]
        self.page = min(self.page, max(0, (len(rows) - 1) // 8))
        start = self.page * 8
        self.options = {}
        for i, (oid, label) in enumerate(rows[start:start + 8], start + 1):
            title = self.store.listing_label(oid, label)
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
        title = f"Отслеживаемые объявления: {len(rows)}"
        if self.platform:
            title = f"{self.platform} — {self.engine.connections[self.platform]}\n" + title
        return title, buttons + [["Добавить объявление"], ["Объявления Starvell", "Объявления GGsel"], ["Настройки объявлений"], ["Объявления" if self.platform else "Площадки", "Меню"]]

    def card(self, notice=None):
        items = {name: (label, sku) for name, label, sku in self.db.execute(
            "SELECT provider,label,sku FROM supplier_items WHERE offer=?", (self.offer,))}
        modules = {name for oid, name in self.store.bindings() if oid == self.offer}
        listing = self.store.listing(self.offer)
        title = listing.splitlines()[0]
        if marketplace(self.offer) == "Starvell":
            label = next((label for label, _ in items.values() if label), self.offer)
            title = "Starvell · " + label
        lines = [title, "Отслеживается" if items or modules else "Пока нет привязок"]
        if notice:
            lines.append(notice)
        buttons = []
        if self.price_error:
            lines.append(self.price_error)
        elif self.pricing:
            if self.pricing.net is not None:
                unit = self.pricing.currency
                lines.append(f"\nЦена {display(self.pricing.total)} {unit}   →   {display(self.pricing.net)} {unit} после комиссий")
                if self.engine.card_factor > 1:
                    lines.append(f"На карту ≈ {display(self.pricing.net / self.engine.card_factor)} {unit}")
            else:
                lines.append(self.pricing.summary())
        if self.comparisons:
            lines.append("\nПрибыль за 1 код")
        for name, (label, sku) in sorted(items.items()):
            brand = BRANDS.get(name, name)
            comparison = self.comparisons.get(name)
            if comparison and comparison[:2] == (self.offer, sku) and not self.price_error:
                lines.append(f"{brand}  ·  " + comparison[3].removeprefix("Прибыль "))
            else:
                lines.append(f"{brand}  ·  {label or sku}" if name in self.providers else f"{brand} · отключён")
        if items or self.engine.pricer.rule(self.offer):
            self.engine.pricer.sync_global()
            rule = self.engine.pricer.rule(self.offer)
            state = f"{rule[0]}%" if rule and rule[1] else ("пауза" if rule else "выкл.")
            origin = self.engine.pricer.origin(self.offer)
            if origin == "off":
                state = "выкл."
            elif origin == "global":
                state += " · общая"
            lines.append(f"\nАвтоцена · {state}")
            buttons.append(["Автоцена", "Расчёт"] if self.pricing else ["Автоцена"])
        elif self.pricing:
            buttons.append(["Расчёт"])
        if marketplace(self.offer) == "GGsel":
            buttons.append(["Обновить расчёт"])
        if not self.price_error and self.providers.keys() - items.keys():
            buttons.append(["Подобрать товары"])
        self.options = {}
        for name in sorted(self.providers.keys() | items.keys()):
            brand = BRANDS.get(name, name)
            self.options[brand] = ("provider", name)
            buttons.append([brand])
        for name in sorted(self.engine.plugins.keys() | modules):
            key = "Модуль " + name
            self.options[key] = ("module", name)
            if name in modules:
                lines.append(key + " — привязан")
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
        lines = [self.description(), "Проверьте номинал и регион перед привязкой."]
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

    async def open_ggsel(self, url, plugin=None, remove=False, sku=""):
        self.offer = offer_id(url)
        self.plugin = plugin
        self.direct_sku = sku if not remove else ""
        self.url = url.split("?")[0].split("#")[0]
        if remove:
            keys = self.db.execute("SELECT offer FROM gg_listings WHERE offer=? OR offer LIKE ?",
                                   (self.offer, self.offer + ":%")).fetchall()
            self.options = {f"{i}. {self.store.listing_label(key)}": key for i, (key,) in enumerate(keys, 1)
                            if self.store.is_bound(key)}
            self.step = "saved_variants"
            if not self.options:
                return "У этого объявления нет привязок.", [["Объявления"]]
            return "Выберите привязку для удаления.", [[k] for k in self.options] + [["Объявления"]]
        if not self.engine.ggsel:
            self.step = "url"
            return "Для GGsel заполните GGSEL_SELLER_ID и GGSEL_API_KEY в .env и перезапустите бота.", [["Объявления"]]
        try:
            offer = await self.engine.ggsel.offer(self.offer)
            self.options_left = await self.engine.ggsel.options(self.offer)
        except (ApiError, ValueError) as exc:
            self.step = "url"
            logging.warning("GGsel, объявление %s: %s", self.offer, exc)
            return f"Не удалось проверить объявление GGsel. {exc}", [["Объявления"]]
        self.price_error = None
        self.comparisons = {}
        self.gg_offer = offer
        self.variants = []
        self.checked = {}
        self.labels = [offer.get("title_ru") or offer.get("title_en") or self.offer]
        category = offer.get("category") or {}
        self.category = category.get("title") or "—"
        self.pairs = []
        return await self.pick_variant()

    async def pick_variant(self):
        if self.options_left:
            option = self.options_left[0]
            self.options = {}
            current = ListingPrice.calculate(self.gg_offer, self.variants)
            multiple = option.get("type") == "check_box"
            for i, variant in enumerate(option["variants"], 1):
                if variant.get("status") != "active":
                    continue
                vid = number(variant["id"])
                title = variant.get("title_ru") or variant.get("title_en") or vid
                marker = "✓ " if vid in self.checked else ""
                delta = variant_label(variant, current.currency)
                self.options[f"{marker}{i}. {title[:48]} · {delta}"] = (variant, title)
            if not self.options and option.get("is_required", True):
                self.step = "url"
                return "У этой опции GGsel нет доступных вариантов.", [["Объявления"]]
            self.step = "variant"
            prompt = option.get("title_ru") or option.get("title_en") or "Вариант"
            lines = ["GGsel · " + " · ".join(self.labels), "Выберите параметр «" + prompt + "»"]
            if current.total is not None:
                lines.append(f"До выбора · {display(current.total)} {current.currency}")
            buttons = [[label] for label in self.options]
            if multiple and self.checked:
                buttons.append(["Применить выбранные"])
            if not option.get("is_required", True):
                buttons.append(["Без этого параметра"])
            self.variant_view = ("\n".join(lines), buttons + [["Объявления"]])
            return self.variant_view
        self.pricing = ListingPrice.calculate(self.gg_offer, self.variants)
        self.offer = variant_key(self.offer, self.pairs)
        self.db.execute("INSERT OR REPLACE INTO gg_listings(offer,url,title,category) VALUES(?,?,?,?)",
                        (self.offer, self.url, " · ".join(self.labels), self.category))
        return await self.open_plugin()

    async def open_plugin(self):
        card = self.card()
        if self.plugin:
            kind, name = self.plugin
            if kind == "provider" and self.direct_sku and name in self.providers:
                self.providers[name].validate(self.direct_sku)
                self.picker.provider = name
                self.picker.offer = self.offer
                self.picker.selected = CatalogEntry(self.direct_sku, "")
                self.picker.step = "confirm_sku"
                self.step = "picker"
                return self.picker_view(await self.picker.item_preview())
            label = BRANDS[name] if kind == "provider" else "Модуль " + name
            if label in self.options:
                return await self.handle(label)
        return card

    def picker_view(self, result):
        prompt, buttons = result
        if self.picker.step == "confirm_sku" and self.pricing:
            prompt += "\n\n" + self.pricing.summary()
        return prompt, [[("К объявлению" if key == "Меню" else key) for key in row] for row in buttons]

    def price_menu(self):
        self.step = "price_menu"
        pricer = self.engine.pricer
        pricer.sync_global()
        rule = pricer.rule(self.offer)
        origin = pricer.origin(self.offer)
        title = self.store.listing_label(self.offer)
        text = f"Автоцена · {title}\n\n"
        buttons = [["Настроить автоцену"]]
        if rule and origin != "off":
            interval = next((name for name, seconds in PERIODS.items() if seconds == rule[1]), "пауза")
            kind = "Общая" if origin == "global" else "Индивидуальная"
            text += f"{kind} · {rule[0]}% · {interval}\n{rule[4]}"
            text += "\n" + pricer.timing(self.offer)
            if rule[1]:
                buttons.append(["Показать расчёт цены", "Обновить данные позиции"])
            elif origin == "global" and rule[2] and pricer.global_rule()[1]:
                buttons.insert(0, ["Проверить и возобновить"])
            buttons.append(["Отключить автоцену"])
        else:
            text += "Выключена вручную." if origin == "off" else "Выключена. Сначала покажу расчёт."
        if origin != "global" and pricer.global_rule()[1]:
            buttons.append(["Вернуть общую автоцену"])
        if marketplace(self.offer) == "Starvell":
            saved = self.store.get("star_price/" + self.offer)
            if saved:
                text += f"\nПоследняя отправленная цена · {display(Decimal(saved))} ₽"
            buttons.append(["Цена для покупателя"])
            text += "\nStarvell не отдаёт текущую цену. Изменение от 40% отправит лот на модерацию."
            text += ("\n\nНа баланс поступает цена лота. Starvell и платёжная система добавляют комиссии сверху.\n"
                     f"Маржа считается после вывода (−{WITHDRAWAL_FEE}%). Округление цены вверх до рубля.\n"
                     + self.engine.star_rate_label)
            if self.engine.stopped["Starvell"].is_set() or not self.engine.api:
                text += "\nStarvell отключён. Обновления приостановлены."
        return text, buttons + [["К объявлению", "Меню"]]

    async def buyer_preview(self):
        self.step = "price_buyer"
        pricer = self.engine.pricer
        fee = pricer.star_buyer_fee(self.offer)
        price = self.buyer_price
        lines = ["Цена для покупателя · Starvell"]
        if price is not None:
            source = "Последняя отправленная цена" if self.from_saved else "Введённая цена"
            lines.append(f"{source} · {display(price)} ₽ на баланс\n{payout_summary(price)}")
            rate = self.engine.rate_for("Starvell")
            if rate and self.flow:
                try:
                    cost, supplier = await pricer.best_quote(self.flow.mappings(self.offer),
                                                             self.store.get("default_supplier"))
                    lines.append(profit_summary(price, cost, supplier, rate))
                except ContractError as exc:
                    lines.append(str(exc))
            else:
                lines.append("Для расчёта прибыли нужны курс и привязка поставщика.")
        if fee is None:
            lines.append("Укажите комиссию категории из формы редактирования лота.")
        elif price is not None:
            lines.append(star_buyer_summary(price, fee))
        else:
            lines.append(f"Комиссия Starvell сверху · {str(fee).replace('.', ',')}%")
        lines.append("Введите цену лота в рублях для расчёта. Тарифы ориентировочные. Цена на сайте не изменится.")
        return "\n\n".join(lines), [["Комиссия Starvell"], ["Автоцена", "К объявлению"]]

    async def buyer_action(self, value):
        back = [["Автоцена", "К объявлению"]]
        if value == "Автоцена":
            return self.price_menu()
        if self.step == "price_menu":
            saved = self.store.get("star_price/" + self.offer)
            self.buyer_price = Decimal(saved) if saved else None
            self.from_saved = bool(saved)
            return await self.buyer_preview()
        if self.step == "price_buyer" and value == "Комиссия Starvell":
            self.step = "price_buyer_fee"
            return ("Введите процент для этого лота. Он влияет только на оценку цены покупателя.",
                    [["15%", "По привязке"]] + back)
        setting = "star_buyer_fee/" + self.offer
        editing_fee = self.step == "price_buyer_fee"
        if editing_fee and value == "По привязке":
            self.db.execute("DELETE FROM settings WHERE name=?", (setting,))
            return await self.buyer_preview()
        raw = value.removesuffix("%" if editing_fee else "₽").strip().replace(",", ".")
        amount = Decimal(raw) if re.fullmatch(r"[0-9]{1,6}(?:[.][0-9]{1,2})?", raw) else None
        if editing_fee and amount is not None and 0 <= amount < 100:
            self.store.put(setting, amount)
        elif not editing_fee and amount is not None and 0 < amount <= 200000:
            self.buyer_price = amount
            self.from_saved = False
        else:
            hint = "Введите процент от 0 до 99,99." if editing_fee else "Введите цену от 0,01 до 200 000 ₽."
            return hint, back
        return await self.buyer_preview()

    async def price_action(self, value):
        pricer = self.engine.pricer
        back = [["К объявлению", "Меню"]]
        if marketplace(self.offer) == "Starvell" and (
                self.step in ("price_buyer", "price_buyer_fee")
                or (self.step == "price_menu" and value == "Цена для покупателя")):
            return await self.buyer_action(value)
        if self.step == "price_menu":
            if value == "Показать расчёт цены":
                rule = pricer.rule(self.offer)
                if not rule or not rule[1]:
                    return self.price_menu()
                try:
                    plan = await pricer.plan(self.offer, Decimal(rule[0]), scale=rule[2])
                    text = f"Расчёт · маржа {rule[0]}%\n\n{plan.summary()}\n\nЦена на площадке не изменена."
                except (ApiError, ValueError) as exc:
                    self.engine.denied(exc)
                    text = f"Расчёт недоступен\n\n{exc}"
                return text, [["Автоцена"]] + back
            if value == "Проверить и возобновить":
                rule = pricer.rule(self.offer)
                margin, period = pricer.global_rule()
                if not period or not rule or rule[1] or not rule[2] or pricer.origin(self.offer) != "global":
                    return self.price_menu()
                self.plan = await pricer.plan(self.offer, Decimal(margin), scale=rule[2])
                self.resume_rule = (rule, margin, period)
                self.step = "price_resume"
                return (f"Возобновить автоцену · {margin}%\n\n{self.plan.summary()}\n\n"
                        "Проверьте цены всех номиналов. После подтверждения бот сразу начнёт обновление.",
                        [["Возобновить автоцену"]] + back)
            if value == "Вернуть общую автоцену":
                pricer.disable(self.offer, inherit=True)
                return self.price_menu()
            if value == "Отключить автоцену":
                pricer.disable(self.offer)
                return self.price_menu()
            if value != "Настроить автоцену":
                return self.price_menu()
            self.step = "price_margin"
            return self.margin_prompt()
        if self.step == "price_margin":
            raw = value.strip().removesuffix("%").replace(",", ".")
            if not re.fullmatch(r"[0-9]{1,9}(?:[.][0-9]{1,2})?", raw):
                return "Введите число, например 35 или 32,5.", back
            self.margin = Decimal(raw)
            if not 0 <= self.margin < 100:
                return self.margin_prompt()
            self.step = "price_period"
            return "Как часто пересчитывать цену?", [[v] for v in PERIODS] + back
        if self.step == "price_period" and value in PERIODS:
            try:
                self.plan = await pricer.plan(self.offer, self.margin)
            except (ApiError, ValueError) as exc:
                self.engine.denied(exc)
                return f"Расчёт недоступен\n\n{exc}", back
            self.step = "price_confirm"
            self.period = PERIODS[value]
            title = self.store.listing(self.offer).splitlines()[0]
            text = (f"Автоцена · {title}\n\n{self.plan.summary()}\n\nЦелевая маржа {self.margin}% · {value}\n"
                    f"Первая запись сразу после подтверждения. Затем — раз в {value}.")
            return text, [["Включить автоцену"]] + back
        if self.step == "price_resume" and value == "Возобновить автоцену":
            if self.resume_rule == (pricer.rule(self.offer), *pricer.global_rule()) and pricer.valid(self.plan):
                pricer.disable(self.offer, inherit=True)
            return self.price_menu()
        if self.step == "price_confirm" and value == "Включить автоцену":
            pricer.configure(self.plan, self.margin, self.period)
        return self.price_menu()

    @staticmethod
    def margin_prompt():
        return ("Целевая маржа\n\nДоля прибыли в сумме после комиссий. Введите процент от 0 до 99,99.",
                [["20%", "30%", "40%"], ["К объявлению", "Меню"]])

    async def handle(self, value):
        if value == "Объявления":
            return self.open_directory()
        if value == "К объявлению" and self.offer and self.step not in ("url", "variant", "saved_variants", "directory"):
            return self.card()
        if self.step == "directory":
            if value == "Добавить объявление":
                self.step = "url"
                target = self.platform or "Starvell или GGsel"
                return f"Пришлите ссылку на объявление {target}.", [["Объявления"]]
            if value in self.options:
                self.offer = self.options[value]
                await self.refresh_price()
                return await self.priced_card()
            if value in ("Назад по списку", "Дальше по списку"):
                self.page = max(0, self.page + (1 if value == "Дальше по списку" else -1))
            return self.directory()
        if self.step == "variant":
            option = self.options_left[0]
            if value in self.options:
                variant, title = self.options[value]
                vid = number(variant["id"])
                if vid in self.checked:
                    del self.checked[vid]
                else:
                    self.checked[vid] = (variant, title)
                if option.get("type") == "check_box":
                    return await self.pick_variant()
            elif value == "Без этого параметра" and not option.get("is_required", True):
                self.checked.clear()
            elif value != "Применить выбранные" or not self.checked:
                return self.variant_view
            for vid, (variant, title) in self.checked.items():
                self.pairs.append((number(option["id"]), vid))
                self.labels.append(title)
                self.variants.append(variant)
            self.checked.clear()
            self.options_left.pop(0)
            return await self.pick_variant()
        if self.step == "saved_variants":
            if value not in self.options:
                return "Выберите строку из списка.", [[label] for label in self.options] + [["Объявления"]]
            self.offer = self.options[value]
            await self.refresh_price()
            return await self.open_plugin()
        if self.step == "url":
            try:
                self.offer = offer_id(value)
                if self.platform and marketplace(self.offer) != self.platform:
                    return f"Пришлите ссылку на объявление {self.platform}.", [["Объявления"]]
                if marketplace(self.offer) == "GGsel":
                    return await self.open_ggsel(value)
            except ValueError as exc:
                return str(exc), [["Объявления"]]
            self.price_error = self.pricing = None
            return self.card()
        if self.step and self.step.startswith("price_"):
            return await self.price_action(value)
        if self.step == "card":
            if value == "Автоцена":
                return self.price_menu()
            if value == "Расчёт" and self.pricing:
                lines = [self.description()]
                if self.engine.card_factor > 1:
                    lines.append("Вывод на карту · 2%")
                for name, (_, _, result, _) in self.comparisons.items():
                    lines.append(BRANDS.get(name, name) + "\n" + result)
                return "\n\n".join(lines), [["Обновить расчёт"], ["К объявлению", "Меню"]]
            if value == "Обновить расчёт":
                await self.refresh_price()
                return await self.priced_card()
            if value == "Подобрать товары" and self.providers and not self.price_error:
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
            enabled = enabled and not self.price_error
            self.step = "manage"
            buttons = ([["Заменить товар" if exists else "Привязать товар"]] if enabled and self.kind == "provider" else [])
            if enabled and self.kind == "module" and not exists:
                buttons.append(["Привязать модуль"])
            if exists:
                buttons.append(["Удалить привязку"])
            lines = [value, self.description()]
            if self.kind == "provider" and exists:
                label, sku = item
                lines.extend(filter(None, [label, "Номер товара в каталоге: " + sku]))
                if enabled:
                    lines.extend(await SupplierMenu.purchase_terms(self.providers[self.name], sku))
            return "\n".join(lines), buttons + [["К объявлению"]]
        if (self.step, value) in (("manage", "Привязать модуль"), ("picker", "Подтвердить привязку"),
                                   ("suggestions", "Привязать найденные")) and marketplace(self.offer) == "GGsel":
            previous = self.pricing
            await self.refresh_price()
            if self.price_error:
                return self.card()
            if previous != self.pricing:
                return self.card("Цена или комиссии изменились. Проверьте расчёт и повторите выбор товара.")
        if self.step == "manage":
            if value == "Удалить привязку":
                self.step = "remove"
                return f"Удалить привязку {self.name}?\n{self.store.listing(self.offer)}", [["Да, удалить"], ["К объявлению"]]
            if self.price_error:
                return self.card()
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
                await self.refresh_price()
                if self.price_error:
                    return self.card()
                result = await self.picker.item_preview()
            else:
                result = self.picker.handle(value)
            if self.picker.step is None:
                return self.card("Привязка сохранена.")
            return self.picker_view(result)
        if self.step == "remove" and value == "Да, удалить":
            if self.kind == "provider":
                self.store.unbind_supplier(self.offer, self.name)
            else:
                self.store.bind(self.offer, self.name, remove=True)
            return self.card("Привязка удалена.")
        if self.step == "query":
            return await self.suggest(value)
        if self.step == "suggestions":
            if value == "Изменить запрос":
                return self.query_prompt()
            if value == "Привязать найденные" and self.suggestions:
                self.store.bind_suppliers(self.offer, [(n, item.sku, item.name)
                                                       for n, item in self.suggestions.items()])
                self.suggestions = {}
                return self.card("Подтверждённые привязки сохранены.")
        return self.card()
