"""Common contract for fixed-denomination code products. Prices are totals in USD."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
import json
import re
from urllib.parse import urlsplit

import aiohttp

from ...models import ContractError, identifier


class SupplierError(RuntimeError):
    pass


class Unavailable(SupplierError):
    pass


class FailedOrder(SupplierError):
    """Terminal or partially completed supplier order; requires operator review."""


def total(unit, quantity):
    price = Decimal(str(unit))
    if not price.is_finite() or price <= 0:
        raise Unavailable("некорректная цена")
    return price * quantity


@dataclass(frozen=True)
class CatalogEntry:
    sku: str
    name: str
    category: bool = False


def matches(text, query):
    """Match numbers as whole numbers so a filter of 50 excludes 150 and 500."""
    text = text.casefold()
    return all(re.search(r"(?<![0-9])" + word + r"(?![0-9])", text) if word.isdigit()
               else word in text for word in re.findall(r"[0-9]+|[^\W\d_]+", query.casefold()))


@dataclass(frozen=True)
class Receipt:
    remote: str
    codes: tuple[str, ...] = ()


def codes(values, quantity):
    if (not isinstance(values, list) or len(values) != quantity or
            not all(isinstance(v, str) and v.strip() and "****" not in v for v in values)
            or len(set(values)) != quantity):
        raise FailedOrder("требуется проверка комплекта кодов")
    return tuple(values)


class Supplier(ABC):
    name: str
    parts: int
    example: str

    def __init__(self, session, url, key):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError(f"{self.name}: нужен базовый HTTPS URL")
        self.base = url.rstrip("/")
        self.session = session
        self.key = key

    def validate(self, sku):
        parts = sku.split("/")
        if len(parts) != self.parts:
            raise ValueError("Формат позиции: " + self.example)
        for part in parts:
            identifier(part, "SKU")
        return parts

    def http_error(self, status, data):
        return SupplierError(f"{self.name}: HTTP {status}")

    async def request(self, method, path, *, params=None, body=None, ref=None):
        headers = {"X-API-Key": self.key}
        if ref:
            headers["Idempotency-Key"] = ref
        try:
            async with self.session.request(method, self.base + path, params=params, json=body,
                                            headers=headers, allow_redirects=False) as response:
                if not 200 <= response.status < 300:
                    try:
                        data = await response.json(content_type=None)
                    except (ValueError, RecursionError):
                        data = None
                    raise self.http_error(response.status, data if isinstance(data, dict) else {})
                result = json.loads(await response.read(), parse_float=Decimal)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise SupplierError(f"{self.name}: ошибка связи или формата ответа") from None
        if not isinstance(result, dict):
            raise ContractError("Ожидался объект поставщика")
        return result

    @abstractmethod
    async def search(self, query): ...

    @abstractmethod
    async def quote(self, sku, quantity): ...

    @abstractmethod
    async def purchase(self, sku, quantity, reference): ...

    @abstractmethod
    async def poll(self, remote, sku, quantity): ...
