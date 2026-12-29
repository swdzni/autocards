import asyncio
from datetime import datetime
import logging
import re
from secrets import token_hex
from zoneinfo import ZoneInfo

from .supplier_menu import BRANDS, SupplierMenu
from .listings import Listings
from .order_menu import OrderMenu
from .api import ApiError
from .plugins.suppliers.base import SupplierError
from .models import marketplace, offer_id, validate_template


MENU = [["Заказы", "Объявления"], ["Плагины", "Площадки"], ["Настройки выдачи", "Автоответы"]]
LABELS = {"Заказы": "📦 Заказы", "Объявления": "🏷 Объявления", "Плагины": "🧩 Плагины",
          "Площадки": "🏪 Площадки", "Настройки выдачи": "⚙ Настройки", "Автоответы": "💬 Автоответы",
          "Журнал закупок": "Журнал закупок", "Проверить отправки": "⚠ Неподтверждённые операции",
          "Обновить данные автоцены": "↻ Обновить данные",
          "Обновить данные позиции": "↻ Обновить данные", "Меню": "⌂ Меню", "К объявлению": "‹ К объявлению", "Обновить расчёт": "↻ Обновить",
          "Назад по списку": "‹ Назад", "Дальше по списку": "Далее ›", "Добавить объявление": "＋ Добавить объявление"}
SCOPE_MENU = "Где отвечать"
SCOPES = {"Команды в чате": "command_scope", "Ответы на отзывы": "review_scope"}
MODES = {"Все объявления": "all", "Только привязанные": "bound"}
REPLIES = [["Команды чата", "Отзывы"], ["После выдачи"], [SCOPE_MENU, "Меню"]]
EDIT = [["Изменить текст"], ["Автоответы", "Меню"]]


class Admin:
    def __init__(self, telegram, engine):
        self.telegram = telegram
        self.engine = engine
        self.store = engine.store
        self.listings = Listings(engine)
        self.history = OrderMenu(engine)
        self.navigation = {}
        self.screen_id = None
        self.step = None
        self.choice = None
        self.suppliers = SupplierMenu(engine.fulfillment) if engine.fulfillment else None

    def platforms(self, detailed=False):
        lines = ["Площадки" if detailed else "Магазин"]
        if not detailed:
            waiting = self.store.db.execute("SELECT COUNT(*) FROM purchases WHERE stage='offers'").fetchone()[0]
            lines.append(f"Заказов {len(self.engine.active)}   ·   Ждут выбора {waiting}")
        counts = dict.fromkeys(self.engine.connections, 0)
        if detailed:
            for (offer,) in self.store.db.execute("SELECT offer FROM bindings UNION SELECT offer FROM supplier_items"):
                counts[marketplace(offer)] += 1
        for name, status in self.engine.connections.items():
            brief = status if detailed else status.split(" · ")[0]
            if not detailed and "INVALID_API_KEY" in status:
                brief = "INVALID_API_KEY"
            lines.append(f"\n{name} — {brief}")
            if detailed:
                orders = sum(o.platform == name for o in self.engine.active.values())
                lines.append(f"Привязок объявлений и вариантов — {counts[name]} · Заказов — {orders}")
                last = self.engine.last_poll.get(name)
                if last:
                    date = datetime.fromtimestamp(last, ZoneInfo("Europe/Moscow"))
                    lines.append(f"Опрос продаж · {date:%d.%m %H:%M:%S} МСК")
        if detailed:
            lines.append("\nПосле изменения .env перезапустите бота.")
            buttons = [[f"Объявления {name}", f"Заказы {name}"] for name in self.engine.connections]
            return "\n".join(lines), buttons + [["Меню"]]
        if self.engine.rate:
            lines.append("\n" + self.engine.rate_label)
        if self.engine.api and not self.engine.manual_rate:
            lines.append(self.engine.star_rate_label)
        return "\n".join(lines), MENU

    def orders(self, name=None):
        self.step = "orders"
        return self.history.open(name, "Выданные" if name else "Все")

    def plugin_list(self):
        providers = self.suppliers.flow.providers if self.suppliers else {}
        self.plugin_choices = {}
        buttons = []
        if self.suppliers:
            for name, brand in BRANDS.items():
                label = brand if name in providers else brand + " · не подключён"
                self.plugin_choices[label] = ("provider", name)
                buttons.append([label])
        modules = set(self.engine.plugins)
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
            rows = self.store.db.execute("SELECT offer,label FROM supplier_items WHERE provider=? ORDER BY offer", (name,))
            lines = [self.store.listing_label(o, label) for o, label in rows]
            title = BRANDS[name]
            hint = f"Для подключения заполните {name.upper()}_API_KEY и {name.upper()}_BASE_URL в .env и перезапустите бота."
        else:
            active = name in self.engine.plugins
            lines = [self.store.listing_label(o) for o, module in self.store.bindings() if module == name]
            title = name
            hint = "Модуль сейчас не загружен."
        self.step = "plugin_card"
        buttons = ([["Привязать объявление"]] if active else []) + ([["Отвязать объявление"]] if lines else [])
        summary = [f"{i}. {item.splitlines()[0][:64]}" for i, item in enumerate(lines[:6], 1)]
        if len(lines) > 6:
            summary.append("Остальные — в разделе «Объявления»")
        parts = [title, notice, None if active else hint,
                 f"Объявления ({len(lines)})" if lines else "Привязанных объявлений пока нет.", "\n".join(summary)]
        return "\n\n".join(filter(None, parts)), buttons + [["Плагины", "Меню"]]

    def commands_menu(self):
        self.step = "commands"
        return "Команды чата\n\nВыберите команду, чтобы посмотреть её ответ.", [
            [cmd] for cmd in self.store.commands()] + [["Добавить команду"], ["После выдачи"], ["Автоответы", "Меню"]]

    def scopes(self):
        self.step = "scopes"
        modes = {v: k for k, v in MODES.items()}
        scopes = SCOPES if self.engine.api else {"Команды в чате": "command_scope"}
        lines = [f"{label} — {modes.get(self.store.get(key, 'all'), 'Только привязанные')}"
                 for label, key in scopes.items()]
        return "Где отвечать\n\n" + "\n".join(lines), [[label] for label in scopes] + [["Автоответы", "Меню"]]

    def preview(self):
        self.step = "preview"
        if self.choice is None:
            return "Ответ на отзыв Starvell\n\n" + self.store.get("review"), EDIT
        return self.choice + "\n\n" + self.store.commands()[self.choice], EDIT

    def owner_text(self, update):
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if (chat.get("type") != "private" or chat.get("id") != self.telegram.owner
                or msg.get("from", {}).get("id") != self.telegram.owner or not msg.get("text")):
            return None
        return msg["text"] if update.get("_inline") else msg["text"].strip()

    async def receive(self, update):
        value = self.owner_text(update)
        if value in ("Настройки", "⚙ Настройки"):
            return self.handle({"message": {**update["message"], "text": "Настройки выдачи"}})
        if value in ("Общая автоцена", "Настройки объявлений", "Обновить данные автоцены"):
            self.step = None
            self.suppliers.step = None
            return self.suppliers.global_menu()
        if value == "После выдачи":
            self.step = "instruction_preview"
            return self.suppliers.instruction_view()
        if self.step == "instruction_preview" and value == "Изменить сообщение":
            self.step = "instruction_edit"
            return "Введите сообщение после последнего кода.", [["После выдачи", "Автоответы"]]
        if self.step == "instruction_edit" and value and value not in ("Меню", "Автоответы", "/start", "/menu", "/cancel"):
            validate_template(value, 900 if self.engine.api else 1600)
            self.store.put("instruction", value)
            self.step = "instruction_preview"
            text, buttons = self.suppliers.instruction_view()
            return "Сохранено\n\n" + text, buttons
        if self.step == "orders":
            await self.history.prepare(value)
            result = self.history.handle(value)
            if result:
                oid = self.history.actions.get(value)
                if oid and self.suppliers:
                    self.suppliers.recheck_buttons()
                    for label, (order_id, _) in self.suppliers.rechecks.items():
                        if order_id == oid:
                            result[1].insert(0, [label])
                            self.suppliers.step = "recheck"
                return result
            if value in ("Проверить отправки", "Повторить запросы выбора", "Журнал закупок"):
                self.step = None
        if value in ("Площадки", "Обновить статус", "Заказы"):
            return self.handle(update)
        if value in ("Объявления GGsel", "Объявления Starvell", "Заказы GGsel", "Заказы Starvell"):
            section, name = value.split()
            if self.suppliers:
                self.suppliers.step = None
            if section == "Заказы":
                self.step = None
                return self.orders(name)
            self.step = "listings"
            return self.listings.open_directory(name)
        if value and value.startswith("https://") and (self.step in ("module_link", "module_unlink") or
                (self.step == "supplier_binding" and self.suppliers.step in ("link", "unlink"))):
            url, _, sku = value.partition(" ")
            if marketplace(offer_id(url)) == "GGsel":
                remove = self.step == "module_unlink" or (self.step == "supplier_binding" and self.suppliers.step == "unlink")
                if self.suppliers:
                    self.suppliers.step = None
                self.step = "listings"
                return await self.listings.open_ggsel(url, self.plugin, remove, sku.strip())
        if (value == "Подобрать остальных" and self.step == "plugin_card" and self.suppliers
                and self.plugin == ("provider", self.suppliers.provider) and self.suppliers.offer):
            self.listings.offer = self.suppliers.offer
            await self.listings.refresh_price()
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
        if (value and self.step in (None, "orders") and self.suppliers and self.suppliers.step == "recheck"
                and value in self.suppliers.rechecks):
            oid, reference = self.suppliers.rechecks.pop(value)
            self.suppliers.step = None
            result = await self.suppliers.flow.reopen_approute(oid, reference)
            return result, [["Заказы", "Меню"]]
        result = self.handle(update)
        if (value in ("DPGame", "AppRoute") and self.step == "plugin_card"
                and self.plugin == ("provider", value.lower())):
            provider = self.suppliers.flow.providers.get(value.lower())
            if provider:
                try:
                    balance = self.suppliers.usd(await provider.balance())
                except SupplierError:
                    balance = "не удалось получить"
                return self.plugin_card(f"Баланс {value}: " + balance)
        if value and self.suppliers and self.suppliers.step == "confirm_sku" and self.step == "supplier_binding":
            return await self.suppliers.item_preview()
        return result

    def handle(self, update):
        value = self.owner_text(update)
        if not value:
            return None
        if value in {"/start", "/menu", "/cancel", "Меню", "Площадки", "Обновить статус", "Заказы"}:
            self.step = None
            if self.suppliers:
                self.suppliers.step = None
            if value == "Заказы":
                return self.orders()
            return self.platforms(value in ("Площадки", "Обновить статус"))
        if value in ("Плагины", "Настройки выдачи", "Поставщики", "Автоответы"):
            self.step = None
            if self.suppliers:
                self.suppliers.step = None
            if value == "Плагины":
                return self.plugin_list()
            if value == "Автоответы":
                if not self.engine.api:
                    return "Автоответы GGsel", [["Команды чата"], ["После выдачи"], [SCOPE_MENU, "Меню"]]
                return "Команды чата действуют на подключённых площадках. Ответы на отзывы — только на Starvell.", REPLIES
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
            prompt = "Пришлите ссылку на объявление Starvell или GGsel."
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
        if value == "Отзывы" and self.engine.api:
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
            validate_template(value, 2048 if self.choice and not self.engine.api else 1000)
            if self.choice:
                self.store.command(self.choice, value)
            else:
                self.store.put("review", value)
            text, buttons = self.preview()
            return "Сохранено\n\n" + text, buttons
        if value == "Проверить отправки":
            pending = self.store.unresolved()
            return ("У этих операций нет подтверждения. Сверьте результат в чате или кабинете до повтора.\n" + "\n".join(pending) if pending else
                    "Все зарегистрированные отправки подтверждены."), [["Заказы", "Меню"]]
        return "Выберите действие.", MENU

    async def present(self, result, mid=None):
        """Use short per-screen tokens, never put a product name or user text in callback_data."""
        text, rows = result
        nonce = token_hex(6)
        actions = {}
        keyboard = []
        for row in rows:
            buttons = []
            for value in row:
                token = f"nav:{nonce}:{len(actions)}"
                actions[token] = value
                label = LABELS.get(value, value)
                if self.step == "plugin_list":
                    label = ("🟡 " if value.endswith(" · не подключён") else "🟢 " if value != "Меню" else "") + label
                if value == "Общая автоцена":
                    label = "Автоцена"
                if value in ("Объявления Starvell", "Объявления GGsel") and self.step == "listings":
                    label = value.split()[1]
                if self.step == "listings" and self.listings.step == "card" and value in BRANDS.values():
                    if self.engine.fulfillment and value.lower() in self.engine.fulfillment.mappings(self.listings.offer):
                        label = "✓ " + value
                buttons.append({"text": label, "callback_data": token})
            keyboard.append(buttons)
        if self.step == "listings" and self.listings.step == "card":
            url = self.store.listing(self.listings.offer).splitlines()[-1]
            if url.startswith("https://"):
                keyboard.insert(-1, [{"text": "Открыть на площадке ↗", "url": url}])
        try:
            self.screen_id = await self.telegram.screen(text, keyboard, mid)
        except ApiError as exc:
            if not mid or exc.status != 400:
                raise
            self.screen_id = await self.telegram.screen(text, keyboard)
        self.navigation = actions

    async def navigate(self, query):
        mid = query["message"].get("message_id")
        action = self.navigation.get(query["data"])
        if not action or mid != self.screen_id:
            await self.telegram.acknowledge(query["id"], "Этот экран устарел. Откройте /menu")
            return
        await self.telegram.acknowledge(query["id"], "")
        self.navigation.clear()
        msg = {"chat": query["message"]["chat"], "from": query["from"], "text": action}
        try:
            result = await self.receive({"message": msg, "_inline": True})
        except (ApiError, ValueError, SupplierError) as exc:
            result = (str(exc), [["Меню"]])
        except Exception:
            logging.exception("Не удалось открыть раздел Telegram")
            result = ("Не удалось открыть раздел. Попробуйте ещё раз.", [["Меню"]])
        if result:
            await self.present(result, mid)

    async def callback(self, query):
        chat = (query.get("message") or {}).get("chat") or {}
        if (chat.get("type") == "private" and chat.get("id") == self.telegram.owner
                and query.get("from", {}).get("id") == self.telegram.owner):
            if query.get("data", "").startswith("nav:"):
                return await self.navigate(query)
            if not self.suppliers:
                return
            result = self.engine.fulfillment.choose(query.get("data", ""), query.get("message"))
            await self.telegram.acknowledge(query["id"], result)
            if query.get("data", "").startswith("cancel:"):
                async with self.engine.fulfillment.cards_lock:
                    await self.engine.fulfillment.sync_cards()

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
                        await self.present(result)
            except Exception as exc:
                if isinstance(exc, ApiError) and exc.service == "Telegram" and exc.method == "getUpdates" and exc.denied:
                    raise
                connected = False
                logging.error("Telegram: %s", exc if isinstance(exc, ApiError) else type(exc).__name__)
                await asyncio.sleep(5)
