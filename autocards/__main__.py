import argparse
import asyncio
from contextlib import contextmanager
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
from .models import ContractError
from .fulfillment import Fulfillment
from .plugins.suppliers import configured
from .plugins.suppliers.base import SupplierError
from .plugins import discover
from .store import Store


@contextmanager
def single_instance(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Для этого файла состояния уже запущен бот") from None
        yield


async def run(check, check_suppliers=False):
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
    keys = ("STARVELL_SESSION", "TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_ID")
    missing = [k for k in keys if not os.getenv(k)]
    if missing:
        raise ValueError("Заполните в .env: " + ", ".join(missing))
    cookie, token, owner = (os.environ[k].strip() for k in keys)
    cookie = cookie.removeprefix("session=")
    if not re.fullmatch(r"[!-~]+", cookie) or any(c in cookie for c in ';"\\,'):
        raise ValueError("STARVELL_SESSION должен содержать только значение cookie session")
    if not re.fullmatch(r"\d+:[\w-]+", token) or not re.fullmatch(r"[1-9][0-9]*", owner):
        raise ValueError("Проверьте TELEGRAM_BOT_TOKEN и числовой TELEGRAM_OWNER_ID")
    try:
        interval = int(os.getenv("POLL_SECONDS", "12"))
        if interval < 1:
            raise ValueError
    except ValueError:
        raise ValueError("POLL_SECONDS должен быть целым положительным числом") from None
    os.umask(0o077)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40), cookie_jar=aiohttp.DummyCookieJar()) as session:
        api = Starvell(session, cookie)
        tg = Telegram(session, token, int(owner))
        if check:
            has_order = await api.check()
            await tg.http.call("getMe")
            logging.info("Доступ к Starvell и Telegram подтверждён. %s",
                         "Карточка заказа и чат проверены." if has_order else "Активных заказов для проверки чата нет.")
            return
        path = Path(os.getenv("STATE_FILE", "data/autocards.sqlite3"))
        with single_instance(path):
            store = Store(path)
            try:
                engine = Engine(api, tg, store, discover())
                engine.fulfillment = Fulfillment(engine, configured(session))
                logging.info("Запуск опроса Starvell и Telegram. Интервал Starvell: %s с. Поставщики: %s",
                             interval, ", ".join(sorted(engine.fulfillment.providers)) or "нет подключённых")
                if store.unresolved():
                    logging.warning("Есть неподтверждённые операции. Откройте «Проверить отправки»")
                await asyncio.gather(engine.run(interval), Admin(tg, engine).run())
            finally:
                store.db.close()


def main():
    parser = argparse.ArgumentParser(description="Бот продавца Starvell")
    parser.add_argument("--check", action="store_true", help="проверить авторизацию без отправки сообщений")
    parser.add_argument("--check-suppliers", action="store_true", help="проверить настроенные API поставщиков без покупки")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(run(args.check, args.check_suppliers))
    except KeyboardInterrupt:
        logging.info("Бот остановлен")
    except (ValueError, ApiError, ContractError, OSError) as exc:
        logging.error("%s", exc)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
