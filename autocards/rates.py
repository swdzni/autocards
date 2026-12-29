"""Daily Bank of Russia quotes for GGsel and an independent Starvell payout rate."""
import asyncio
from datetime import datetime
import logging
import time
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import aiohttp

from .api import ApiError
from .ggsel_pricing import amount, Conversion
from .models import ContractError

INTERVAL = 3600
MOSCOW = ZoneInfo("Europe/Moscow")


def day(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, MOSCOW).date()


def parse_cbr(body, requested):
    try:
        root = ElementTree.fromstring(body)
        effective = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
        if root.tag != "ValCurs" or not 0 <= (requested - effective).days <= 14:
            raise ValueError
        usd, = root.findall("Valute[CharCode='USD']")
        nominal = amount(usd.findtext("Nominal"))
        value = amount(usd.findtext("Value", "").replace(",", "."))
        if not nominal or not value:
            raise ValueError
        return effective, value / nominal
    except (ElementTree.ParseError, KeyError, ValueError, LookupError, TypeError):
        raise ContractError("Не удалось проверить курс USD Банка России") from None


async def fetch_cbr(session, requested):
    try:
        async with session.get("https://www.cbr.ru/scripts/XML_daily.asp",
                               params={"date_req": requested.strftime("%d/%m/%Y")},
                               timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as response:
            if response.status != 200:
                raise ContractError(f"Банк России · HTTP {response.status}")
            return parse_cbr(await response.read(), requested)
    except (aiohttp.ClientError, TimeoutError):
        raise ContractError("Банк России временно недоступен") from None


def quote(store, date):
    return amount(store.get("cbr/" + date.isoformat())) or None


def cached_usd(store):
    return quote(store, day())


def conversion(engine, paid=None):
    today = day()
    sale = day(paid) if paid is not None else today
    manual = engine.manual_rate
    payout = manual or quote(engine.store, today)
    credit = manual or quote(engine.store, sale)
    if not credit or not payout:
        return None
    source = "вручную" if manual else f"ЦБ {sale:%d.%m}"
    return Conversion(credit, payout, engine.gg_cost_rate or credit, engine.card_factor, source)


async def ensure_quote(engine, requested):
    if quote(engine.store, requested) or engine.manual_rate or not engine.ggsel:
        return
    _, rate = await fetch_cbr(engine.ggsel.session, requested)
    engine.store.put("cbr/" + requested.isoformat(), rate)
    if requested == day():
        logging.info("GGsel · %s", engine.rate_label)
        engine.pricer.wake.set()


async def refresh(engine):
    await ensure_quote(engine, day())
    engine.store.put("cbr_checked", time.time())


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
                                            ("GGsel", "cbr_checked", refresh)):
            checked = float(engine.store.get(field, 0))
            fresh = 0 <= now - checked < INTERVAL
            if platform == "GGsel" and (day(checked) != day(now) or not cached_usd(engine.store)):
                fresh = False
            ready = (engine.ggsel and not engine.stopped["GGsel"].is_set() if platform == "GGsel"
                     else engine.connections[platform] == "подключён")
            if (not ready or engine.manual_rate
                    or now < retry_at.get(platform, 0) or fresh):
                continue
            try:
                await operation(engine)
            except Exception as exc:
                if not engine.denied(exc):
                    detail = str(exc) if isinstance(exc, (ApiError, ContractError)) else type(exc).__name__
                    logging.warning("Конвертация %s · %s", platform, detail)
                retry_at[platform] = now + 300
        await asyncio.sleep(10)
