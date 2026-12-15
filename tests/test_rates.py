import time
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from autocards.engine import Engine
from autocards.models import ContractError
from autocards.rates import cached_usd, monitor, refresh, conversion
from autocards.store import Store


class Rates(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.gg = AsyncMock()
        self.engine = Engine(None, None, self.store, {}, self.gg)
        self.engine.connected("GGsel")
        self.product = {"id": 12, "prices": {"initial": {"RUB": 90, "USD": "1.09"}}}

    def test_paired_prices(self):
        self.assertEqual(conversion(self.product, "12"), Decimal(90) / Decimal("1.09"))
        with self.assertRaises(ContractError):
            conversion(self.product, "13")
        for bad in (0, "NaN", "-1", None):
            self.product["prices"]["initial"]["USD"] = bad
            with self.assertRaises(ContractError):
                conversion(self.product, "12")

    async def test_bound_products_only_and_cache(self):
        await refresh(self.engine)
        self.gg.v1.assert_not_called()
        self.store.bind_suppliers("ggsel:12:8=2", [("dpgame", "3", "")])
        self.gg.v1.return_value = {"product": self.product}
        await refresh(self.engine)
        self.gg.v1.assert_awaited_once_with("products/12/data")
        self.assertEqual(cached_usd(self.store), Decimal(90) / Decimal("1.09"))
        with patch("autocards.rates.asyncio.sleep", AsyncMock(side_effect=InterruptedError)):
            with self.assertRaises(InterruptedError):
                await monitor(self.engine)
        self.gg.v1.assert_awaited_once()
        self.store.put("conversion_checked", time.time() - 7201)
        self.assertIsNone(self.engine.rate)

    async def test_auto_refresh_before_first_poll_and_manual_override(self):
        self.store.bind_suppliers("ggsel:12", [("dpgame", "3", "")])
        self.gg.v1.return_value = {"product": self.product}

        async def cycle():
            with patch("autocards.rates.asyncio.sleep", AsyncMock(side_effect=InterruptedError)):
                with self.assertRaises(InterruptedError):
                    await monitor(self.engine)

        self.store.put("manual_conversion", "85")
        await cycle()
        self.gg.v1.assert_not_awaited()
        self.assertEqual(self.engine.rate, 85)
        self.store.put("manual_conversion", "auto")
        await cycle()
        self.gg.v1.assert_awaited_once()
        self.assertEqual(self.engine.rate, Decimal(90) / Decimal("1.09"))
        self.store.put("conversion_checked", time.time() - 3601)
        await cycle()
        self.assertEqual(self.gg.v1.await_count, 2)
