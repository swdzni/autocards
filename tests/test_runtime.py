"""Portable offline startup checks for the packaged bot."""
import ssl
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from autocards.__main__ import single_instance
from autocards.store import Store


class RuntimeTests(unittest.TestCase):
    def test_local_store_and_duplicate_start(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "Мой магазин" / "data" / "autocards.sqlite3"
            with single_instance(path):
                with self.assertRaises(ValueError):
                    with single_instance(path):
                        self.fail("Второй запуск получил блокировку")
                store = Store(path)
                try:
                    store.put("runtime-test", "ok")
                    self.assertEqual(store.db.execute(
                        "SELECT count(*) FILTER (WHERE period>0) FROM price_rules").fetchone()[0], 0)
                finally:
                    store.db.close()
            with single_instance(path):
                store = Store(path)
                try:
                    self.assertEqual(store.get("runtime-test"), "ok")
                finally:
                    store.db.close()

    def test_tls_and_timezone(self):
        self.assertTrue(ssl.create_default_context().get_ca_certs())
        self.assertEqual(ZoneInfo("Europe/Moscow").key, "Europe/Moscow")
