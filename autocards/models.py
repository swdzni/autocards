from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re
from string import Formatter
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


class ContractError(ValueError):
    """Unexpected marketplace response. Never include a raw response in this error."""


def identifier(value, field="id"):
    if type(value) not in (str, int) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", str(value)):
        raise ContractError(f"Отсутствует или некорректно поле {field}")
    return str(value)


def instant(value):
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError
        return dt.timestamp()
    except (ValueError, TypeError):
        raise ContractError("Ожидалась дата ISO 8601 с часовым поясом") from None


def offer_id(url):
    parsed = urlsplit(url.strip())
    if parsed.scheme == "https" and parsed.netloc in ("ggsel.net", "ggsel.com", "www.ggsel.net", "www.ggsel.com"):
        product = re.fullmatch(r"/(?:(?:en|ru)/)?catalog/product/(?:[^/]+-)?([1-9][0-9]*)/?", parsed.path)
        if product:
            return "ggsel:" + product[1]
    match = re.fullmatch(r"/offers/([A-Za-z0-9_-]{1,128})/?", parsed.path)
    if parsed.scheme != "https" or parsed.netloc != "starvell.com" or not match:
        raise ValueError("Пришлите ссылку https://starvell.com/offers/ID или https://ggsel.net/catalog/product/название-ID")
    return match[1]


def marketplace(key):
    return "GGsel" if key.startswith("ggsel:") else "Starvell"


def validate_template(value, limit):
    if not value.strip() or len(value) > limit:
        raise ValueError(f"Введите текст длиной от 1 до {limit} символов.")
    for _, field, spec, conversion in Formatter().parse(value):
        if field is not None and (field not in Order.fields or spec or conversion):
            raise ValueError("Доступные подстановки: " + ", ".join(Order.fields))


@dataclass(frozen=True)
class Order:
    id: str
    short: str
    buyer_id: str
    buyer: str
    group: str
    product: str
    offer: str | None
    proceeds: int | None
    created: float
    status: str
    chat: str | None
    paid: float | None
    ended: float | None

    quantity: int | None = None
    fulfillable: bool = True
    currency: str = "RUB"
    credited: Decimal | None = None
    gross: Decimal | None = None
    estimated_usd: Decimal | None = None

    def payment_summary(self):
        if self.platform != "GGsel":
            return "К получению до вывода: " + self.values()["proceeds"]
        lines = []
        unit = "₽" if self.currency == "RUB" else self.currency
        if self.gross is not None:
            lines.append(f"Оплата {self.gross:.2f} {unit}".replace(".", ","))
            if self.credited is not None and self.credited <= self.gross:
                lines.append(f"Удержано {self.gross - self.credited:.2f} {unit}".replace(".", ","))
        result = " · ".join(lines)
        result += ("\n" if lines else "") + "После комиссий: " + self.values()["proceeds"]
        if self.estimated_usd is not None:
            result += f" ≈ ${self.estimated_usd:.2f}"
        return result

    @property
    def platform(self):
        return marketplace(self.id)

    @property
    def revenue(self):
        if self.credited is not None:
            return self.credited
        return Decimal(self.proceeds) / 100 if self.proceeds is not None else None

    fields = ("date", "product", "group", "buyer", "order", "proceeds")

    @classmethod
    def parse(cls, raw, seller):
        if identifier(raw.get("sellerId"), "sellerId") != seller:
            raise ContractError("Заказ принадлежит другому продавцу")
        status = raw.get("status")
        if status not in {"CREATED", "COMPLETED", "REFUND", "PRE_CREATED", "FAILED"}:
            raise ContractError("Неизвестный статус заказа")
        buyer_id = identifier(raw.get("buyerId"), "buyerId")
        buyer = raw.get("buyer") or raw.get("user") or {}
        if str(buyer.get("id")) != buyer_id:
            buyer = {}
        details = raw.get("offerDetails") or {}
        game = (details.get("game") or {}).get("name")
        category = (details.get("category") or {}).get("name")
        title = ((details.get("descriptions") or {}).get("rus") or {}).get("briefDescription")
        amount = raw.get("basePrice")
        # Starvell displays basePrice to the seller in kopecks, including quantity.
        if amount is not None and not re.fullmatch(r"[0-9]+", str(amount)):
            raise ContractError("Неожиданный формат basePrice")
        oid = identifier(raw.get("id"))
        chat = raw.get("chatId") or (raw.get("chat") or {}).get("id")
        end = raw.get("refundedAt") or raw.get("completedAt")
        if not end and status in {"COMPLETED", "REFUND", "FAILED"}:
            end = raw.get("updatedAt")
        return cls(oid, str(raw.get("shortId") or oid), buyer_id, buyer.get("username") or buyer_id,
                   " / ".join(filter(None, (game, category))) or "—",
                   title or (details.get("subCategory") or {}).get("name") or category or "—",
                   identifier(raw["offerPublicId"]) if raw.get("offerPublicId") else None,
                   int(amount) if amount is not None else None, instant(raw.get("createdAt")), status,
                   identifier(chat) if chat else None, instant(raw["paidAt"]) if raw.get("paidAt") else None,
                   instant(end) if end else None,
                   raw.get("quantity") if type(raw.get("quantity")) is int and raw["quantity"] > 0 else None,
                   not (raw.get("sellerCompletedAt") or raw.get("isSellerCompleted") or raw.get("dispute")
                        or raw.get("refundRequest") or raw.get("deliveredGoods")
                        or details.get("instantDelivery") or details.get("deliveredGoods")))

    def values(self):
        amount = self.revenue
        unit = "₽" if self.currency == "RUB" else self.currency
        value = format(amount, ".2f" if self.currency == "RUB" else "f").replace(".", ",") if amount is not None else None
        return dict(date=datetime.fromtimestamp(self.created, ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y"),
                    product=self.product, group=self.group, buyer=self.buyer, order=self.short,
                    proceeds=f"{value} {unit}" if value else "нет данных")

    def render(self, template, limit):
        result = template.format_map(self.values())
        if len(result.encode("utf-16-le")) // 2 > limit:
            raise ValueError(f"Текст с подстановками превышает {limit} символов")
        return result
