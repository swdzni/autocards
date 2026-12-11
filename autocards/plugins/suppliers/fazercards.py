from ...models import identifier
from .base import CatalogEntry, matches, FailedOrder, Receipt, Supplier, SupplierError, Unavailable, codes, total


class FazerCards(Supplier):
    name = "fazercards"
    parts = 2
    example = "category_id/card_id"

    async def data(self, method, path, **kwargs):
        result = await self.request(method, path, **kwargs)
        if result.get("ok") is not True:
            raise SupplierError("FazerCards отклонил запрос")
        return result

    async def check(self):
        await self.data("GET", "/giftcards", params={"limit": 1})

    async def search(self, query):
        params = {"limit": 200}
        entries, cursors = [], set()
        while True:
            page = await self.data("GET", "/giftcards", params=params)
            entries.extend(CatalogEntry(row["category_id"], row["name"], True) for row in page["items"]
                           if matches(row["name"], query))
            if not page["meta"]["has_more"]:
                return entries
            cursor = page["meta"]["next_cursor"]
            if not cursor or cursor in cursors:
                raise SupplierError("FazerCards повторил курсор каталога")
            cursors.add(cursor)
            params["cursor"] = cursor

    async def variants(self, entry):
        data = await self.data("GET", "/giftcards/cards", params={"category_id": entry.sku})
        if data["category_id"] != entry.sku:
            raise SupplierError("FazerCards вернул другую категорию")
        return [CatalogEntry(f"{entry.sku}/{row['card_id']}", f"{entry.name} · {row['name']}")
                for row in data["offers"] if row.get("card_id")]

    async def quote(self, sku, quantity):
        category, card = self.validate(sku)
        result = await self.data("GET", "/giftcards/cards", params={"category_id": category})
        offers = [o for o in result["offers"] if o["card_id"] == card]
        if result["category_id"] != category or len(offers) != 1:
            raise Unavailable("позиция отсутствует")
        row = offers[0]
        if not row["min_order_quantity"] <= quantity <= min(100, row["stock"], row["max_order_quantity"]):
            raise Unavailable("количество недоступно")
        return total(row["price_usd"], quantity)

    def receipt(self, row, quantity):
        remote = identifier(row["id"])
        if row["kind"] != "gift_card":
            raise FailedOrder("ожидалась подарочная карта")
        if row["status"] in ("pending", "processing", "queued"):
            return Receipt(remote)
        if row["status"] != "completed":
            raise FailedOrder("заказ FazerCards требует сверки")
        cards = row.get("cards") or (row.get("payload") or {}).get("cards")
        if isinstance(cards, list):
            cards = [c.get("code") if isinstance(c, dict) else c for c in cards]
        return Receipt(remote, codes(cards, quantity))

    async def purchase(self, sku, quantity, reference):
        category, card = self.validate(sku)
        result = await self.data("POST", "/giftcards/order", ref=reference,
                                 body={"category_id": category, "card_id": card, "quantity": quantity})
        return self.receipt(result["order"], quantity)

    async def poll(self, remote, sku, quantity):
        row = (await self.data("GET", "/orders/" + identifier(remote)))["order"]
        if row["id"] != remote:
            raise FailedOrder("не совпадает id заказа FazerCards")
        return self.receipt(row, quantity)
