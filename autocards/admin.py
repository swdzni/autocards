import asyncio
import logging
import re

from .supplier_menu import SupplierMenu
from .api import ApiError
from .models import Order, offer_id, validate_template


MENU = [["Заказы", "Автоответы"], ["Плагины", "Поставщики"], ["Проверить отправки"]]
REPLIES = [["Добавить или изменить команду", "Ответ на отзыв"], ["Меню"]]
PLUGINS = [["Привязать объявление", "Отвязать объявление"], ["Меню"]]


class Admin:
    def __init__(self, telegram, engine):
        self.telegram = telegram
        self.engine = engine
        self.store = engine.store
        self.step = None
        self.choice = None
        self.suppliers = SupplierMenu(engine.fulfillment) if engine.fulfillment else None

    def owner_text(self, update):
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        if (chat.get("type") != "private" or chat.get("id") != self.telegram.owner
                or msg.get("from", {}).get("id") != self.telegram.owner or not msg.get("text")):
            return None
        return msg["text"].strip()

    async def receive(self, update):
        value = self.owner_text(update)
        if (value and self.suppliers and self.suppliers.step in ("search", "results")
                and value not in ("/start", "/menu", "/cancel", "Меню", "Поставщики")):
            return await self.suppliers.browse(value)
        return self.handle(update)

    def handle(self, update):
        value = self.owner_text(update)
        if not value:
            return None
        if value in {"/start", "/menu", "/cancel", "Меню"}:
            self.step = None
            if self.suppliers:
                self.suppliers.step = None
            return "Управление магазином Starvell", MENU
        if self.suppliers and self.step is None:
            result = self.suppliers.handle(value)
            if result:
                return result
        if self.step == "name":
            if not re.fullmatch(r"![\w-]{1,48}", value):
                return "Введите имя команды, например !привет.", [["Меню"]]
            self.step, self.choice = "command", value.casefold()
            old = self.store.commands().get(self.choice)
            return ("Текущий ответ: " + old + "\n" if old else "") + "Введите новый текст ответа.", [["Меню"]]
        if self.step in ("command", "review"):
            validate_template(value, 2048 if self.step == "command" else 1000)
            if self.step == "command":
                self.store.command(self.choice, value)
            else:
                self.store.put("review", value)
            self.step = None
            return "Ответ сохранён.", REPLIES
        if self.step in ("bind_name", "unbind_name"):
            names = self.engine.plugins if self.step == "bind_name" else {p for _, p in self.store.bindings()}
            if value not in names:
                return "Введите имя из списка или вернитесь в меню.", PLUGINS
            self.step = "link" if self.step == "bind_name" else "unlink"
            self.choice = value
            return "Пришлите ссылку на объявление Starvell.", [["Меню"]]
        if self.step in ("link", "unlink"):
            self.store.bind(offer_id(value), self.choice, remove=self.step == "unlink")
            self.step = None
            return "Привязки сохранены.", PLUGINS
        if value == "Заказы":
            orders = sorted(self.engine.active.values(), key=lambda o: o.created, reverse=True)
            if self.engine.seller is None:
                return "Ожидаю подключения к Starvell.", MENU
            lines = [o.render("#{order} · {buyer} · {group} · {product} · {proceeds}", 4096) for o in orders[:20]]
            return "\n".join([f"Активных заказов: {len(orders)}", *lines]), MENU
        if value == "Автоответы":
            names = ", ".join(self.store.commands())
            return f"Команды: {names}\nШаблон отзыва: {self.store.get('review')}\nПоля: " + ", ".join(
                "{" + k + "}" for k in Order.fields), REPLIES
        if value == "Добавить или изменить команду":
            self.step = "name"
            return "Введите команду, например !привет или !позвать.", [["Меню"]]
        if value == "Ответ на отзыв":
            self.step = "review"
            return "Введите новый текст ответа на отзыв. Доступны {date}, {product}, {buyer}, {group}, {order}, {proceeds}.", [["Меню"]]
        if value == "Плагины":
            lines = [f"{p} · https://starvell.com/offers/{o}" for o, p in self.store.bindings()]
            return "\n".join(["Установлены: " + (", ".join(self.engine.plugins) or "пока нет"), *lines]), PLUGINS
        if value in ("Привязать объявление", "Отвязать объявление"):
            bind = value == "Привязать объявление"
            names = sorted(self.engine.plugins if bind else {p for _, p in self.store.bindings()})
            if not names:
                return "Пока нет доступных плагинов." if bind else "Привязок пока нет.", PLUGINS
            self.step = "bind_name" if bind else "unbind_name"
            return "Выберите плагин.", [[n] for n in names] + [["Меню"]]
        if value == "Проверить отправки":
            pending = self.store.unresolved()
            return ("Сверьте с историей сервиса:\n" + "\n".join(pending) if pending else
                    "Все зарегистрированные отправки подтверждены."), MENU
        return "Выберите действие.", MENU

    async def callback(self, query):
        chat = (query.get("message") or {}).get("chat") or {}
        if (chat.get("type") == "private" and chat.get("id") == self.telegram.owner
                and query.get("from", {}).get("id") == self.telegram.owner and self.suppliers):
            result = self.engine.fulfillment.choose(query.get("data", ""))
            await self.telegram.acknowledge(query["id"], result)

    async def run(self):
        offset = int(self.store.get("telegram_offset", 0))
        while True:
            try:
                for update in await self.telegram.updates(offset):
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
                logging.error("Telegram: %s", exc if isinstance(exc, ApiError) else type(exc).__name__)
                await asyncio.sleep(5)
