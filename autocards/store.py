import logging
import sqlite3
import time
from pathlib import Path


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS commands (name TEXT PRIMARY KEY, template TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS bindings (offer TEXT NOT NULL, plugin TEXT NOT NULL,
                PRIMARY KEY (offer,plugin));
            CREATE TABLE IF NOT EXISTS supplier_items (offer TEXT, provider TEXT, sku TEXT NOT NULL,
                PRIMARY KEY (offer, provider));
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY, oid TEXT NOT NULL UNIQUE, reference TEXT NOT NULL UNIQUE,
                offer TEXT NOT NULL, buyer TEXT NOT NULL, quantity INTEGER NOT NULL,
                stage TEXT NOT NULL DEFAULT 'offers', options TEXT NOT NULL DEFAULT '{}',
                revision INTEGER NOT NULL DEFAULT 0, provider TEXT, remote TEXT, delivery TEXT,
                sent INTEGER NOT NULL DEFAULT 0, reason TEXT);
            CREATE TABLE IF NOT EXISTS purchase_cards (
                message_id INTEGER PRIMARY KEY, job INTEGER NOT NULL, title TEXT NOT NULL, shown TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS cards_by_job ON purchase_cards(job);
            CREATE TABLE IF NOT EXISTS actions (name TEXT PRIMARY KEY, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS openings (id TEXT PRIMARY KEY, since REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS gg_invoices (
                invoice TEXT PRIMARY KEY, closed INTEGER NOT NULL DEFAULT 0, usd_rub TEXT);
            CREATE TABLE IF NOT EXISTS price_rules (
                offer TEXT PRIMARY KEY, margin TEXT NOT NULL, period INTEGER NOT NULL,
                scale INTEGER NOT NULL, due REAL NOT NULL, status TEXT NOT NULL, version TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS remove_price_rule AFTER DELETE ON supplier_items
                WHEN NOT EXISTS (SELECT 1 FROM supplier_items WHERE offer=OLD.offer)
                BEGIN DELETE FROM price_rules WHERE offer=OLD.offer; END;
            CREATE TABLE IF NOT EXISTS gg_listings (
                offer TEXT PRIMARY KEY, url TEXT NOT NULL, title TEXT NOT NULL, category TEXT NOT NULL);
            INSERT OR IGNORE INTO settings VALUES ('command_scope','bound'),('review_scope','bound');
            INSERT OR IGNORE INTO commands VALUES ('!позвать','Продавцу передан ваш вызов по заказу #{order}.');
            INSERT OR IGNORE INTO settings VALUES ('review','Спасибо за покупку! {date} вы приобрели «{product}».');
        """)
        if "origin" not in {r[1] for r in self.db.execute("PRAGMA table_info(price_rules)")}:
            self.db.execute("ALTER TABLE price_rules ADD COLUMN origin TEXT NOT NULL DEFAULT 'individual'")
        if "checked_at" not in {r[1] for r in self.db.execute("PRAGMA table_info(price_rules)")}:
            self.db.execute("ALTER TABLE price_rules ADD COLUMN checked_at REAL")
        # V1 accepts rubles. Preserve old blocked rules until the owner resumes them.
        self.db.execute("""UPDATE price_rules SET scale=1,
                        status=CASE WHEN scale=0 THEN 'После перехода на Seller API подтвердите расчёт' ELSE status END
                        WHERE offer NOT LIKE 'ggsel:%' AND scale<>1""")
        if "history" not in {r[1] for r in self.db.execute("PRAGMA table_info(purchases)")}:
            self.db.execute("ALTER TABLE purchases ADD COLUMN history TEXT")
        if "receipt_title" not in {r[1] for r in self.db.execute("PRAGMA table_info(purchases)")}:
            self.db.execute("ALTER TABLE purchases ADD COLUMN receipt_title TEXT")
        if "rejected_reference" not in {r[1] for r in self.db.execute("PRAGMA table_info(purchases)")}:
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("ALTER TABLE purchases ADD COLUMN rejected_reference TEXT")
                # Only the historical AppRoute creation error qualifies for manual reconciliation.
                self.db.execute("""UPDATE purchases SET rejected_reference=reference
                    WHERE provider='approute' AND stage='hold' AND remote IS NULL AND delivery IS NULL AND sent=0
                      AND reason='Результат покупки требует сверки: approute: HTTP 422'""")
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(gg_invoices)")}
        for column in ("usd_rub", "product", "variant"):
            if column not in columns:
                self.db.execute(f"ALTER TABLE gg_invoices ADD COLUMN {column} TEXT")
        if "tracked" not in columns:
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("ALTER TABLE gg_invoices ADD COLUMN tracked INTEGER NOT NULL DEFAULT 0")
                self.db.execute("""UPDATE gg_invoices SET tracked=1 WHERE invoice IN
                    (SELECT substr(oid,7) FROM purchases WHERE oid LIKE 'ggsel:%'
                    AND stage NOT IN ('cancelled','done','unbound'))""")
        self.db.execute("CREATE INDEX IF NOT EXISTS gg_tracked ON gg_invoices(invoice) WHERE tracked=1 AND closed=0")
        if "preview" not in {r[1] for r in self.db.execute("PRAGMA table_info(purchase_cards)")}:
            self.db.execute("ALTER TABLE purchase_cards ADD COLUMN preview TEXT")
        if "category" not in {r[1] for r in self.db.execute("PRAGMA table_info(gg_listings)")}:
            self.db.execute("ALTER TABLE gg_listings ADD COLUMN category TEXT NOT NULL DEFAULT '—'")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(supplier_items)")}
        if "label" not in columns:
            self.db.execute("ALTER TABLE supplier_items ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        self.db.execute("INSERT OR IGNORE INTO settings VALUES ('start',?)", (str(time.time()),))

    def get(self, name, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
        return row[0] if row else default

    def put(self, name, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (name, str(value)))

    def allows_reply(self, scope_key, offer):
        return self.get(scope_key, "all") == "all" or self.is_bound(offer)

    def has_starvell_bindings(self):
        return bool(self.db.execute("""SELECT EXISTS(SELECT 1 FROM bindings WHERE offer NOT LIKE 'ggsel:%')
                            OR EXISTS(SELECT 1 FROM supplier_items WHERE offer NOT LIKE 'ggsel:%')""").fetchone()[0])

    def is_bound(self, offer):
        return bool(self.db.execute("""SELECT EXISTS(SELECT 1 FROM bindings WHERE offer=?)
                                           OR EXISTS(SELECT 1 FROM supplier_items WHERE offer=?)""",
                                    (offer, offer)).fetchone()[0])

    def listing(self, offer):
        if not offer.startswith("ggsel:"):
            return f"https://starvell.com/offers/{offer}"
        row = self.db.execute("SELECT title,url FROM gg_listings WHERE offer=?", (offer,)).fetchone()
        return "GGsel · " + ("\n".join(row) if row else offer)

    def listing_label(self, offer, label=""):
        """Put the chosen denomination before long product titles on mobile."""
        if not offer.startswith("ggsel:"):
            return "Starvell · " + (f"{label[:48]} · {offer[:8]}" if label else offer[:64])
        title = self.listing(offer).splitlines()[0].removeprefix("GGsel · ").strip()
        parts = [part.strip() for part in title.rsplit(" · ", offer.count(":") - 1)]
        if len(parts) > 1:
            title = " · ".join([*parts[1:], "GGsel", parts[0]])
        else:
            title = "GGsel · " + title
        return title[:59] + "…" if len(title) > 60 else title

    def commands(self):
        return dict(self.db.execute("SELECT name,template FROM commands ORDER BY name"))

    def command(self, name, template):
        self.db.execute("INSERT OR REPLACE INTO commands VALUES (?,?)", (name, template))

    def opening(self, oid, since):
        self.db.execute("""INSERT INTO openings VALUES (?,?) ON CONFLICT(id) DO UPDATE
                           SET since=min(since,excluded.since)""", (oid, since))
        return self.db.execute("SELECT since FROM openings WHERE id=?", (oid,)).fetchone()[0]

    def bind(self, offer, plugin, remove=False):
        sql = "DELETE FROM bindings WHERE offer=? AND plugin=?" if remove else "INSERT OR IGNORE INTO bindings VALUES (?,?)"
        if self.db.execute(sql, (offer, plugin)).rowcount:
            logging.info("Привязка %s · %s · модуль %s", "удалена" if remove else "создана", offer, plugin)

    def bind_suppliers(self, offer, items, *, replace=False):
        changed = []
        conflict = "REPLACE" if replace else "IGNORE"
        with self.db:
            self.db.execute("BEGIN")
            for provider, sku, label in items:
                old = self.db.execute("SELECT sku FROM supplier_items WHERE offer=? AND provider=?",
                                      (offer, provider)).fetchone()
                if self.db.execute(f"INSERT OR {conflict} INTO supplier_items(offer,provider,sku,label) VALUES(?,?,?,?)",
                                   (offer, provider, sku, label)).rowcount:
                    changed.append((provider, sku, old))
        for provider, sku, old in changed:
            logging.info("Привязка %s · %s · %s · позиция %s%s", "обновлена" if old else "создана",
                         offer, provider, f"{old[0]} → " if old else "", sku)

    def unbind_supplier(self, offer, provider):
        if self.db.execute("DELETE FROM supplier_items WHERE offer=? AND provider=?", (offer, provider)).rowcount:
            logging.info("Привязка удалена · %s · %s", offer, provider)

    def log_bindings(self):
        rows = self.db.execute("""SELECT offer,provider,sku FROM supplier_items
                                  UNION ALL SELECT offer,plugin,NULL FROM bindings ORDER BY offer""").fetchall()
        logging.info("Привязок при запуске: %d", len(rows))
        for offer, name, sku in rows:
            logging.info("Привязка · %s · %s%s", offer, name, f" · позиция {sku}" if sku else "")

    def bindings(self):
        return list(self.db.execute("SELECT offer,plugin FROM bindings ORDER BY plugin,offer"))

    def status(self, name):
        row = self.db.execute("SELECT status FROM actions WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def reserve(self, name):
        return self.db.execute("INSERT OR IGNORE INTO actions VALUES (?,'pending')", (name,)).rowcount == 1

    def skip(self, name):
        self.db.execute("INSERT OR IGNORE INTO actions VALUES (?,'skipped')", (name,))

    def complete(self, name):
        self.db.execute("UPDATE actions SET status='done' WHERE name=?", (name,))

    def release(self, name):
        self.db.execute("DELETE FROM actions WHERE name=? AND status='pending'", (name,))

    def unresolved(self):
        return [r[0] for r in self.db.execute("SELECT name FROM actions WHERE status='pending' ORDER BY rowid DESC LIMIT 20")]
