import logging
import os
from .approute import AppRoute
from .dpgame import DPGame
from .fazercards import FazerCards


def configured(session, *, strict=False):
    result = {}
    for provider in (DPGame, FazerCards, AppRoute):
        prefix = provider.name.upper()
        key = os.getenv(prefix + "_API_KEY")
        if key:
            url = os.getenv(prefix + "_BASE_URL", "")
            try:
                result[provider.name] = provider(session, url, key)
            except ValueError as exc:
                if strict:
                    raise
                logging.error("Настройка поставщика %s: %s", provider.name, exc)
    return result
