import asyncio
from collections import defaultdict, deque
import re
from html import escape
import json
from decimal import Decimal, InvalidOperation
import time

import aiohttp

from .models import ContractError, identifier, instant, Order


class ApiError(RuntimeError):
    def __init__(self, service, method, status=None, reason=None):
        self.code = None
        self.service = service
        self.method = method
        self.denied = status in (401, 403)
        hint = {401: "проверьте учётные данные", 403: "проверьте права доступа",
                429: "превышен лимит запросов"}.get(status, "проверьте соединение и доступность API")
        super().__init__(f"{service} {method}: {status or 'ошибка связи/ответа'} — {reason or hint}")
        self.status = status


KEY_HINT = "INVALID_API_KEY — обновите STARVELL_API_KEY в .env и перезапустите бота"


class Http:
    def __init__(self, session, name, base, headers=None):
        self.session = session
        self.name = name
        self.base = base
        self.headers = headers or {}
        self.cooldown = 0.0

    async def call(self, endpoint, payload=None):
        await asyncio.sleep(max(0, self.cooldown - time.monotonic()))
        method = "POST" if payload is not None else "GET"
        try:
            async with self.session.request(method, self.base + endpoint, json=payload, headers=self.headers,
                                            allow_redirects=False) as response:
                if response.status == 429:
                    try:
                        delay = int(response.headers.get("Retry-After", "60"))
                    except ValueError:
                        delay = 60
                    self.cooldown = time.monotonic() + max(1, delay)
                if self.name == "Starvell":
                    body = await response.read()
                    try:
                        result = json.loads(body) if body else None
                    except ValueError:
                        if 200 <= response.status < 300:
                            raise
                        result = None
                    error = result.get("error") if isinstance(result, dict) else None
                    if response.status != 200 or error is not None:
                        error = error if isinstance(error, dict) else {}
                        code = str(error.get("code", ""))
                        if not re.fullmatch(r"[A-Z_0-9]{2,80}", code):
                            code = ""
                        delay = error.get("retryAfter")
                        if response.status == 429 and isinstance(delay, (float, int)) and 0 < delay < 86400:
                            self.cooldown = time.monotonic() + delay
                        reason = (KEY_HINT if response.status == 401 else code or None)
                        if code == "API_KEY_MISSING":
                            reason = "API_KEY_MISSING — Starvell не получил заголовок X-Api-Key"
                        if code == "ACCOUNT_IS_BANNED":
                            reason = "ACCOUNT_IS_BANNED — аккаунт Starvell заблокирован"
                        if code == "INTERNAL_ERROR" and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", str(error.get("errorId", ""))):
                            reason += " · " + str(error["errorId"])
                        exc = ApiError(self.name, endpoint, response.status, reason)
                        exc.code = code
                        if code in ("CHAT_READ_ONLY", "USER_BLACKLISTED", "MESSAGE_BUTTONS_NOT_ALLOWED"):
                            exc.denied = False
                        raise exc
                    return result
                if not 200 <= response.status < 300:
                    if self.name == "Telegram" and endpoint == "editMessageText" and response.status == 400:
                        # Telegram reports an already-applied edit as HTTP 400 on replay.
                        try:
                            detail = await response.json()
                            if "message is not modified" in str(detail.get("description", "")).lower():
                                return {"ok": True}
                        except (ValueError, aiohttp.ContentTypeError):
                            pass
                    raise ApiError(self.name, endpoint, response.status)
                body = await response.read()
                result = json.loads(body) if body else None
                if isinstance(result, dict) and (result.get("ok") is False or result.get("success") is False):
                    raise ApiError(self.name, endpoint)
                return result
        except (aiohttp.ClientError, TimeoutError, ValueError):
            # URLs in transport exceptions can contain the Telegram token.
            raise ApiError(self.name, endpoint) from None


def rows(response, field):
    if isinstance(response, dict):
        response = response.get(field, response.get("items"))
    if not isinstance(response, list) or not all(isinstance(item, dict) for item in response):
        raise ContractError(f"В ответе отсутствует список {field}")
    return response


class Starvell:
    """Seller API v1. Public IDs are scoped to the owner of the API key."""

    limits = {"/v1/orders/list": 60, "/v1/chats/list": 90, "/v1/messages/list": 60,
              "/v1/messages/send": 60, "/v1/offers/partial-update": 100,
              "/v1/reviews/list": 60, "/v1/review-responses/create": 30}

    def __init__(self, session, key):
        self.http = Http(session, "Starvell", "https://api-seller.starvell.com", {"X-Api-Key": key})
        self.windows = defaultdict(deque)

    async def paced(self, endpoint, payload):
        window = self.windows[endpoint]
        while True:
            now = time.monotonic()
            while window and now - window[0] >= 60:
                window.popleft()
            if len(window) < self.limits[endpoint] and self.http.cooldown <= now:
                window.append(now)
                break
            await asyncio.sleep(max(self.http.cooldown, window[0]+60 if len(window) >= self.limits[endpoint] else 0) - now)
        result = await self.http.call(endpoint, payload)
        if endpoint == "/v1/messages/send":
            if not isinstance(result, dict) or result.get("chatId") != payload["chatId"] or not result.get("id"):
                raise ApiError("Starvell", endpoint, reason="нет подтверждения отправки в нужный чат")
        return result

    async def profile(self):
        data = await self.http.call("/v1/me")
        if not isinstance(data, dict) or not data.get("username"):
            raise ContractError("Не удалось подтвердить профиль продавца Starvell")
        return identifier(data.get("publicId"), "publicId")

    async def check(self):
        seller = await self.profile()
        await self.payout_rate()
        sales = await anext(self.pages("/v1/orders/list", {"status": "CREATED"}, 1, 10000))
        await anext(self.pages("/v1/reviews/list", {}, 1, 600))
        chats = await anext(self.pages("/v1/chats/list", {}, 1, 1200))
        if sales and sales[0].get("buyer"):
            oid = identifier(sales[0].get("id"))
            order = Order.parse(await self.order(oid), seller)
            if order.id != oid:
                raise ContractError("Не совпадает ID заказа в списке и карточке")
        if chats:
            await self.message_page(identifier(chats[0].get("id")), 1)
        return bool(sales)

    async def pages(self, endpoint, params, limit, max_offset):
        offset = 0
        seen = set()
        while True:
            result = await self.paced(endpoint, {**params, "offset": offset, "limit": limit})
            if not isinstance(result, dict) or type(result.get("hasMore")) is not bool:
                raise ContractError(f"{endpoint}: отсутствует hasMore")
            items = rows(result, "data")
            ids = {identifier(r.get("id")) for r in items}
            if (items and not ids - seen) or (not items and result["hasMore"]):
                raise ContractError(f"{endpoint}: сервер не продвигает страницу")
            seen.update(ids)
            yield items
            if not result["hasMore"]:
                return
            offset += len(items)
            if offset > max_offset:
                raise ContractError(f"{endpoint}: достигнут предел пагинации API")

    async def orders(self, **filters):
        result = []
        async for page in self.pages("/v1/orders/list", filters, 200, 10000):
            result.extend(page)
        return result

    async def order(self, oid):
        result = await self.http.call("/v1/orders/" + identifier(oid))
        if not isinstance(result, dict) or result.get("id") != oid:
            raise ContractError("Не удалось подтвердить номер заказа Starvell")
        return result

    async def change_price(self, key, value):
        if not Decimal("0.001") <= value <= 200000:
            raise ContractError("Цена Starvell вне допустимого диапазона")
        response = await self.paced("/v1/offers/partial-update",
                                    {"offerId": identifier(key), "price": format(value, "f")})
        if response is not None:
            raise ContractError("Неожиданный ответ на изменение цены Starvell")

    async def payout_rate(self):
        data = await self.http.call("/v1/exchange-rates/usdt-rub-payout")
        try:
            rate = Decimal(str(data.get("course")))
            if rate.is_finite() and rate > 0:
                return rate
        except (AttributeError, InvalidOperation):
            pass
        raise ContractError("Starvell не вернул курс вывода USDT")

    async def chats(self, seller, buyers=None):
        result = {}
        async for page in self.pages("/v1/chats/list", {}, 50, 1200):
            for chat in page:
                participants = chat.get("participants") or []
                if len(participants) != 2 or any(p.get("isOperator") for p in participants):
                    continue
                members = {identifier(p.get("publicId")) for p in participants}
                if len(members) == 2 and seller in members:
                    buyer = (members - {seller}).pop()
                    result.setdefault(buyer, set()).add(identifier(chat.get("id")))
            if buyers and buyers <= result.keys():
                break
        return result

    async def message_page(self, chat, limit, before=None):
        payload = {"chatId": chat, "limit": limit}
        if before:
            payload["beforeId"] = before
        page = await self.paced("/v1/messages/list", payload)
        if not isinstance(page, dict) or type(page.get("hasMoreBefore")) is not bool:
            raise ContractError("В истории сообщений отсутствует hasMoreBefore")
        return rows(page, "data"), page["hasMoreBefore"]

    async def messages(self, chat, anchor, since):
        before = None
        found = {}
        cursors = set()
        while True:
            items, more = await self.message_page(chat, 50, before)
            for item in items:
                mid = identifier(item.get("id"))
                if mid == anchor or instant(item.get("createdAt")) < since:
                    more = False
                    break
                found[mid] = item
            if not more:
                break
            if not items:
                raise ContractError("Пустая страница истории сообщений")
            before = identifier(items[-1].get("id"))
            if before in cursors:
                raise ContractError("Повтор курсора истории сообщений")
            cursors.add(before)
        return sorted(reversed(found.values()), key=lambda x: instant(x["createdAt"]))

    async def send(self, chat, mid, content):
        if not content.strip() or len(content.encode("utf-16-le")) // 2 > 1000:
            raise ContractError("Сообщение Starvell должно содержать от 1 до 1000 символов")
        payload = {"chatId": chat, "content": content}
        if mid:
            payload["replyToMessageId"] = mid
        await self.paced("/v1/messages/send", payload)

    def review_pages(self):
        return self.pages("/v1/reviews/list", {}, 30, 600)

    async def review_for_order(self, oid):
        data = await self.http.call("/v1/reviews/by-order/" + identifier(oid))
        if not isinstance(data, dict) or data.get("orderId") != oid or type(data.get("isHidden")) is not bool:
            raise ContractError("Не удалось подтвердить отзыв Starvell")
        return data

    async def review_reply(self, rid, content):
        data = await self.paced("/v1/review-responses/create", {"reviewId": rid, "content": content})
        if not isinstance(data, dict) or data.get("reviewId") != rid or not data.get("id"):
            raise ContractError("Нет подтверждения ответа на отзыв Starvell")


class Telegram:
    def __init__(self, session, token, owner):
        self.http = Http(session, "Telegram", f"https://api.telegram.org/bot{token}/")
        self.owner = owner

    async def updates(self, offset):
        data = await self.http.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]})
        return data["result"]

    async def screen(self, text, buttons, message_id=None):
        text = text.encode("utf-16-le")[:8100].decode("utf-16-le", errors="ignore")
        header, sep, body = text.partition("\n")
        payload = {"chat_id": self.owner, "parse_mode": "HTML",
                   "text": f"<b>{escape(header)}</b>{sep}{escape(body)}",
                   "link_preview_options": {"is_disabled": True}, "reply_markup": {"inline_keyboard": buttons}}
        if message_id:
            await self.http.call("editMessageText", {**payload, "message_id": message_id})
            return message_id
        result = await self.http.call("sendMessage", payload)
        return result["result"]["message_id"]

    async def offer(self, text, buttons):
        payload = {"chat_id": self.owner, "text": text}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        result = await self.http.call("sendMessage", payload)
        return result["result"]["message_id"]

    async def edit_card(self, message_id, text, buttons=None):
        await self.http.call("editMessageText", {"chat_id": self.owner, "message_id": message_id,
                             "text": text, "reply_markup": {"inline_keyboard": buttons or []}})

    async def acknowledge(self, query_id, text):
        await self.http.call("answerCallbackQuery", {"callback_query_id": query_id, "text": text})

    async def send(self, text, buttons=None):
        payload = {"chat_id": self.owner, "text": text[:4096], "link_preview_options": {"is_disabled": True}}
        if buttons:
            payload["reply_markup"] = {"keyboard": [[{"text": b} for b in row] for row in buttons],
                                       "resize_keyboard": True}
        await self.http.call("sendMessage", payload)
