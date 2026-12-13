import asyncio
import logging
import re

from .supplier_menu import BRANDS, SupplierMenu
from .listings import Listings
from .api import ApiError
from .plugins.suppliers.base import SupplierError
from .models import offer_id, validate_template


MENU = [["Заказы", "Объявления"], ["Плагины", "Автоответы"], ["Настройки выдачи", "Проверить отправки"]]
SCOPE_MENU = "Где отвечать"
SCOPES = {"Команды в чате": "command_scope", "Ответы на отзывы": "review_scope"}
MODES = {"Все объявления": "all", "Только привязанные": "bound"}
REPLIES = [["Команды чата", "Отзывы"], [SCOPE_MENU, "Меню"]]
EDIT = [["Изменить текст"], ["Автоответы", "Меню"]]


class Admin:
    def __init__(self, telegram, engine):
        self.telegram = telegram
        self.engine = engine
        self.store = engine.store
        self.listings = Listings(engine)
        self.step = None
        self.choice = None
        self.suppliers = SupplierMenu(engine.fulfillment) if engine.fulfillment else None

    def plugin_list(self):
        providers = self.suppliers.flow.providers if self.suppliers else {}
        self.plugin_choices = {}
        buttons = []
        if self.suppliers:
            for name, brand in BRANDS.items():
                label = brand if name in providers else brand + " · не подключён"
                self.plugin_choices[label] = ("provider", name)
                buttons.append([label])
        modules = set(self.engine.plugins) | {name for _, name in self.store.bindings()}
        for name in sorted(modules):
            label = f"Модуль {name}"
            if name not in self.engine.plugins:
                label += " · не загружен"
            self.plugin_choices[label] = ("module", name)
            buttons.append([label])
        self.step = "plugin_list"
        return "Плагины" + ("\n\nВыберите плагин для просмотра объявлений." if buttons else "\n\nНет загруженных плагинов."), buttons + [["Меню"]]

    def plugin_card(self, notice=None):
        kind, name = self.plugin
        if kind == "provider":
            active = name in self.suppliers.flow.providers
            rows = self.store.db.execute("SELECT offer,label,sku FROM supplier_items WHERE provider=? ORDER BY offer", (name,))
            lines = [f"https://starvell.com/offers/{o}\n{label or sku}" for o, label, sku in rows]
            title = BRANDS[name]
            hint = f"Для подключения заполните {name.upper()}_API_KEY и {name.upper()}_BASE_URL в .env и перезапустите бота."
        else:
            active = name in self.engine.plugins
            lines = [f"https://starvell.com/offers/{o}" for o, module in self.store.bindings() if module == name]
            title = name
            hint = "Модуль сейчас не загружен."
        self.step = "plugin_card"
        buttons = ([["Привязать объявление"]] if active else []) + ([["Отвязать объявление"]] if lines else [])
        parts = [title, notice, None if active else hint,
                 f"Объявления ({len(lines)})" if lines else "Привязанных объявлений пока нет.", *lines]
        return "\n\n".join(filter(None, parts)), buttons + [["Плагины", "Меню"]]

    def commands_menu(self):
        self.step = "commands"
        return "Команды чата\n\nВыберите команду, чтобы посмотреть её ответ.", [
            [cmd] for cmd in self.store.commands()] + [["Добавить команду"], ["Автоответы", "Меню"]]

    def scopes(self):
        self.step = "scopes"
        modes = {v: k for k, v in MODES.items()}
        lines = [f"{label} — {modes.get(self.store.get(key, 'all'), 'Только привязанные')}"
                 for label, key in SCOPES.items()]
        return "Где отвечать\n\n" + "\n".join(lines), [[label] for label in SCOPES] + [["Автоответы", "Меню"]]

    def preview(self):
        self.step = "preview"
        if self.choice is None:
            return "Ответ на отзыв\n\n" + self.store.get("review"), EDIT
        return self.choice + "\n\n" + self.store.commands()[self.choice], EDIT

    def owner_text(self, update):
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if (chat.get("type") != "private" or chat.get("id") != self.telegram.owner
                or msg.get("from", {}).get("id") != self.telegram.owner or not msg.get("text")):
            return None
        return msg["text"].strip()

    async def receive(self, update):
        value = self.owner_text(update)
        if (value == "Подобрать остальных" and self.step == "plugin_card" and self.suppliers
                and self.plugin == ("provider", self.suppliers.provider) and self.suppliers.offer):
            self.listings.offer = self.suppliers.offer
            self.step = "listings"
            return self.listings.query_prompt()
        if value == "Объявления" or (value and self.step == "listings" and value not in
                ("/start", "/menu", "/cancel", "Меню", "Автоответы", "Плагины", "Настройки выдачи", "Поставщики")):
            if self.suppliers:
                self.suppliers.step = None
            self.step = "listings"
            return await self.listings.handle(value)
        if (value and self.suppliers and self.suppliers.step in ("search", "results")
                and value not in ("/start", "/menu", "/cancel", "Меню", "Плагины", "Настройки выдачи", "Автоответы", "Поставщики")):
            return await self.suppliers.browse(value)
        if value == "Обновить данные" and self.suppliers and self.suppliers.step == "confirm_sku":
            return await self.suppliers.item_preview()
        result = self.handle(update)
        if value == "DPGame" and self.step == "plugin_card" and self.plugin == ("provider", "dpgame"):
            provider = self.suppliers.flow.providers.get("dpgame")
            if provider:
                try:
                    balance = self.suppliers.usd(await provider.balance())
                except SupplierError:
                    balance = "не удалось получить"
                return self.plugin_card("Баланс DPGame: " + balance)
        if value and self.suppliers and self.suppliers.step == "confirm_sku" and self.step == "supplier_binding":
            return await self.suppliers.item_preview()
        return result

    def handle(self, update):
        value = self.owner_text(update)
        if not value:
            return None
        if value in {"/start", "/menu", "/cancel", "Меню"}:
            self.step = None
            if self.suppliers:
                self.suppliers.step = None
            return "Управление магазином Starvell", MENU
        if value in ("Плагины", "Настройки выдачи", "Поставщики", "Автоответы"):
            self.step = None
            if self.suppliers:
                self.suppliers.step = None
            if value == "Плагины":
                return self.plugin_list()
            if value == "Автоответы":
                return "Автоответы\n\nЧто настроить?", REPLIES
        if value == SCOPE_MENU and self.step != "edit_reply":
            if self.suppliers:
                self.suppliers.step = None
            return self.scopes()
        if self.step == "scopes" and value in SCOPES:
            self.choice = value
            self.step = "choose_scope"
            return f"{value}\n\nСписок привязанных объявлений доступен в разделе «Объявления».", [
                [label] for label in MODES] + [[SCOPE_MENU, "Меню"]]
        if self.step == "choose_scope" and value in MODES:
            self.store.put(SCOPES[self.choice], MODES[value])
            logging.info("Настройка автоответов: %s — %s", self.choice, value)
            return self.scopes()
        if self.step == "plugin_list":
            if value in self.plugin_choices:
                self.plugin = self.plugin_choices[value]
                return self.plugin_card()
            return self.plugin_list()
        if self.step == "plugin_card":
            kind, name = self.plugin
            if value not in ("Привязать объявление", "Отвязать объявление"):
                return self.plugin_card()
            link = value == "Привязать объявление"
            if kind == "provider":
                if link and name not in self.suppliers.flow.providers:
                    return self.plugin_card()
                self.suppliers.provider = name
                self.suppliers.step = "link" if link else "unlink"
                self.step = "supplier_binding"
            else:
                if link and name not in self.engine.plugins:
                    return self.plugin_card()
                self.step = "module_link" if link else "module_unlink"
            prompt = "Пришлите ссылку на объявление Starvell."
            if link and kind == "provider":
                prompt += " Затем выберите товар в каталоге."
            return prompt, [["Плагины", "Меню"]]
        if self.step == "supplier_binding":
            result = self.suppliers.handle(value)
            if self.suppliers.step is None:
                text, buttons = self.plugin_card(result[0] if result else None)
                if (value == "Подтвердить привязку" and
                        self.suppliers.flow.providers.keys() - self.suppliers.flow.mappings(self.suppliers.offer).keys()):
                    buttons = [["Подобрать остальных"]] + buttons
                return text, buttons
            return result
        if self.step in ("module_link", "module_unlink"):
            self.store.bind(offer_id(value), self.plugin[1], remove=self.step == "module_unlink")
            return self.plugin_card("Привязки сохранены.")
        if self.suppliers and self.step is None:
            result = self.suppliers.handle(value)
            if result:
                return result
        if value == "Команды чата":
            return self.commands_menu()
        if value == "Отзывы":
            self.choice = None
            return self.preview()
        if self.step == "commands":
            if value == "Добавить команду":
                self.step = "name"
                return "Введите имя новой команды, например !привет.", [["Команды чата", "Меню"]]
            if value in self.store.commands():
                self.choice = value
                return self.preview()
            return self.commands_menu()
        if self.step == "name":
            if not re.fullmatch(r"![\w-]{1,48}", value):
                return "Введите имя команды, например !привет.", [["Команды чата", "Меню"]]
            self.choice = value.casefold()
            if self.choice in self.store.commands():
                return self.preview()
            self.step = "edit_reply"
            return "Введите ответ на " + self.choice, [["Доступные поля"], ["Автоответы", "Меню"]]
        if self.step == "preview":
            if value != "Изменить текст":
                return self.preview()
            self.step = "edit_reply"
            return "Введите новый текст ответа.", [["Доступные поля"], ["Автоответы", "Меню"]]
        if self.step == "edit_reply":
            if value == "Доступные поля":
                return ("Поля шаблона\n\n{buyer} — покупатель\n{product} — товар\n{group} — группа\n"
                        "{order} — номер заказа\n{date} — дата заказа\n{proceeds} — сумма до вывода\n\nВведите текст ответа.",
                        [["Автоответы", "Меню"]])
            validate_template(value, 2048 if self.choice else 1000)
            if self.choice:
                self.store.command(self.choice, value)
            else:
                self.store.put("review", value)
            text, buttons = self.preview()
            return "Сохранено\n\n" + text, buttons
        if value == "Заказы":
            orders = sorted(self.engine.active.values(), key=lambda o: o.created, reverse=True)
            if self.engine.seller is None:
                return "Ожидаю подключения к Starvell.", MENU
            lines = [o.render("#{order} · {buyer} · {group} · {product} · {proceeds}", 4096) for o in orders[:20]]
            return "\n".join([f"Активных заказов: {len(orders)}", *lines]), MENU
        if value == "Проверить отправки":
            pending = self.store.unresolved()
            return ("Сверьте с историей сервиса:\n" + "\n".join(pending) if pending else
                    "Все зарегистрированные отправки подтверждены."), MENU
        return "Выберите действие.", MENU

    async def callback(self, query):
        chat = (query.get("message") or {}).get("chat") or {}
        if (chat.get("type") == "private" and chat.get("id") == self.telegram.owner
                and query.get("from", {}).get("id") == self.telegram.owner and self.suppliers):
            result = self.engine.fulfillment.choose(query.get("data", ""), query.get("message"))
            await self.telegram.acknowledge(query["id"], result)

    async def run(self):
        offset = int(self.store.get("telegram_offset", 0))
        connected = False
        while True:
            try:
                updates = await self.telegram.updates(offset)
                if not connected:
                    logging.info("Telegram: опрос обновлений работает")
                    connected = True
                for update in updates:
                    try:
                        if "callback_query" in update:
                            result = None
                            # A repeated update cannot select a second supplier.
                            try:
                                await self.callback(update["callback_query"])
                            except ApiError as exc:
                                logging.warning("Ответ на кнопку Telegram: %s", exc)
                        else:
                            result = await self.receive(update)
                    except ValueError as exc:
                        result = (str(exc), [["Меню"]])
                    offset = update["update_id"] + 1
                    self.store.put("telegram_offset", offset)
                    if result:
                        await self.telegram.send(*result)
            except Exception as exc:
                connected = False
                logging.error("Telegram: %s", exc if isinstance(exc, ApiError) else type(exc).__name__)
                await asyncio.sleep(5)
