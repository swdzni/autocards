import time
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from autocards.engine import Engine
from autocards.ggsel_pricing import Conversion, money
from autocards.models import ContractError
from autocards.rates import cached_usd, monitor, refresh, parse_cbr, day
from autocards.store import Store


class Rates(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.gg = AsyncMock()
        self.engine = Engine(None, None, self.store, {}, self.gg)
        self.engine.connected("GGsel")

    def test_cbr_xml_and_effective_date(self):
        xml = (b'<ValCurs Date="29.12.2026"><Valute><CharCode>USD</CharCode>'
               b'<Nominal>10</Nominal><Value>819,726</Value></Valute></ValCurs>')
        today = date(2026, 12, 29)
        self.assertEqual(parse_cbr(xml, today + timedelta(days=1)), (today, Decimal("81.9726")))
        for invalid in [b"oops", xml.replace(b"USD", b"EUR"), xml.replace(b"819,726", b"NaN"),
                        xml.replace(b"10", b"0"), xml.replace(b"29.12", b"30.12")]:
            with self.assertRaises(ContractError):
                parse_cbr(invalid, today)

    async def test_daily_refresh_and_manual_override(self):
        async def cycle():
            with patch("autocards.rates.asyncio.sleep", AsyncMock(side_effect=InterruptedError)):
                with self.assertRaises(InterruptedError):
                    await monitor(self.engine)
        with patch("autocards.rates.fetch_cbr", return_value=(day(), Decimal("81.9726"))) as get:
            self.store.put("manual_conversion", "85")
            await cycle()
            get.assert_not_awaited()
            self.assertEqual(self.engine.rate, 85)
            self.store.put("manual_conversion", "auto")
            await cycle()
            self.assertEqual(cached_usd(self.store), Decimal("81.9726"))
            self.store.put("cbr_checked", time.time() - 3601)
            await cycle()
            get.assert_awaited_once()
            self.gg.v1.assert_not_awaited()
            with patch("autocards.rates.day", return_value=day()+timedelta(days=1)):
                self.assertIsNone(self.engine.rate)
                self.assertIsNone(self.engine.gg_fx())

    def test_invoice_790_and_two_dates(self):
        ts = datetime.fromisoformat("2026-12-29T16:23:00+03:00").timestamp()
        self.store.put("cbr/2026-12-29", "81.9726")
        self.store.put("cbr/2026-12-30", "82.0810")
        rub = Decimal("790") - Decimal("63.20") - Decimal("21.33")
        with patch("autocards.rates.time.time", return_value=ts):
            fx = self.engine.gg_fx(ts)
            self.assertEqual(fx.dollars(rub, "RUB"), Decimal("8.61"))
            self.assertEqual(fx.payout(rub, "RUB"), Decimal("691.95"))
            self.assertEqual(fx.payout(Decimal("8.61"), "USD"), Decimal("691.95"))
        self.store.put("cbr/2027-01-05", "90")
        with patch("autocards.rates.time.time", return_value=ts+7*86400):
            fx = self.engine.gg_fx(ts)
            self.assertEqual(fx.credit, Decimal("81.9726"))
            self.assertEqual(fx.withdrawal, 90)
            self.assertEqual(fx.purchase, Decimal("81.9726"))
            self.assertEqual(fx.payout(rub, "RUB"), Decimal("759.71"))
            self.engine.gg_cost_rate = Decimal("88")
            self.assertEqual(self.engine.gg_fx(ts).purchase, 88)
            self.store.put("card_fee", 0)
            self.assertEqual(self.engine.gg_fx(ts).payout(rub, "RUB"), Decimal("774.90"))

    def test_minimum_price_guarantees_margin_after_rounding(self):
        fx = Conversion(Decimal("81.9726"), Decimal("82"), Decimal("86"), Decimal("1.02"), "test")
        fees = Decimal("8"), Decimal("2.7")
        for unit, step in (("₽", Decimal(1)), ("USD", Decimal("0.01"))):
            for cost in map(Decimal, ("0.599", "2.75", "10.15")):
                for margin in map(Decimal, ("0", "10", "50", "99.99")):
                    target = fx.target(cost, fees, margin, unit, step)
                    for price, enough in ((target, True), (target-step, False)):
                        revenue = price * Decimal("0.893")
                        exact = revenue * fx.withdrawal / fx.factor
                        if unit != "USD":
                            exact /= fx.credit
                        net = min(exact, fx.payout(money(revenue), unit))
                        self.assertEqual(net*(1-margin/100) >= cost*fx.purchase, enough)

    async def test_bad_cache_does_not_replace_payout_or_starvell(self):
        self.store.put("conversion_checked", time.time())
        self.store.put("conversion_usd", "110")
        self.store.put("star_checked", time.time())
        self.store.put("star_course", "92")
        with patch("autocards.rates.fetch_cbr", side_effect=ContractError("offline")):
            with self.assertRaises(ContractError):
                await refresh(self.engine)
        self.assertIsNone(self.engine.gg_fx())
        self.assertEqual(self.engine.rate_for("Starvell"), Decimal(92))
