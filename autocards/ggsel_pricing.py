"""GGsel conversion, order profits and listing estimates."""
from dataclasses import dataclass
from decimal import Decimal, DecimalException, ROUND_HALF_UP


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
class Conversion:
    """RUB per dollar for credit, withdrawal and supplier funding respectively."""
    credit: Decimal
    withdrawal: Decimal
    purchase: Decimal
    factor: Decimal
    source: str

    def dollars(self, revenue, currency):
        return revenue if currency == "USD" else money(revenue / self.credit)

    def payout(self, revenue, currency):
        return money(self.dollars(revenue, currency) * self.withdrawal / self.factor)

    def balance_line(self, revenue, currency):
        account = self.dollars(revenue, currency)
        method = "на карту" if self.factor > 1 else "к выводу"
        return f"Баланс ≈ ${account:.2f} · {method} ≈ {display(self.payout(revenue, currency))} ₽"

    def note(self, currency="RUB"):
        rates = []
        if currency != "USD":
            rates.append(f"Зачисление ≈ {self.credit:.4f} ₽/$".replace(".", ",") + f" ({self.source})")
        rates.append(f"Вывод ≈ {self.withdrawal:.4f} ₽/$".replace(".", ",") + (" · карта 2%" if self.factor > 1 else ""))
        if self.purchase != self.withdrawal:
            rates.append(f"Закупка по {self.purchase:.4f} ₽/$".replace(".", ","))
        return "\n".join(rates)

    def profit(self, revenue, currency, cost):
        net = self.payout(revenue, currency)
        profit = net - cost * self.purchase
        margin = f"  ·  {profit / net:.1%}" if net else ""
        return (f"≈ {profit:+.2f} ₽" + margin).replace(".", ",")

    def target(self, cost, fees, margin, currency, step):
        # A rounded-up USD preview must not be the only reason the quote meets the margin.
        retained = 1 - sum(fees) / Decimal(100)
        share = 1 - margin / Decimal(100)
        if not (cost > 0 and 0 < retained <= 1 and 0 < share <= 1 and step > 0):
            raise ValueError("Проверьте закупку, маржу и комиссии")

        def enough(steps):
            revenue = steps * step * retained
            dollars = revenue if currency == "USD" else revenue / self.credit
            exact = dollars * self.withdrawal / self.factor
            rounded = self.payout(money(revenue), currency)
            return min(exact, rounded) * share >= cost * self.purchase

        low, high = 0, 1
        while not enough(high):
            high *= 2
            if high > 10 ** 17:
                raise ValueError("Цена выходит за допустимые пределы")
        while high - low > 1:
            mid = (low + high) // 2
            if enough(mid):
                high = mid
            else:
                low = mid
        return high * step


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

    def comparison(self, cost_usd, fx):
        if self.net is None or self.currency not in ("₽", "USD"):
            return "Для расчёта прибыли не хватает данных GGsel."
        if fx is None:
            return "Для расчёта прибыли нужен курс ЦБ."
        threshold = fx.target(cost_usd, self.fees, Decimal(0), self.currency, Decimal("0.01"))
        return "\n".join([f"Закупка ${cost_usd:f} ≈ {display(cost_usd * fx.purchase)} ₽",
                          "Прибыль " + fx.profit(self.net, self.currency, cost_usd),
                          fx.balance_line(self.net, self.currency),
                          f"Цена безубыточности ≈ {display(threshold)} {self.currency}"])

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
