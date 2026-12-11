"""Install trusted local modules in this package, then restart autocards."""
from abc import ABC, abstractmethod
from importlib import import_module
from pkgutil import iter_modules
import logging
import re

from ..models import Order


class OrderPlugin(ABC):
    name: str

    @abstractmethod
    async def on_order(self, order: Order):
        """Handle a paid order for a bound offer. A raised exception requires operator review."""


def discover():
    plugins = {}
    for entry in iter_modules(__path__):
        if entry.name.startswith("_") or entry.name == "suppliers":
            continue
        try:
            plugin = import_module(f"{__name__}.{entry.name}").Plugin()
            if not isinstance(plugin, OrderPlugin) or not re.fullmatch(r"[a-z0-9_-]{1,48}", plugin.name):
                raise ValueError("Некорректный класс Plugin или его name")
            if plugin.name in plugins:
                raise ValueError("Повторяется имя плагина")
            plugins[plugin.name] = plugin
        except Exception as exc:
            logging.error("Загрузка плагина %s: %s", entry.name, type(exc).__name__)
    return plugins
