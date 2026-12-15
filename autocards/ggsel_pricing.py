"""Read-only estimates for a single GGsel offer and its selected variants."""
from dataclasses import dataclass
from decimal import Decimal, DecimalException, ROUND_HALF_UP, ROUND_CEILING


def amount(value):
    try:
        result = Decimal(str(value))
        if result.is_finite() and 0 <= result <= Decimal("1e15"):
            return result
    except DecimalException:
        pass
    return None


def money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def display(value):
    return f"{money(value):.2f}".replace(".", ",")


def modifier(variant):
    value = amount(variant.get("price"))
    if value == 0:
        return Decimal(0)
    if value is None or variant.get("discount_type") not in ("fixed", "percent"):
        return None
    if variant.get("impact_type") == "increase":
        return value
    if variant.get("impact_type") == "decrease":
        return -value
    return None


def variant_label(variant, currency):
    value = modifier(variant)
    if value is None:
        return "цена неизвестна"
    if not value:
        return "без доплаты"
    unit = "%" if variant.get("discount_type") == "percent" else currency
    return ("+" if value > 0 else "−") + display(abs(value)) + " " + unit


def fee_percentages(category):
    category_fee = amount(category.get("fee"))
    payment_fee = amount(category.get("payment_fee"))
    if category_fee is None or payment_fee is None:
        return None
    # GGsel describes the two rates as decimal percentages. Use one scale
    # for the entire pair, including a zero rate or a sub-percent component.
    if max(category_fee, payment_fee) < 1:
        category_fee *= 100
        payment_fee *= 100
    if category_fee + payment_fee >= 100:
        return None
    return category_fee, payment_fee


@dataclass(frozen=True)
class ListingPrice:
    currency: str
    base: Decimal | None
    total: Decimal | None
    fees: tuple[Decimal, Decimal] | None

    @classmethod
    def calculate(cls, offer, variants):
        code = str(offer.get("currency") or "").upper()
        base = amount(offer.get("price"))
        fees = fee_percentages(offer.get("category") or {})
        unit = "₽" if code == "RUB" else code
        if not base or not unit:
            return cls(unit, None, None, fees)
        total = base
        for variant in variants:
            delta = modifier(variant)
            if delta is None:
                return cls(unit, base, None, fees)
            if variant.get("discount_type") == "percent":
                delta = base * delta / 100
            total += delta
        if total <= 0 or total > Decimal("1e15"):
            return cls(unit, base, None, fees)
        return cls(unit, base, money(total), fees)

    @property
    def net(self):
        if self.total is None or self.fees is None:
            return None
        return money(self.total * (100 - sum(self.fees)) / 100)

    def comparison(self, cost_usd, rate, source, factor=Decimal(1)):
        """One unit, using the same category fees and selected modifiers as the offer."""
        if self.net is None or self.currency not in ("₽", "USD"):
            return "Для расчёта прибыли не хватает данных GGsel."
        cost = cost_usd
        if self.currency == "₽":
            if not rate:
                return "Для расчёта прибыли нужен курс USD/RUB."
            cost *= rate
        net = self.net / factor
        profit = net - cost
        threshold = (cost * factor * 100 / (100 - sum(self.fees))).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        lines = [f"Закупка ${cost_usd:f}"]
        if self.currency == "₽":
            lines[0] += f" ≈ {display(cost)} ₽ · {source} {display(rate)} ₽/$"
        lines.append(f"Прибыль ≈ {display(profit)} {self.currency}")
        if self.net:
            lines[-1] += f" · маржа {profit / net:.1%}"
        lines.append(f"Цена безубыточности ≈ {display(threshold)} {self.currency}")
        return "\n".join(lines)

    def summary(self):
        lines = []
        if self.base is not None:
            lines.append(f"Базовая цена · {display(self.base)} {self.currency}")
        if self.total is not None:
            lines.append(f"Цена с параметрами · {display(self.total)} {self.currency}")
        else:
            lines.append("Цена с параметрами недоступна")
        if self.fees is not None:
            category, payment = self.fees
            lines.append(f"Категория {display(category)}% + оплата {display(payment)}% = {display(sum(self.fees))}%")
        else:
            lines.append("Ставки комиссий GGsel недоступны")
        if self.net is not None:
            lines.append(f"Комиссии ≈ {display(self.total - self.net)} {self.currency}")
            lines.append(f"После комиссий ≈ {display(self.net)} {self.currency} за 1 шт.")
        return "\n".join(lines)
