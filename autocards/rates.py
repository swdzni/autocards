"""Estimate RUB/USD from a matched GGsel price pair, never from a payout fee."""
import asyncio
import logging
import time

from .api import ApiError
from .ggsel import number
from .ggsel_pricing import amount
from .models import ContractError

INTERVAL = 3600


def conversion(product, product_id):
    if not isinstance(product, dict) or number(product.get("id")) != product_id:
        raise ContractError("GGsel вернул цену другого товара")
    prices = product.get("prices")
    if not isinstance(prices, dict):
        raise ContractError("Нет цен GGsel")
    pairs = []
    for key in ("initial", "default"):
        pair = prices.get(key)
        if not isinstance(pair, dict):
            continue
        rub, usd = amount(pair.get("RUB")), amount(pair.get("USD"))
        if rub and usd:
            pairs.append((usd, rub))
    if not pairs:
        raise ContractError("Нет пары цен RUB и USD")
    usd, rub = max(pairs)
    return rub / usd


def cached_usd(store):
    age = time.time() - float(store.get("conversion_checked", 0))
    if not 0 <= age < INTERVAL * 2:
        return None
    return amount(store.get("conversion_usd")) or None


async def refresh(engine):
    store = engine.store
    sources = {key.split(":")[1] for (key,) in store.db.execute(
        "SELECT DISTINCT offer FROM supplier_items WHERE offer LIKE 'ggsel:%'")}
    if not sources or not engine.ggsel or engine.stopped["GGsel"].is_set():
        return
    for product_id in sorted(sources):
        try:
            data = await engine.ggsel.v1(f"products/{number(product_id)}/data")
            rate = conversion(data.get("product"), product_id)
        except ContractError:
            continue
        if rate != cached_usd(store):
            logging.info("Конвертация GGsel · %.4f ₽/$ · товар %s", rate, product_id)
        with store.db:
            store.db.execute("BEGIN")
            store.put("conversion_usd", rate)
            store.put("conversion_checked", time.time())
        return
    raise ContractError("Нет конвертации GGsel у привязанных товаров")


def cached_star(store):
    age = time.time() - float(store.get("star_checked", 0))
    if 0 <= age < INTERVAL * 2:
        return amount(store.get("star_course")) or None


async def refresh_star(engine):
    rate = await engine.api.payout_rate()
    if rate != cached_star(engine.store):
        logging.info("Starvell · курс вывода %.4f ₽/USDT", rate)
    engine.store.put("star_course", rate)
    engine.store.put("star_checked", time.time())
    engine.pricer.wake.set()


async def monitor(engine):
    retry_at = {}
    while True:
        now = time.time()
        for platform, field, operation in (("Starvell", "star_checked", refresh_star),
                                            ("GGsel", "conversion_checked", refresh)):
            checked = float(engine.store.get(field, 0))
            if (engine.connections[platform] != "подключён" or engine.manual_rate
                    or now < retry_at.get(platform, 0) or 0 <= now - checked < INTERVAL):
                continue
            try:
                await operation(engine)
            except Exception as exc:
                if not engine.denied(exc):
                    detail = str(exc) if isinstance(exc, (ApiError, ContractError)) else type(exc).__name__
                    logging.warning("Конвертация %s · %s", platform, detail)
                retry_at[platform] = now + 300
        await asyncio.sleep(10)
