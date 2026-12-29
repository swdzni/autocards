"""Opt-in repricing of individual bound listings, independent of order processing."""
import asyncio
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_CEILING
import logging
import time
from uuid import uuid4

from .api import ApiError
from .ggsel import number, selected_variants, variant_key
from .ggsel_pricing import Conversion, ListingPrice, display, modifier, money
from .models import ContractError, marketplace
from .plugins.suppliers.base import SupplierError
from .starvell_pricing import (GIFT_CARD_FEE, WITHDRAWAL_FEE, gift_card, payout_summary,
                               profit_summary, star_buyer_summary)

PERIODS = {"15 минут": 900, "1 час": 3600, "1 день": 86400}


@dataclass(frozen=True)
class Plan:
    key: str
    price: ListingPrice
    target: Decimal
    supplier: str
    cost: Decimal
    rate: Decimal
    fx: Conversion | None
    scale: int
    options: list
    mappings: dict
    policy: str | None
    buyer_fee: Decimal | None = None

    def summary(self):
        if marketplace(self.key) == "Starvell":
            lines = [f"Цена лота · {display(self.target)} ₽ на баланс",
                     payout_summary(self.target),
                     profit_summary(self.target, self.cost, self.supplier, self.rate)]
            if self.buyer_fee is not None:
                lines.append("\n" + star_buyer_summary(self.target, self.buyer_fee, compact=True))
            return "\n".join(lines)
        unit = self.price.currency
        net = money(self.target * (100 - sum(self.price.fees)) / 100)
        lines = [f"{display(self.price.total)} → {display(self.target)} {unit}",
                 f"{self.supplier} · ${self.cost:f}",
                 self.fx.balance_line(net, unit),
                 "Прибыль и маржа " + self.fx.profit(net, unit, self.cost),
                 self.fx.note(unit)]
        if (self.options and selected_variants(self.key, self.options)[0]["is_default"]
                and len(self.options[0]["variants"]) > 1 and self.target != self.price.base):
            lines.append("Доплаты соседних номиналов будут пересчитаны для сохранения их цен.")
        return "\n".join(lines)


def target_price(cost, rate, factor, fees, margin, unit):
    if not (0 <= margin < 100 and cost > 0 and rate > 0 and factor >= 1 and 0 <= sum(fees) < 100):
        raise ContractError("Некорректная маржа, комиссия или стоимость")
    gross = cost * rate * factor / (1 - margin / 100) / (1 - sum(fees) / 100)
    step = Decimal("1") if unit == "₽" else Decimal("0.01")
    result = gross.quantize(step, rounding=ROUND_CEILING)
    # A cent lost to fee rounding must not push the margin below the requested one.
    if money(result * (1 - sum(fees) / 100)) / factor * (1 - margin / 100) < cost * rate:
        result += step
    return result


def changes(plan, bound):
    """Only independent prices are writable. Preserve all sibling totals."""
    if not plan.options:
        return plan.target, None, []
    if len(plan.options) != 1:
        raise ContractError("У параметров общие доплаты. Доступен только расчёт.")
    option = plan.options[0]
    if option.get("type") != "radio_button" or option.get("is_required") is not True:
        raise ContractError("Автоцена доступна для обязательного выбора одного номинала.")
    variants = option["variants"]
    if (any(type(v.get("is_default")) is not bool for v in variants)
            or sum(v["is_default"] for v in variants) != 1
            or len({number(v.get("id")) for v in variants}) != len(variants)):
        raise ContractError("GGsel не подтвердил однозначный выбор номинала по умолчанию")
    selected, = selected_variants(plan.key, plan.options)
    oid = number(option["id"])
    if not selected.get("is_default"):
        return None, oid, [modifier_body(selected, plan.target - plan.price.base)]
    if plan.price.base != plan.price.total:
        raise ContractError("У варианта по умолчанию есть доплата")
    updates = []
    for sibling in option["variants"]:
        if sibling["id"] == selected["id"]:
            continue
        key = variant_key(":".join(plan.key.split(":")[:2]), [(oid, number(sibling["id"]))])
        if (sibling.get("status") != "active" or sibling.get("discount_type") != "fixed"
                or not bound(key)):
            raise ContractError("Изменение базы затронет другие варианты. Нужны привязки всех номиналов с фиксированной доплатой.")
        delta = modifier(sibling)
        if delta is None or plan.price.base + delta <= 0:
            raise ContractError("Не удалось проверить цену соседнего номинала")
        updates.append(modifier_body(sibling, plan.price.base + delta - plan.target))
    return plan.target, oid, updates


def modifier_body(variant, delta):
    if variant.get("discount_type") != "fixed" or money(delta) != delta:
        raise ContractError("Для автоцены нужна фиксированная доплата с точностью до копейки")
    result = {"id": int(number(variant["id"])), "price": float(abs(delta)), "discount_type": "fixed",
              "impact_type": "increase" if delta >= 0 else "decrease", "is_default": False}
    if "position" in variant:
        result["position"] = variant["position"]
    return result


class Repricer:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.db = self.store.db
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()

    def timing(self, key=None):
        where = "offer=?" if key else "origin='global'"
        checked, due, pending, skipped = self.db.execute(f"""
            SELECT max(checked_at), min(CASE WHEN period>0 THEN due END),
                   count(*) FILTER (WHERE period>0 AND due<=?),
                   count(*) FILTER (WHERE status LIKE 'Пропуск%' OR (period=0 AND scale>0))
            FROM price_rules WHERE {where}""", (time.time(), key) if key else (time.time(),)).fetchone()

        def stamp(value):
            return datetime.fromtimestamp(value, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M:%S МСК")

        lines = ["Последняя проверка · " + (stamp(checked) if checked else "ещё не было")]
        if pending:
            lines.append("В очереди · " + str(pending) if not key else "В очереди на проверку")
        elif due:
            lines.append("Следующая · " + stamp(due))
        if skipped and not key:
            lines.append(f"Пропущено или на паузе · {skipped}")
        return "\n".join(lines)


    def rule(self, key):
        return self.db.execute("SELECT margin,period,scale,due,status,version FROM price_rules WHERE offer=?",
                               (key,)).fetchone()

    def configure(self, plan, margin, period):
        if period not in PERIODS.values() or not self.valid(plan):
            raise ContractError("Настройки изменились. Обновите расчёт.")
        self.db.execute("INSERT OR REPLACE INTO price_rules(offer,margin,period,scale,due,status,version) VALUES(?,?,?,?,?,?,?)",
                        (plan.key, str(margin), period, plan.scale, time.time(), "Ожидает проверки", uuid4().hex))
        self.wake.set()
        logging.info("Автоцена %s · маржа %s%% · интервал %s с", plan.key, margin, period)

    def origin(self, key):
        row = self.db.execute("SELECT origin FROM price_rules WHERE offer=?", (key,)).fetchone()
        return row[0] if row else None

    def global_rule(self):
        period = int(self.store.get("price_period", 0))
        return self.store.get("price_margin", "30"), period

    def star_buyer_fee(self, key):
        """Category markup for buyer estimates only. Unknown categories have no estimate."""
        if marketplace(key) != "Starvell":
            return None
        manual = self.store.get("star_buyer_fee/" + key)
        if manual is not None:
            return Decimal(manual)
        items = self.db.execute("SELECT provider,label FROM supplier_items WHERE offer=?", (key,))
        return GIFT_CARD_FEE if any(gift_card(*item) for item in items) else None

    def set_global(self, margin, period):
        if period not in (0, *PERIODS.values()) or not 0 <= Decimal(margin) < 100:
            raise ContractError("Проверьте маржу и интервал")
        with self.db:
            self.db.execute("BEGIN")
            self.store.put("price_margin", margin)
            self.store.put("price_period", period)
            self.db.execute("DELETE FROM price_rules WHERE origin='global' AND (period>0 OR scale=0)")
            self.sync_global()
        logging.info("Общая автоцена · маржа %s%% · интервал %s с", margin, period)

    def sync_global(self):
        margin, period = self.global_rule()
        if not period:
            return
        keys = self.db.execute("""SELECT DISTINCT offer FROM supplier_items
                                EXCEPT SELECT offer FROM price_rules""").fetchall()
        for (key,) in keys:
            scale = 1
            status = "Ожидает проверки"
            self.db.execute("INSERT INTO price_rules(offer,margin,period,scale,due,status,version,origin) VALUES(?,?,?,?,?,?,?,'global')",
                            (key, margin, period, scale, time.time(), status, uuid4().hex))
        if keys:
            self.wake.set()

    def disable(self, key, inherit=False):
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM price_rules WHERE offer=?", (key,))
            if self.global_rule()[1] and not inherit and self.engine.fulfillment.mappings(key):
                self.db.execute("INSERT INTO price_rules(offer,margin,period,scale,due,status,version,origin) VALUES(?, '0', 0, 1, 0, 'Выключена вручную', ?, 'off')",
                                (key, uuid4().hex))
            self.sync_global()
        logging.info("Автоцена %s · %s", key, "по общим настройкам" if inherit else "отключена")

    def valid(self, plan):
        return (not self.engine.stopped[marketplace(plan.key)].is_set()
                and plan.mappings == self.engine.fulfillment.mappings(plan.key)
                and plan.policy == self.store.get("default_supplier")
                and (plan.price.currency != "₽" or plan.rate == self.engine.rate_for(marketplace(plan.key)))
                and (marketplace(plan.key) != "GGsel" or plan.fx == self.engine.gg_fx()))

    async def snapshot(self, key, scale=1):
        platform = marketplace(key)
        if self.engine.stopped[platform].is_set():
            raise ContractError(f"{platform} отключён")
        if platform == "Starvell":
            if not self.engine.api:
                raise ContractError("Подключите Starvell")
            # Seller API has no offer GET. Only compare with our own last accepted write.
            saved = self.store.get("star_price/" + key)
            value = Decimal(saved) if saved else None
            # Starvell adds its category fee and payment fees on top of the seller price.
            return ListingPrice("₽", value, value, (WITHDRAWAL_FEE, Decimal(0))), [], 1
        gg = self.engine.ggsel
        if not gg:
            raise ContractError("Подключите GGsel")
        offer = await gg.offer(key)
        options = await gg.options(key)
        selected = selected_variants(key, options)
        if selected is None or offer.get("status") != "active":
            raise ContractError("Проверьте статус объявления и варианты GGsel")
        return ListingPrice.calculate(offer, selected), options, 1

    async def best_quote(self, mappings, policy):
        flow = self.engine.fulfillment
        names = sorted(mappings.keys() & flow.providers.keys())
        if policy and policy != "cheapest":
            names = [policy] if policy in names else []
        results = await asyncio.gather(*(flow.checked_quote(n, mappings[n], 1, for_pricing=True) for n in names),
                                       return_exceptions=True)
        quotes = [(v, n) for n, v in zip(names, results) if isinstance(v, Decimal) and v.is_finite() and v > 0]
        if not quotes:
            raise ContractError("Нет доступной котировки. Проверьте поставщика, наличие и баланс.")
        return min(quotes)

    async def plan(self, key, margin, scale=1):
        flow = self.engine.fulfillment
        mappings = flow.mappings(key)
        if not mappings:
            raise ContractError("Сначала привяжите поставщика")
        price, options, scale = await self.snapshot(key, scale)
        if (marketplace(key) == "GGsel" and not price.net) or price.currency not in ("₽", "USD"):
            raise ContractError("Не удалось определить цену или комиссии")
        rate = self.engine.rate_for(marketplace(key)) if price.currency == "₽" else Decimal(1)
        if not rate:
            raise ContractError("Нет свежего курса. Укажите его в настройках выдачи.")
        fx = self.engine.gg_fx() if marketplace(key) == "GGsel" else None
        if marketplace(key) == "GGsel" and not fx:
            raise ContractError("Нет свежего курса ЦБ")
        policy = self.store.get("default_supplier")
        cost, supplier = await self.best_quote(mappings, policy)
        if fx:
            step = Decimal("1") if price.currency == "₽" else Decimal("0.01")
            target = fx.target(cost, price.fees, margin, price.currency, step)
        else:
            target = target_price(cost, rate, Decimal(1), price.fees, margin, price.currency)
            if target > 200000:
                raise ContractError("Цена превышает лимит Starvell 200 000 ₽")
        plan = Plan(key, price, target, supplier, cost, rate, fx, scale, options, mappings, policy,
                    self.star_buyer_fee(key))
        changes(plan, flow.mappings)
        if not self.valid(plan):
            raise ContractError("Настройки изменились во время расчёта")
        return plan

    async def apply(self, plan):
        key = plan.key
        if marketplace(key) == "Starvell":
            await self.engine.api.change_price(key, plan.target)
            self.store.put("star_price/" + key, plan.target)
            return
        else:
            gg = self.engine.ggsel
            product = key.split(":")[1]
            currency = "RUB" if plan.price.currency == "₽" else plan.price.currency
            base, oid, updates = changes(plan, self.engine.fulfillment.mappings)
            # Apply increases first, so an interrupted two-step change cannot underprice siblings.
            if base and base > plan.price.base:
                await gg.change_base(product, base, currency)
                if updates and Decimal(str((await gg.offer(key))["price"])) != base:
                    raise ContractError("GGsel не подтвердил новую базовую цену")
            if updates:
                await gg.change_variants(product, oid, updates)
            if base and base < plan.price.base:
                if updates:
                    staged = await self.snapshot(key)
                    verify_modifiers(staged[1], oid, updates)
                    if staged[0] != plan.price:
                        raise ContractError("База GGsel изменилась во время настройки доплат")
                try:
                    await gg.change_base(product, base, currency)
                except ApiError as exc:
                    if exc.status != 422 or not updates:
                        raise
                    # A specific validation rejection leaves the first write in place.
                    # Never compensate a timeout or overwrite intervening seller edits.
                    try:
                        if await self.snapshot(key) != staged:
                            raise ContractError("Объявление изменилось, проверьте все цены")
                        _, _, original = changes(replace(plan, target=plan.price.base),
                                                 self.engine.fulfillment.mappings)
                        await gg.change_variants(product, oid, original)
                        restored, variants, _ = await self.snapshot(key)
                        verify_modifiers(variants, oid, original)
                        if restored != plan.price:
                            raise ContractError("Базовая цена изменилась")
                    except (ApiError, ContractError) as failure:
                        self.engine.denied(failure)
                        raise ContractError(f"{exc}. Проверьте доплаты вручную · {failure}") from failure
                    raise ContractError(f"{exc}. Прежние доплаты восстановлены") from exc
        actual, options, _ = await self.snapshot(key, plan.scale)
        if actual.total != plan.target or actual.currency != plan.price.currency:
            raise ContractError("Площадка не подтвердила новую цену")
        if plan.options and updates:
            verify_modifiers(options, oid, updates)

    async def tick(self, key):
        async with self.lock:
            rule = self.rule(key)
            if not rule or not rule[1] or rule[3] > time.time():
                return
            margin, period, scale, _, previous, version = rule
            writing = False
            try:
                plan = await self.plan(key, Decimal(margin), scale)
                if plan.price.total == plan.target:
                    status = f"Без изменений · {display(plan.target)} {plan.price.currency}"
                else:
                    current = await self.snapshot(key, scale)
                    if current != (plan.price, plan.options, scale) or not self.valid(plan):
                        raise ContractError("Данные изменились во время проверки")
                    # An interrupted or uncertain write must never replay on restart.
                    writing = bool(self.db.execute("""UPDATE price_rules SET period=0,status='Проверьте цену после записи'
                        WHERE offer=? AND version=?""", (key, version)).rowcount)
                    if not writing:
                        return
                    await self.apply(plan)
                    status = (f"Принято Starvell · {display(plan.target)} ₽" if marketplace(key) == "Starvell"
                              else f"Обновлено · {display(plan.price.total)} → {display(plan.target)} {plan.price.currency}")
                    logging.info("Автоцена %s · %s · %s", key, plan.supplier, status)
            except Exception as exc:
                self.engine.denied(exc)
                detail = str(exc) if isinstance(exc, (ApiError, ContractError, SupplierError)) else type(exc).__name__
                status = ("Пауза, проверьте цену · " if writing else "Пропуск · ") + detail
                if status != previous:
                    logging.warning("Автоцена %s · %s", key, status)
                if writing:
                    period = 0
            if writing and period and self.origin(key) == "global":
                # A global change can arrive while a two-request write is in flight.
                if self.global_rule() != (margin, period):
                    self.db.execute("DELETE FROM price_rules WHERE offer=? AND version=?", (key, version))
                    self.sync_global()
                    return
            finished = time.time()
            saved = self.db.execute("""UPDATE price_rules SET status=?,period=?,due=?,checked_at=?
                                    WHERE offer=? AND version=?""", (status, period, finished + period, finished, key, version))
            if saved.rowcount and writing and not period:
                await self.engine.isolated("Автоцена", self.engine.telegram.send(
                    f"Автоцена остановлена\n{self.store.listing(key)}\n{status}"))

    async def run(self):
        while True:
            self.sync_global()
            self.wake.clear()
            due = self.db.execute("SELECT offer FROM price_rules WHERE period>0 AND due<=? ORDER BY due",
                                  (time.time(),)).fetchall()
            for (key,) in due:
                if self.engine.connections[marketplace(key)] != "подключён":
                    continue
                if not self.engine.rate_for(marketplace(key)):
                    waiting = "Ожидает курса " + ("ЦБ" if marketplace(key) == "GGsel" else "Starvell")
                    self.db.execute("UPDATE price_rules SET status=? WHERE offer=? AND status<>?", (waiting, key, waiting))
                    continue
                await self.engine.isolated("Автоцена", self.tick(key))
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=10)
            except TimeoutError:
                pass


def verify_modifiers(options, oid, updates):
    option = next((o for o in options if str(o["id"]) == oid), None)
    for expected in updates:
        actual = next((v for v in option["variants"] if v["id"] == expected["id"]), None) if option else None
        if not actual or any(actual.get(k) != expected[k] for k in ("discount_type", "impact_type", "is_default")) or (
                Decimal(str(actual["price"])) != Decimal(str(expected["price"]))):
            raise ContractError("GGsel не подтвердил доплаты номиналов")
