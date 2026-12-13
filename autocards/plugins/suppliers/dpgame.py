from decimal import Decimal, InvalidOperation

from ...models import identifier
from .base import CatalogEntry, matches, FailedOrder, Receipt, Supplier, SupplierError, Unavailable, codes, total


class DPGame(Supplier):
    name = "dpgame"
    parts = 1
    example = "position_id"

    def validate(self, sku):
        parts = super().validate(sku)
        if not sku.isdigit() or str(int(sku)) != sku or int(sku) < 1:
            raise ValueError("DPGame: нужен числовой position_id")
        return parts

    async def data(self, method, path, **kwargs):
        result = await self.request(method, ("" if self.base.endswith("/api") else "/api") + path, **kwargs)
        if result.get("success") is not True:
            raise SupplierError("DPGame отклонил запрос")
        return result

    async def check(self):
        await self.data("GET", "/profile/me")

    async def balance(self):
        profile = await self.data("GET", "/profile/me")
        try:
            amount = Decimal(str(profile["user"]["balance"]))
            if amount.is_finite():
                return amount
        except (InvalidOperation, TypeError, KeyError):
            pass
        raise SupplierError("DPGame вернул некорректный баланс")

    async def search(self, query):
        found = {}
        offset = 0
        while True:
            data = await self.data("GET", "/store/catalog", params={"q": query, "offset": offset, "limit": 50})
            rows = data["positions"]
            for row in rows:
                if row.get("fulfillment_type", "auto") != "auto" or (row.get("denomination") or {}).get("open"):
                    continue
                region = (row.get("region") or {}).get("name_en")
                name = " · ".join(filter(None, ((row.get("category") or {}).get("name"), row["name"], region)))
                sku = identifier(row["id"])
                if matches(name, query):
                    found[sku] = CatalogEntry(sku, name)
            offset += len(rows)
            if not rows or offset >= data["total"]:
                return list(found.values())

    async def quote(self, sku, quantity):
        self.validate(sku)
        row = (await self.data("GET", "/store/positions/" + sku))["position"]
        stock = row.get("available_quantity")
        if stock is None:
            stock = row.get("products_available", 0)
        if (str(row["id"]) != sku or row.get("fulfillment_type", "auto") != "auto" or row.get("is_offline")
                or (row.get("denomination") or {}).get("open") or quantity > 999
                or (stock < quantity and (not row.get("always_in_stock") or row.get("available_quantity") is not None))):
            raise Unavailable("позиция недоступна для выдачи кодов")
        return total(row["price"], quantity)

    async def purchase(self, sku, quantity, reference):
        result = await self.data("POST", "/store/positions/purchase", body={"position_id": int(sku), "quantity": quantity})
        purchase = result.get("purchase") or {}
        if purchase.get("products"):
            if str(purchase["position"]["id"]) != sku or purchase["quantity"] != quantity:
                raise FailedOrder("поставщик вернул другую позицию")
            return Receipt(identifier(purchase["id"]), codes(purchase["products"], quantity))
        return Receipt(identifier(result.get("order_id"), "order_id"))

    async def poll(self, remote, sku, quantity):
        row = await self.data("GET", "/orders/" + identifier(remote))
        if str(row["order_id"]) != remote:
            raise FailedOrder("не совпадает order_id")
        if row["status"] in ("pending", "processing"):
            return Receipt(remote)
        if row["status"] != "completed" or len(row["items"]) != 1:
            raise FailedOrder("заказ DPGame требует сверки")
        item = row["items"][0]
        if str(item["position_id"]) != sku or item["status"] != "completed" or item["quantity"] != quantity:
            raise FailedOrder("несовпадение позиции DPGame")
        return Receipt(remote, codes(item["products"], quantity))
