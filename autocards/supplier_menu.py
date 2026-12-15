import asyncio
from decimal import Decimal
import logging
import re
import time

from .plugins.suppliers.base import CatalogEntry, SupplierError, Unavailable, matches

from .fulfillment import INSTRUCTION
from .pricing import PERIODS
from .models import offer_id, validate_template


BRANDS = {"dpgame": "DPGame", "approute": "AppRoute", "fazercards": "FazerCards"}
BUTTONS = [["Настройки выдачи", "Меню"]]


class SupplierMenu:
    def __init__(self, flow):
        self.flow = flow
        self.step = None
        self.provider = None
        self.entries = []
        self.filtered = []
        self.options = {}
        self.rechecks = {}
        self.page = 0
        self.offer = None
        self.selected = None

    def search_hint(self):
        if self.provider == "dpgame":
            return "Введите название позиции, например 50 Robux."
        return "Введите название бренда, например Roblox. Затем выберите регион и номинал."

    def save(self, sku, label=""):
        self.flow.providers[self.provider].validate(sku)
        self.flow.store.bind_suppliers(self.offer, [(self.provider, sku, label)], replace=True)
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
        if provider.name in ("dpgame", "approute"):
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
                lines.append(f"Баланс {BRANDS[provider.name]}: " + cls.usd(balance))
                if isinstance(price, Decimal):
                    if balance >= price:
                        lines.append("После покупки 1 кода останется: " + cls.usd(balance - price))
                    else:
                        lines.append("Для покупки 1 кода не хватает: " + cls.usd(price - balance))
            else:
                lines.append(f"Баланс {BRANDS[provider.name]}: не удалось получить.")
        return lines

    async def item_preview(self):
        provider = self.flow.providers[self.provider]
        lines = [BRANDS[self.provider] + " · " + (self.selected.name or "Товар для привязки"),
                 f"Номер товара в каталоге: {self.selected.sku}",
                 self.flow.store.listing(self.offer), ""]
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

    def instruction_view(self):
        message = self.flow.store.get("instruction", INSTRUCTION)
        return ("После выдачи\n\nПокупатель получит этот текст вместе с последним кодом.\n\n" + message,
                [["Изменить сообщение"], ["Команды чата", "Автоответы"], ["Меню"]])

    def global_menu(self):
        self.step = None
        pricer = self.flow.engine.pricer
        pricer.sync_global()
        margin, period = pricer.global_rule()
        interval = next((name for name, seconds in PERIODS.items() if seconds == period), None)
        status = f"{margin}% · {interval}" if period else "Выключена"
        counts = dict(self.flow.db.execute("SELECT origin,count(*) FROM price_rules GROUP BY origin"))
        waiting = self.flow.db.execute("SELECT count(*) FROM price_rules WHERE scale=0").fetchone()[0]
        text = (f"Общая автоцена · {status}\n\n"
                "Для всех текущих и новых объявлений с поставщиком. Индивидуальные правила и исключения сохраняются."
                f"\n\nОбщих · {counts.get('global',0)}   Личных · {counts.get('individual',0)}   Исключено · {counts.get('off',0)}")
        buttons = [["Настроить общую автоцену"]]
        if period:
            text += "\n\n" + pricer.timing()
            buttons.insert(0, ["Обновить данные автоцены"])
        if waiting:
            text += (f"\n\nStarvell · ждут ввода цены ({waiting})\n"
                     "В карточке нажмите «Автоцена» → «Ввести цену Starvell». Это нужно один раз, "
                     "чтобы отличить рубли от копеек.")
            buttons.insert(0, ["Объявления Starvell"])
        if period:
            buttons.append(["Отключить общую автоцену"])
        return text, buttons + [["Объявления", "Настройки выдачи"], ["Меню"]]

    def recheck_buttons(self):
        self.rechecks = {
            f"Сверить и вернуть к выбору · {oid}": (oid, reference)
            for oid, reference in self.flow.db.execute("""SELECT oid,reference FROM purchases
                WHERE provider='approute' AND stage='hold' AND reference=rejected_reference
                  AND sent=0 AND delivery IS NULL AND remote IS NULL ORDER BY id DESC""")
        }
        return [[label] for label in self.rechecks]

    def handle(self, value):
        store = self.flow.store
        providers = self.flow.providers
        if value in ("Настройки выдачи", "Поставщики"):
            self.step = None
            mode = "автоматический" if store.get("supplier_mode") == "auto" else "с подтверждением"
            default = store.get("default_supplier")
            primary = "Самый дешёвый" if default == "cheapest" else BRANDS.get(default, default or "не выбран")
            toggle = "🔴 Подтверждение выключено" if mode == "автоматический" else "🟢 Подтверждение включено"
            text = (f"Настройки\n\nПоставщик · {primary}\nРежим · {mode}\n\n"
                    "При выключенном подтверждении новые заказы оплачиваются автоматически.")
            return text, [["Основной поставщик"], [toggle], ["Курс и вывод", "Общая автоцена"], ["Меню"]]
        if value in ("🔴 Подтверждение выключено", "🟢 Подтверждение включено"):
            auto = value.startswith("🟢")
            if auto and (not providers or store.get("default_supplier") not in {*providers, "cheapest"}):
                return "Сначала выберите основного поставщика.", [["Основной поставщик"]] + BUTTONS
            if (store.get("supplier_mode") == "auto") != auto:
                store.put("auto_since", time.time())
                store.put("supplier_mode", "auto" if auto else "manual")
            return self.handle("Настройки выдачи")
        if value == "Отключить общую автоцену":
            self.flow.engine.pricer.set_global(0, 0)
            return self.global_menu()
        if value == "Настроить общую автоцену":
            self.step = "global_margin"
            return "Какую маржу оставить после комиссий? Введите процент от 0 до 99,99.", [["20%", "30%", "40%"]] + BUTTONS
        if self.step == "global_margin":
            raw = value.removesuffix("%").replace(",", ".")
            if not re.fullmatch(r"[0-9]{1,2}(?:[.][0-9]{1,2})?", raw):
                return "Введите процент, например 35 или 32,5.", BUTTONS
            self.margin = Decimal(raw)
            self.step = "global_period"
            return "Как часто обновлять цены?", [[label] for label in PERIODS] + BUTTONS
        if self.step == "global_period" and value in PERIODS:
            self.period = PERIODS[value]
            self.step = "global_confirm"
            return (f"Маржа {self.margin}% · {value}\n\nПосле подтверждения бот сразу пересчитает и обновит цены. Затем — раз в {value}. "
                    "Правило охватит текущие и будущие привязки без личных настроек. "
                    "Для Starvell один раз укажите текущую цену продавца. Выключение общего правила сохраняет личные.",
                    [["Включить общую автоцену"]] + BUTTONS)
        if self.step == "global_confirm" and value == "Включить общую автоцену":
            self.flow.engine.pricer.set_global(self.margin, self.period)
            return self.global_menu()
        if self.step == "withdrawal":
            value = {"авто":"Авто · GGsel", "карта":"Карта · 2%", "без комиссии":"Без комиссии вывода"}.get(value.lower(), value)
            if value in ("Авто · GGsel", "Сбросить курс"):
                store.put("manual_conversion", "auto")
            elif value in ("Карта · 2%", "Без комиссии вывода"):
                store.put("card_fee", int(value == "Карта · 2%"))
            else:
                value = value.replace(",", ".")
                if not re.fullmatch(r"[0-9]{1,6}(?:[.][0-9]{1,6})?", value) or Decimal(value) <= 0:
                    raise ValueError("Введите положительный курс в рублях за доллар")
                store.put("manual_conversion", Decimal(value))
            self.step = None
            return self.handle("Курс и вывод")
        if value in ("Курс и вывод", "Курс вывода GGsel"):
            self.step = "withdrawal"
            engine = self.flow.engine
            fee = "карта 2%" if engine.card_factor > 1 else "без комиссии"
            return (f"Курс и вывод\n\n{engine.rate_label}\n"
                    "Автокурс обновляется раз в час по ценам товара GGsel в ₽ и $.\n\n"
                    f"GGsel · комиссии категории и оплаты, затем {fee}.\n"
                    "Starvell · берём цену продавца до вывода. Дополнительные удержания не учтены.\n\n"
                    "Для обеих площадок этот курс переводит закупку в рубли. "
                    "Чтобы задать его вручную, введите число, например 83,50. Для возврата к автокурсу напишите авто.\n"
                    "Для вывода GGsel напишите карта или без комиссии.", BUTTONS)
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
                store.unbind_supplier(offer_id(value), self.provider)
            self.step = None
            return "Привязки сохранены.", BUTTONS
        if self.step == "default":
            name = "cheapest" if value == "Самый дешёвый" else value.lower()
            if name != "cheapest" and name not in providers:
                raise ValueError("Выберите подключённого поставщика")
            store.put("default_supplier", name)
            self.step = None
            return self.handle("Настройки выдачи")
        if self.step == "instruction":
            validate_template(value, 1600)
            store.put("instruction", value)
            self.step = None
            return "Инструкция для выдачи сохранена.", BUTTONS
        if self.step == "mode":
            if value not in ("По подтверждению", "Авто у основного"):
                raise ValueError("Выберите режим выдачи")
            if value == "Авто у основного" and (not providers or store.get("default_supplier") not in {*providers, "cheapest"}):
                raise ValueError("Сначала выберите подключённого основного поставщика")
            store.put("auto_since", time.time())
            store.put("supplier_mode", "auto" if value == "Авто у основного" else "manual")
            self.step = None
            return "Режим сохранён.", BUTTONS
        if value == "Основной поставщик":
            if not providers:
                return "Сначала подключите один из API в разделе «Плагины».", BUTTONS
            self.step = "default"
            return ("Основной поставщик\n\n«Самый дешёвый» сравнивает доступные предложения за весь заказ.",
                    [["Самый дешёвый"]] + [[BRANDS.get(n,n)] for n in sorted(providers)] + [["Настройки выдачи", "Меню"]])
        if value == "Режим выдачи":
            self.step = "mode"
            return ("Режим выдачи\n\nАвто разрешает списание без подтверждения по выбранному правилу для новых заказов.",
                    [["По подтверждению"], ["Авто у основного"], ["Настройки выдачи", "Меню"]])
        if value == "Инструкция покупателю":
            self.step = "instruction"
            return "Введите текст после кодов. Сейчас:\n" + store.get("instruction", INSTRUCTION), [["Меню"]]
        if value == "Повторить запросы выбора":
            self.flow.db.execute("UPDATE purchases SET revision=revision+1,options='{}' WHERE stage='offers'")
            return "Бот повторно пришлёт предложения на следующем опросе.", [["Заказы", "Меню"]]
        if value == "Журнал закупок":
            buttons = self.recheck_buttons()
            self.step = "recheck"
            return "История выдачи теперь в заказах.", buttons + [["Заказы", "Меню"]]
        return None
