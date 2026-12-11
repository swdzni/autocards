from ...models import identifier
from .base import CatalogEntry, matches, FailedOrder, Receipt, Supplier, SupplierError, Unavailable, codes, total


class AppRoute(Supplier):
    name = "approute"
    parts = 2
    example = "service_id/denominationId"

    async def data(self, method, path, **kwargs):
        result = await self.request(method, ("" if self.base.endswith("/api/v1") else "/api/v1") + path, **kwargs)
        if result.get("statusCode") not in (0, 1, 2):
            raise SupplierError("AppRoute отклонил запрос")
        return result["data"]

    async def check(self):
        await self.data("GET", "/services", params={"limit": 1})

    async def search(self, query):
        services = (await self.data("GET", "/services"))["items"]
        entries = []
        for service in services:
            label = " · ".join(filter(None, (service.get("name"), service.get("countryCode"))))
            if str(service.get("type")).lower() == "voucher" and matches(label, query):
                entries.append(CatalogEntry(identifier(service["id"]), label, True))
        return entries

    async def variants(self, entry):
        service = await self.data("GET", "/services/" + identifier(entry.sku))
        if str(service["id"]) != entry.sku or str(service["type"]).lower() != "voucher":
            raise SupplierError("AppRoute вернул другую категорию")
        entries = []
        for row in service["items"]:
            if row.get("amountIsQuantity"):
                continue
            label = row.get("name") or row["id"]
            nominal = row.get("nominal")
            if nominal is not None:
                label += f" · номинал {nominal}"
            entries.append(CatalogEntry(f"{entry.sku}/{row['id']}", f"{entry.name} · {label}"))
        return entries

    async def quote(self, sku, quantity):
        service, item = self.validate(sku)
        product = await self.data("GET", f"/services/{service}")
        matches = [r for r in product["items"] if str(r["id"]) == item]
        if (str(product["id"]) != service or str(product["type"]).lower() != "voucher" or len(matches) != 1
                or any(f.get("required") for f in product.get("fields") or [])):
            raise Unavailable("ожидался ваучер без дополнительных полей")
        row = matches[0]
        stock = row.get("inStock", row.get("stock", row.get("available")))
        if (row.get("available") is False or row.get("amountIsQuantity")
                or quantity < (row.get("minQuantity") or 1) or quantity > (row.get("maxQuantity") or quantity)):
            raise Unavailable("ожидался доступный фиксированный номинал")
        available = (stock and quantity == 1) if type(stock) is bool else type(stock) is int and stock >= quantity
        if str(row["id"]) != item or row.get("currency") != "USD" or not available:
            raise Unavailable("номинал недоступен в USD")
        return total(row["price"], quantity)

    def receipt(self, remote, row, quantity, vouchers):
        status = row["status"].upper()
        if status == "IN_PROGRESS":
            return Receipt(remote)
        if status not in {"SUCCESS", "COMPLETED"}:
            raise FailedOrder("заказ AppRoute требует сверки")
        if not vouchers:
            return Receipt(remote)
        values = []
        for voucher in vouchers:
            pin = voucher["pin"]
            if not isinstance(pin, str) or not pin.strip():
                raise FailedOrder("AppRoute вернул пустой PIN")
            serial = voucher.get("serialNumber")
            values.append(f"{pin} (S/N {serial})" if serial else pin)
        return Receipt(remote, codes(values, quantity))

    async def purchase(self, sku, quantity, reference):
        _, item = self.validate(sku)
        row = await self.data("POST", "/orders", body={"ordersType": "shop", "referenceId": reference,
                              "orders": [{"denominationId": item, "quantity": quantity, "isLongOrder": False, "fields": []}]})
        return self.receipt(identifier(row["orderId"]) if row.get("orderId") else "ref:" + reference, row, quantity, (row.get("result") or {}).get("vouchers"))

    async def poll(self, remote, sku, quantity):
        by_reference = remote.startswith("ref:")
        params = {"referenceId": identifier(remote[4:])} if by_reference else {"orderId": identifier(remote)}
        async def read():
            items = (await self.data("GET", "/orders", params=params))["page"]["items"]
            if len(items) != 1:
                raise FailedOrder("не удалось найти единственный заказ AppRoute")
            item = items[0]
            key, expected = ("reference", remote[4:]) if by_reference else ("orderId", remote)
            if (str(item.get(key)) != expected or str(item.get("itemId")) != sku.split("/")[1]
                    or item.get("quantity") != quantity):
                raise FailedOrder("не совпадает заказ, позиция или количество AppRoute")
            return item
        row = await read()
        if row["status"].upper() in {"SUCCESS", "COMPLETED"}:
            params["unhide"] = "true"
            row = await read()
            if not row.get("vouchers"):
                raise FailedOrder("ваучеры отсутствуют")
        return self.receipt(remote, row, quantity, row.get("vouchers"))
