"""GGsel Seller API. V1 invoices and V2 buyer chats use different credentials."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
import hashlib
import json
import logging
import re
import time
from zoneinfo import ZoneInfo

import aiohttp

from .api import ApiError, rows
from .models import ContractError, Order
from .ggsel_pricing import amount


def number(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(value)):
        raise ContractError("GGsel вернул некорректный идентификатор")
    return str(value)


def timestamp(value):
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=ZoneInfo("Europe/Moscow"))
        return date.timestamp()
    except (ValueError, TypeError):
        raise ContractError("GGsel вернул некорректную дату") from None


def variant_key(offer, pairs):
    return offer + "".join(f":{key}={value}" for key, value in sorted(pairs))


def selected_variants(key, options):
    """Resolve the exact saved combination against the current seller catalog."""
    pairs = [tuple(pair.split("=")) for pair in key.split(":")[2:]]
    selected = []
    for option in options:
        oid = number(option.get("id"))
        ids = [vid for option_id, vid in pairs if option_id == oid]
        if not ids and option.get("is_required", True):
            return None
        if len(ids) != len(set(ids)) or (len(ids) > 1 and option.get("type") != "check_box"):
            return None
        active = {number(v.get("id")): v for v in option["variants"] if v.get("status") == "active"}
        if not set(ids) <= active.keys():
            return None
        selected.extend(active[vid] for vid in ids)
    return selected if len(selected) == len(pairs) else None


def sale_rate(product):
    """Approximate RUB per USD from two prices of the same sale."""
    if not isinstance(product, dict):
        return None
    try:
        rub = Decimal(str(product.get("price_rub")))
        usd = Decimal(str(product.get("price_usd")))
        if not (rub.is_finite() and usd.is_finite() and rub > 0 and usd > 0):
            return None
        rate = rub / usd
        return rate if rate.is_finite() and rate > 0 else None
    except DecimalException:
        return None


def parse_order(content, invoice, seller):
    if number(content.get("owner")) != seller or number(content.get("content_id")) != invoice:
        raise ContractError("GGsel: не совпадает продавец или номер заказа")
    state = str(content.get("invoice_state"))
    statuses = {"1": "PRE_CREATED", "2": "FAILED", "3": "CREATED", "4": "COMPLETED", "5": "REFUND"}
    if state not in statuses:
        raise ContractError("GGsel: неизвестное состояние счёта")
    paid = timestamp(content["date_pay"]) if content.get("date_pay") else None
    if state == "3" and not paid:
        raise ContractError("GGsel: у оплаченного счёта нет даты оплаты")
    product_id = content.get("item_id")
    offer = "ggsel:" + number(product_id) if product_id is not None or state == "3" else None
    pairs = []
    for option in content.get("options") or []:
        if option.get("user_data_id") not in (0, "0", None, ""):
            pairs.append((number(option.get("id")), number(option["user_data_id"])))
    if offer:
        offer = variant_key(offer, pairs)
    currency = str(content.get("currency_type") or "").upper()
    gross = net = None
    if re.fullmatch("[A-Z]{3,8}", currency):
        gross = amount(content.get("amount"))
        net = amount(content.get("profit"))
    count = str(content.get("cnt_goods", ""))
    quantity = int(Decimal(count)) if re.fullmatch(r"[1-9][0-9]{0,8}(?:\.0+)?", count) else None
    code = content.get("unique_code_state") or {}
    available = not any(code.get(key) for key in ("date_delivery", "date_confirmed", "date_refuted"))
    buyer = content.get("buyer_info") or {}
    email = str(buyer.get("email") or "").strip().casefold()
    identity = hashlib.sha256(email.encode()).hexdigest() if email else invoice
    name = email[:1] + "***@" + email.split("@")[-1] if "@" in email else "покупатель №" + invoice
    return Order("ggsel:" + invoice, invoice, "ggsel:" + identity, name, "—",
                 content.get("name") or offer or "—", offer, None, paid or timestamp(content.get("purchase_date")),
                 statuses[state], None, paid, None, quantity, available, currency, net, gross)


def price_validation_error(body):
    """Expose validation messages for price requests without logging raw responses."""
    fallback = "GGsel отклонил параметры цены, подробностей нет"
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError):
        return fallback
    if not isinstance(data, dict):
        return fallback
    messages = []

    def collect(value, field="", depth=0):
        if depth > 4 or len(messages) >= 4:
            return
        if isinstance(value, list):
            for entry in value[:4]:
                collect(entry, field, depth+1)
        elif isinstance(value, dict):
            for key, entry in value.items():
                if key in ("message", "detail", "description", "error", "errors", "code", "field"):
                    collect(entry, field, depth+1)
                elif re.fullmatch(r"(?:price|currency|variants|category_id|offer|base|value|discount_type|impact_type)(?:[.\[\]\d_a-z]*)", key):
                    collect(entry, key, depth+1)
        elif isinstance(value, (str, int)):
            text = " ".join(str(value).split())
            text = re.sub(r"(?i)(?:bearer|token|key|authorization|password)\s*[:= ]\s*\S+|https?://\S+|\S+@\S+|[a-zA-Z0-9_-]{24,}", "…", text)
            if text:
                messages.append((field + " · " if field else "") + text[:160])

    collect(data)
    return " / ".join(dict.fromkeys(messages))[:360] or fallback


class GGsel:
    base = "https://seller.ggsel.com/api_sellers"

    def __init__(self, session, seller, key):
        self.session = session
        self.seller = number(seller)
        self.key = key
        self.token = None
        self.login_lock = asyncio.Lock()
        self.next_request = 0
        self.rate_lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(3)

    async def request(self, path, *, params=None, body=None, message_key=None, method=None):
        for attempt in range(2):
            try:
                async with self.slots:
                    return await self._request(path, params, body, message_key, method)
            except ApiError as exc:
                if body is not None or attempt or exc.status not in (None, 408, 500, 502, 503, 504):
                    raise
                logging.warning("%s · повтор GET через 1 с", exc)
                await asyncio.sleep(1)

    async def _request(self, path, params, body, message_key, method):
        headers = {"locale": "ru", "Accept": "application/json"}
        if path.startswith("/v2/"):
            headers["Authorization"] = self.key
        if message_key:
            headers["Idempotency-Key"] = message_key
        async with self.rate_lock:
            while self.next_request > time.monotonic():
                await asyncio.sleep(self.next_request - time.monotonic())
            self.next_request = time.monotonic() + 0.04
        try:
            async with self.session.request(method or ("POST" if body is not None else "GET"), self.base + path,
                                            params=params, json=body, headers=headers, allow_redirects=False) as response:
                if response.status == 429:
                    delay = response.headers.get("Retry-After", "")
                    self.next_request = max(self.next_request, time.monotonic() + (int(delay) if delay.isdigit() else 60))
                if not 200 <= response.status < 300:
                    reason = None
                    if response.status == 422 and body is not None and path.startswith("/v2/offers/"):
                        reason = price_validation_error(await response.read()).replace(self.key, "…")
                    raise ApiError("GGsel", path, response.status, reason)
                data = json.loads(await response.read(), parse_float=Decimal)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            detail = "некорректный JSON" if isinstance(exc, ValueError) else type(exc).__name__
            raise ApiError("GGsel", path, reason=detail) from None
        if isinstance(data, dict) and data.get("errors") and path == "/api/apilogin":
            raise ApiError("GGsel", path, 401)
        if not isinstance(data, dict) or data.get("errors"):
            raise ApiError("GGsel", path, reason="API вернул ошибку или неожиданный формат")
        return data

    async def login(self):
        async with self.login_lock:
            if self.token:
                return self.token
            now = str(int(time.time()))
            signature = hashlib.sha256((self.key + now).encode()).hexdigest()
            data = await self.request("/api/apilogin", body={"seller_id": int(self.seller), "timestamp": now, "sign": signature})
            if (str(data.get("retval")) != "0" or not data.get("token")
                    or number(data.get("seller_id", self.seller)) != self.seller):
                raise ApiError("GGsel", "apilogin", 401)
            self.token = data["token"]
            return self.token

    async def v1(self, endpoint, **params):
        for attempt in range(2):
            token = await self.login()
            try:
                data = await self.request("/api/" + endpoint, params={**params, "token": token})
                if str(data.get("retval")) == "0":
                    return data
                if attempt:
                    if endpoint == "seller-last-sales":
                        raise ApiError("GGsel", endpoint, 403, "запрос продаж отклонён после обновления токена")
                    raise ApiError("GGsel", endpoint, reason="запрос отклонён, проверьте доступ API v1")
            except ApiError as exc:
                if attempt or exc.status not in (401, 403):
                    raise
            if token == self.token:
                self.token = None

    async def sales(self, top=100, *, since=None):
        data = await self.v1("seller-last-sales", seller_id=self.seller, group="false", top=top)
        invoices = {}
        for sale in rows(data, "sales"):
            invoice = number(sale.get("invoice_id"))
            if since and sale.get("date") and timestamp(sale["date"]) < since:
                # Keep the head as the starting cursor even when every sale predates startup.
                invoices.setdefault(invoice, (None, None))
                continue
            product = sale.get("product") or {}
            previous_id, rate = invoices.get(invoice, (None, None))
            product_id = number(product["id"]) if product.get("id") else previous_id
            invoices[invoice] = (product_id, rate or sale_rate(product))
        return invoices

    async def order(self, oid):
        invoice = number(oid.removeprefix("ggsel:"))
        data = await self.v1("purchase/info/" + invoice)
        content = data.get("content")
        if not isinstance(content, dict):
            raise ContractError("GGsel: нет данных счёта")
        return parse_order(content, invoice, self.seller)

    async def offer(self, key):
        product = number(key.split(":")[1])
        data = (await self.request("/v2/offers/" + product)).get("data")
        if not isinstance(data, dict) or number(data.get("id")) != product:
            raise ContractError("GGsel: товар не соответствует объявлению")
        return data

    async def options(self, key):
        product = number(key.split(":")[1])
        data = await self.request(f"/v2/offers/{product}/options")
        if data.get("pagination", {}).get("has_next_page"):
            raise ContractError("GGsel: список опций неполный, проверьте объявление")
        options = []
        for option in rows(data, "data"):
            if option.get("status") != "active" or option.get("type") in ("text", "multiline_text"):
                continue
            if not isinstance(option.get("variants"), list):
                raise ContractError("GGsel: нет списка вариантов параметра")
            options.append(option)
        return options

    async def change_base(self, product, value, currency):
        if currency not in ("RUB", "USD"):
            raise ContractError("Неизвестная валюта объявления GGsel")
        price = int(value) if value == int(value) else float(value)
        await self.request(f"/v2/offers/{number(product)}", method="PATCH",
                           body={"price": price, "currency": currency})

    async def change_variants(self, product, option, variants):
        await self.request(f"/v2/offers/{number(product)}/options/{number(option)}/variants",
                           body={"variants": variants})

    async def valid_variant(self, key):
        return selected_variants(key, await self.options(key)) is not None

    async def chat_updates(self, since, products=None):
        # GGsel recommends a five-second overlap to catch concurrent writes.
        start = datetime.fromtimestamp(max(0, since - 5), timezone.utc).isoformat(timespec="microseconds")
        params = {"limit": 100, "filter[last_message_at_from]": start}
        if products:
            params["filter[offer_ids]"] = ",".join(sorted(products))
        while True:
            page = await self.request("/v2/chats", params=params)
            batch = rows(page, "data")
            pagination = page.get("pagination") or {}
            cursor = pagination.get("next_filter") or {}
            latest = cursor.get("last_message_at_from")
            yield batch, timestamp(latest) if latest else None
            if not pagination.get("has_next_page"):
                return
            after = number(cursor.get("after_id"))
            if not batch or not latest or (latest, after) == (params["filter[last_message_at_from]"], params.get("filter[after_id]")):
                raise ContractError("GGsel: некорректный курсор списка чатов")
            params = {**params, "filter[last_message_at_from]": latest, "filter[after_id]": after}

    async def chat(self, order):
        page = await self.request("/v2/chats", params={"filter[order_ids]": order.short, "limit": 2})
        chats = rows(page, "data")
        if not chats:
            return None
        if len(chats) != 1 or page.get("pagination", {}).get("has_next_page"):
            raise ContractError("GGsel: несколько чатов у заказа")
        chat = chats[0]
        if (number(chat.get("order_id")) != order.short or
                number((chat.get("offer") or {}).get("id")) != order.offer.split(":")[1]):
            raise ContractError("GGsel: чат относится к другому заказу или товару")
        email = str((chat.get("buyer") or {}).get("email") or "").strip().casefold()
        if email and order.buyer_id != "ggsel:" + order.short:
            if "ggsel:" + hashlib.sha256(email.encode()).hexdigest() != order.buyer_id:
                raise ContractError("GGsel: покупатель в чате и заказе различается")
        return number(chat.get("id"))

    async def messages(self, chat, anchor, since):
        params = {"limit": 100}
        if anchor:
            params["after_id"] = number(anchor)
        seen = {}
        while True:
            page = await self.request(f"/v2/chats/{number(chat)}/messages", params=params)
            batch = rows(page, "data")
            reached = False
            for message in batch:
                mid = number(message.get("id"))
                if not message.get("created_at"):
                    continue
                if timestamp(message["created_at"]) < since:
                    reached = True
                elif not anchor or int(mid) > int(anchor):
                    seen[mid] = message
            direction = "has_newer_messages" if anchor else "has_older_messages"
            if not page["pagination"][direction] or (reached and not anchor):
                break
            key = "after_id" if anchor else "before_id"
            if not batch:
                raise ContractError("GGsel: пустая страница переписки")
            cursor = number(batch[-1 if anchor else 0]["id"])
            if key in params and (int(cursor) - int(params[key])) * (1 if anchor else -1) <= 0:
                raise ContractError("GGsel: повтор курсора переписки")
            params[key] = cursor
        return [seen[mid] for mid in sorted(seen, key=int)]

    async def send(self, chat, reference, text):
        key = hashlib.sha256(reference.encode()).hexdigest()
        result = await self.request(f"/v2/chats/{number(chat)}/messages", body={"text": text}, message_key=key)
        message = result.get("data") or {}
        if message.get("author") != "seller" or not message.get("id") or message.get("text") != text:
            raise ApiError("GGsel", "отправка сообщения", reason="нет подтверждения отправки")

    async def check_access(self):
        invoices = await self.sales(1)
        rows(await self.request("/v2/chats", params={"limit": 1}), "data")
        return invoices

    async def check(self):
        invoices = await self.check_access()
        if invoices:
            order = await self.order("ggsel:" + next(iter(invoices)))
            if not order.offer:
                return True
            chat = await self.chat(order)
            if chat:
                await self.request(f"/v2/chats/{chat}/messages", params={"limit": 1})
            await self.offer(order.offer)
            await self.options(order.offer)
        return bool(invoices)
