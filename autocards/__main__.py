import argparse
import asyncio
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import fcntl
import logging
import os
from pathlib import Path
import re

import aiohttp
from dotenv import load_dotenv

from .admin import Admin
from .api import ApiError, Starvell, Telegram
from .engine import Engine
from .ggsel import GGsel
from .models import ContractError
from .fulfillment import Fulfillment
from .plugins.suppliers import configured
from .plugins.suppliers.base import SupplierError
from .plugins import discover
from .store import Store
from .rates import monitor


@contextmanager
def single_instance(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Для этого файла состояния уже запущен бот") from None
        yield


def read_rate(name):
    value = os.getenv(name, "").strip().replace(",", ".")
    if not value:
        return None
    try:
        rate = Decimal(value)
        if rate.is_finite() and rate > 0:
            return rate
    except InvalidOperation:
        pass
    raise ValueError(f"Укажите положительный курс {name} или оставьте поле пустым")


async def run(check, check_suppliers=False, check_ggsel=False, check_starvell=False):
    load_dotenv(Path(".env"))
    if check_suppliers:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), cookie_jar=aiohttp.DummyCookieJar()) as session:
            providers = configured(session, strict=True)
            if not providers:
                raise ValueError("Нет настроенных поставщиков. Заполните URL и ключи в .env")
            failed = []
            for name, provider in providers.items():
                try:
                    await provider.check()
                    logging.info("%s: доступ подтверждён", name)
                except SupplierError as exc:
                    failed.append(str(exc))
            if failed:
                raise ValueError(", ".join(failed))
        return
    seller = os.getenv("GGSEL_SELLER_ID", "").strip()
    key = os.getenv("GGSEL_API_KEY", "").strip()
    if check_ggsel and not (seller and key):
        raise ValueError("Для GGsel заполните GGSEL_SELLER_ID и GGSEL_API_KEY")
    if check_ggsel:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), cookie_jar=aiohttp.DummyCookieJar()) as session:
            invoice = await GGsel(session, seller, key).check()
            logging.info("GGsel v1 и v2 доступны. %s", "Заказ и товар проверены." if invoice else "Продаж пока нет.")
        return
    star_key = os.getenv("STARVELL_API_KEY", "").strip()
    invalid = {}
    if bool(seller) != bool(key):
        invalid["GGsel"] = "заполните GGSEL_SELLER_ID и GGSEL_API_KEY в .env"
    elif seller and not re.fullmatch(r"[1-9][0-9]{0,18}", seller):
        invalid["GGsel"] = "укажите числовой GGSEL_SELLER_ID в .env"
    if star_key and not re.fullmatch(r"stv_[!-~]+", star_key):
        invalid["Starvell"] = "STARVELL_API_KEY должен начинаться с stv_ и не содержать пробелов"
    if not star_key and os.getenv("STARVELL_SESSION"):
        invalid["Starvell"] = "замените STARVELL_SESSION на STARVELL_API_KEY из https://starvell.com/settings/api"
    if check_starvell:
        if not star_key or "Starvell" in invalid:
            raise ValueError(invalid.get("Starvell", "Заполните STARVELL_API_KEY из https://starvell.com/settings/api"))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), cookie_jar=aiohttp.DummyCookieJar()) as session:
            await Starvell(session, star_key).check()
            logging.info("Starvell Seller API v1 · профиль, продажи, чаты, отзывы и курс доступны")
        return
    if not (star_key or key or seller):
        raise ValueError(invalid.get("Starvell", "Заполните STARVELL_API_KEY или GGSEL_SELLER_ID и GGSEL_API_KEY"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    owner = os.getenv("TELEGRAM_OWNER_ID", "").strip()
    if not re.fullmatch(r"\d+:[\w-]+", token) or not re.fullmatch(r"[1-9][0-9]*", owner):
        raise ValueError("Проверьте TELEGRAM_BOT_TOKEN и TELEGRAM_OWNER_ID")
    usd_rub = read_rate("USD_RUB")
    try:
        interval = int(os.getenv("POLL_SECONDS", "12"))
        if interval < 1:
            raise ValueError
    except ValueError:
        raise ValueError("POLL_SECONDS должен быть целым положительным числом") from None
    os.umask(0o077)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), cookie_jar=aiohttp.DummyCookieJar()) as session:
        api = Starvell(session, star_key) if star_key and "Starvell" not in invalid else None
        ggsel = GGsel(session, seller, key) if key and "GGsel" not in invalid else None
        tg = Telegram(session, token, int(owner))
        if check:
            failed = []
            for name, service in (("Starvell", api), ("GGsel", ggsel), ("Telegram", tg)):
                if name in invalid:
                    failed.append(f"{name}: {invalid[name]}")
                elif not service:
                    logging.info("%s: не настроен", name)
                else:
                    try:
                        if service is tg:
                            await tg.http.call("getMe")
                        else:
                            await service.check()
                        logging.info("%s: доступ подтверждён", name)
                    except (ApiError, ContractError) as exc:
                        failed.append(str(exc))
            if failed:
                raise ValueError(" · ".join(failed))
            return
        path = Path(os.getenv("STATE_FILE", "data/autocards.sqlite3"))
        with single_instance(path):
            store = Store(path)
            try:
                engine = Engine(api, tg, store, discover(), ggsel, usd_rub, read_rate("GGSEL_COST_RUB"))
                for name, reason in invalid.items():
                    engine.connections[name] = "не настроен · " + reason
                engine.fulfillment = Fulfillment(engine, configured(session))
                logging.info("Интервал опроса: %s с. Поставщики: %s",
                             interval, ", ".join(sorted(engine.fulfillment.providers)) or "нет подключённых")
                if store.unresolved():
                    logging.warning("Есть неподтверждённые операции. Откройте «Заказы» → «Неподтверждённые операции»")
                tasks = [asyncio.create_task(engine.run(interval)), asyncio.create_task(Admin(tg, engine).run()),
                         asyncio.create_task(monitor(engine)), asyncio.create_task(engine.pricer.run())]
                try:
                    await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                store.db.close()


def main():
    parser = argparse.ArgumentParser(description="Бот продавца Starvell и GGsel")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--check-starvell", action="store_true", help="проверить только Starvell Seller API без записи")
    checks.add_argument("--check", action="store_true", help="проверить авторизацию без отправки сообщений")
    checks.add_argument("--check-suppliers", action="store_true", help="проверить настроенные API поставщиков без покупки")
    checks.add_argument("--check-ggsel", action="store_true", help="проверить GGsel v1 и v2 без отправок и покупок")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(run(args.check, args.check_suppliers, args.check_ggsel, args.check_starvell))
    except KeyboardInterrupt:
        logging.info("Бот остановлен")
    except (ValueError, ApiError, ContractError, OSError) as exc:
        logging.error("%s", exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
