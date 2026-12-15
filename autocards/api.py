import asyncio
from html import escape
import json
from decimal import Decimal, InvalidOperation
import logging
import time

import aiohttp

from .models import ContractError, identifier, instant, Order


class ApiError(RuntimeError):
    def __init__(self, service, method, status=None, reason=None):
        self.service = service
        self.method = method
        self.denied = status in (401, 403)
        hint = {401: "проверьте учётные данные", 403: "проверьте права доступа",
                429: "превышен лимит запросов"}.get(status, "проверьте соединение и доступность API")
        super().__init__(f"{service} {method}: {status or 'ошибка связи/ответа'} — {reason or hint}")
        self.status = status


def missing_session(result):
    if not isinstance(result, dict):
        return False
    return any(isinstance(item, dict) and item.get("code") == "SESSION_NOT_FOUND"
               for item in (result, result.get("data"), result.get("error")))


SESSION_HINT = "SESSION_NOT_FOUND — обновите STARVELL_SESSION в .env и перезапустите бота"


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
                if not 200 <= response.status < 300:
                    if self.name == "Telegram" and endpoint == "editMessageText" and response.status == 400:
                        # Telegram reports an already-applied edit as HTTP 400 on replay.
                        try:
                            detail = await response.json()
                            if "message is not modified" in str(detail.get("description", "")).lower():
                                return {"ok": True}
                        except (ValueError, aiohttp.ContentTypeError):
                            pass
                    reason = None
                    if self.name == "Starvell" and response.status in (401, 403):
                        try:
                            error = await response.json(content_type=None)
                        except ValueError:
                            error = None
                        if missing_session(error):
                            reason = SESSION_HINT
                        else:
                            reason = "проверьте STARVELL_SESSION и доступ к Starvell"
                    raise ApiError(self.name, endpoint, response.status, reason)
                body = await response.read()
                result = json.loads(body) if body else None
                if self.name == "Starvell" and missing_session(result):
                    raise ApiError(self.name, endpoint, 403, SESSION_HINT)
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
    def __init__(self, session, cookie):
        self.http = Http(session, "Starvell", "https://starvell.com/api",
                         {"Cookie": "session=" + cookie, "Origin": "https://starvell.com"})
        self.limits = {}

    async def paced(self, endpoint, payload):
        # Reserve a separate time slot for each request before the first await.
        slot = max(time.monotonic(), self.limits.get(endpoint, 0), self.http.cooldown)
        self.limits[endpoint] = slot + 1.05
        await asyncio.sleep(max(0, slot - time.monotonic()))
        return await self.http.call(endpoint, payload)

    async def profile(self):
        data = await self.http.call("/profiles/me")
        if not isinstance(data, dict) or data.get("isImitated"):
            raise ContractError("Ожидался профиль владельца сессии")
        user = data.get("user", data)
        if not isinstance(user, dict):
            raise ContractError("В профиле отсутствует объект user")
        return identifier(user.get("id")), identifier(user.get("publicId"), "publicId")

    async def check(self):
        seller, public = await self.profile()
        sales = rows(await self.http.call("/orders/list", {"filter": {"userType": "seller", "status": "CREATED"},
                                                          "limit": 1, "offset": 0}), "orders")
        reviews = rows(await self.http.call("/reviews/list", {"filter": {"recipientPublicId": public},
                                                              "pagination": {"limit": 1, "offset": 0}}), "reviews")
        if reviews:
            identifier(reviews[0].get("id"))
            instant(reviews[0].get("createdAt"))
        if sales:
            oid = identifier(sales[0].get("id"))
            order = Order.parse(await self.order(oid), seller)
            if order.id != oid:
                raise ContractError("Не совпадает ID заказа в списке и карточке")
            chats = {order.chat} if order.chat else (await self.chats(seller)).get(order.buyer_id, set())
            if len(chats) != 1:
                raise ContractError("Не удалось определить чат активного заказа")
            page = await self.paced("/messages/list-v2", {"chatId": next(iter(chats)), "limit": 1})
            rows(page, "items")
            if not isinstance(page.get("hasMoreBefore"), bool):
                raise ContractError("В истории сообщений отсутствует hasMoreBefore")
        return bool(sales)

    async def pages(self, endpoint, field, params, limit, max_offset=None, nested=False):
        offset = 0
        seen = set()
        while True:
            page = {"offset": offset, "limit": limit}
            payload = {**params, **({"pagination": page} if nested else page)}
            items = rows(await self.http.call(endpoint, payload), field)
            ids = {identifier(r.get("id")) for r in items}
            if items and not ids - seen:
                raise ContractError(f"{endpoint}: сервер повторил страницу")
            seen.update(ids)
            yield items
            if len(items) < limit:
                return
            offset += len(items)
            if max_offset is not None and offset > max_offset:
                logging.warning("%s: достигнут предел пагинации API", endpoint)
                return

    async def orders(self, **filters):
        result = []
        async for page in self.pages("/orders/list", "orders", {"filter": {"userType": "seller", **filters}}, 20):
            result.extend(page)
        return result

    async def listing_price(self, key):
        data = await self.http.call(f"/offers/{identifier(key)}")
        offer = data.get("offer", data)
        if str(offer.get("publicId")) != key:
            raise ContractError("Не совпадает объявление Starvell")
        try:
            price = Decimal(str(offer.get("price")))
            if price.is_finite() and price > 0:
                return price
        except InvalidOperation:
            pass
        raise ContractError("Starvell не вернул цену продавца")

    async def change_price(self, key, value):
        await self.paced(f"/offers/{identifier(key)}/partial-update", {"price": format(value, "f")})

    async def order(self, oid):
        result = await self.http.call("/orders/" + identifier(oid))
        if not isinstance(result, dict):
            raise ContractError("Ожидался объект заказа")
        return result

    async def chats(self, seller):
        result = {}
        async for page in self.pages("/chats/list-open-order", "chats", {"role": "SELLER"}, 50, 600):
            for chat in page:
                members = {identifier(p.get("id")) for p in chat.get("participants", [])}
                if len(members) == 2 and seller in members:
                    buyer = (members - {seller}).pop()
                    result.setdefault(buyer, set()).add(identifier(chat.get("id")))
        return result

    async def messages(self, chat, anchor, since):
        before = None
        found = {}
        cursors = set()
        while True:
            payload = {"chatId": chat, "limit": 50}
            if before:
                payload["beforeId"] = before
            page = await self.paced("/messages/list-v2", payload)
            items = rows(page, "items")
            reached = False
            for item in items:
                mid = identifier(item.get("id"))
                timestamp = instant(item.get("createdAt"))
                if mid == anchor or timestamp < since:
                    reached = True
                    break
                found[mid] = item
            if reached or not page["hasMoreBefore"]:
                break
            before = identifier(page.get("nextCursor"), "nextCursor")
            if before in cursors:
                raise ContractError("Повтор курсора истории сообщений")
            cursors.add(before)
        return sorted(reversed(found.values()), key=lambda x: instant(x["createdAt"]))

    async def send(self, chat, mid, content):
        await self.paced("/messages/send", {"chatId": chat, "replyToMessageId": mid, "content": content})

    async def review_reply(self, rid, content):
        await self.http.call("/review-responses/create", {"reviewId": rid, "content": content})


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
