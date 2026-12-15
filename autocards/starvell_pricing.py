"""Starvell seller proceeds and separate estimates of buyer surcharges."""
from decimal import Decimal
import re

from .ggsel_pricing import display, money

WITHDRAWAL_FEE = Decimal(6)
GIFT_CARD_FEE = Decimal(15)
# Estimates from the seller's Starvell form. These rates never affect a price write.
STAR_PAYMENT_RATES = (("СБП", Decimal(2)), ("Карта РФ", Decimal("4.6")),
                      ("Карта РФ №2", Decimal("5.5")), ("Карта мира", Decimal(7)),
                      ("Криптовалюта", Decimal(1)))


def gift_card(provider, label):
    # Seller API has no catalog lookup. Use explicit voucher labels and the
    # Roblox denominations sold as codes in DPGame's catalog.
    name = label.casefold()
    return (provider == "fazercards"
            or bool(re.search(r"\b(?:gift[\s-]*cards?|гифт[\s-]*карт[аы]?|подарочн(?:ая|ые)\s+карт[аы])\b", name))
            or (provider == "dpgame" and bool(re.search(r"\broblox\s*·\s*\d+\s+robux\b", name))))


def star_buyer_summary(price, fee, *, compact=False):
    # Round each surcharge to kopecks before calculating the next one.
    commission = money(price * fee / 100)
    subtotal = price + commission
    percent = str(fee).replace(".", ",")
    lines = [f"Starvell +{percent}% · {display(commission)} ₽"]
    for method, rate in STAR_PAYMENT_RATES:
        total = subtotal + money(subtotal * rate / 100)
        if compact:
            lines.append(f"Покупатель по СБП ≈ {display(total)} ₽")
            break
        lines.append(f"{method} (+{str(rate).replace('.', ',')}%) ≈ {display(total)} ₽")
    return "\n".join(lines)


def payout(balance):
    return money(balance * (100 - WITHDRAWAL_FEE) / 100)


def payout_summary(balance):
    return f"После вывода (−{WITHDRAWAL_FEE}%) ≈ {display(payout(balance))} ₽"


def profit_summary(balance, cost, supplier, rate):
    net = payout(balance)
    profit = net - cost * rate
    share = format(profit / net, ".1%").replace(".", ",")
    return (f"{supplier} · ${cost:f} × {display(rate)} ₽ ≈ {display(cost * rate)} ₽\n"
            f"Прибыль ≈ {display(profit)} ₽ · маржа {share}")
