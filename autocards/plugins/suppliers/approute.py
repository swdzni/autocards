from decimal import Decimal, InvalidOperation
import re

from ...models import identifier
from .base import CatalogEntry, matches, FailedOrder, Receipt, Supplier, SupplierError, Unavailable, codes, total


class AppRouteRejected(SupplierError):
    """AppRoute explicitly rejected creation, subject to an order history check."""


class AppRoute(Supplier):
    name = "approute"
    parts = 2
    example = "service_id/denominationId"

    def http_error(self, status, data):
        reasons = {
            3: "ошибка параметров", 4: "проверьте API-ключ", 5: "нет прав доступа",
            6: "не найдено", 7: "конфликт операции", 8: "слишком много запросов",
            9: "недостаточно товара в наличии", 10: "недостаточно средств на балансе",
            11: "ошибка внешнего сервиса", 12: "внутренняя ошибка",
            13: "превышен лимит суммы покупок API-ключа",
        }
        code = data.get("statusCode")
        if type(code) is not int:
            code = None
        parts = [f"AppRoute HTTP {status}"]
        if code in reasons:
            parts.extend([f"statusCode {code}", reasons[code]])
        # Free-form error messages may contain private data or request values.
        if code == 3 and isinstance(data.get("errors"), list):
            for error in data["errors"][:3]:
                field = error.get("field") if isinstance(error, dict) else None
                if isinstance(field, str) and re.fullmatch(r"[a-zA-Z0-9._\[\]-]{1,80}", field):
                    parts.append(f"поле {field}")
        trace = data.get("traceId")
        if isinstance(trace, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", trace):
            parts.append("traceId " + trace)
        error_type = AppRouteRejected if status == 422 and code in (3, 9, 10) else SupplierError
        return error_type(" · ".join(parts))

    async def data(self, method, path, **kwargs):
        result = await self.request(method, ("" if self.base.endswith("/api/v1") else "/api/v1") + path, **kwargs)
        success = (0,) if method == "GET" else (0, 1, 2)
        if type(result.get("statusCode")) is not int or result["statusCode"] not in success:
            raise self.http_error(200, result)
        if not isinstance(result.get("data"), dict):
            raise SupplierError("AppRoute не вернул данные")
        return result["data"]

    async def check(self):
        await self.data("GET", "/services", params={"limit": 1})
        await self.balance()

    async def balance(self):
        accounts = (await self.data("GET", "/accounts")).get("items")
        if not isinstance(accounts, list):
            raise SupplierError("AppRoute не вернул список счетов")
        usd = [item for item in accounts if isinstance(item, dict) and item.get("currency") == "USD"]
        if len(usd) == 1:
            try:
                available = Decimal(str(usd[0].get("available")))
                if available.is_finite():
                    return available
            except InvalidOperation:
                pass
        raise SupplierError("AppRoute не вернул доступный баланс USD")

    async def no_order(self, reference):
        # Never pass unhide here: that marks a voucher as received.
        data = await self.data("GET", "/orders", params={"referenceId": identifier(reference)})
        page = data.get("page") if isinstance(data, dict) else None
        return (isinstance(page, dict) and page.get("items") == []
                and not page.get("hasNext") and not data.get("hasNext")
                and not page.get("totalCount") and not data.get("totalCount"))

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
            values.append(pin.strip())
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
