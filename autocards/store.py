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
            INSERT OR IGNORE INTO commands VALUES ('!позвать','Продавцу передан ваш вызов по заказу #{order}.');
            INSERT OR IGNORE INTO settings VALUES ('review','Спасибо за покупку! {date} вы приобрели «{product}».');
        """)
        if "receipt_title" not in {r[1] for r in self.db.execute("PRAGMA table_info(purchases)")}:
            self.db.execute("ALTER TABLE purchases ADD COLUMN receipt_title TEXT")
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

    def is_bound(self, offer):
        return bool(self.db.execute("""SELECT EXISTS(SELECT 1 FROM bindings WHERE offer=?)
                                           OR EXISTS(SELECT 1 FROM supplier_items WHERE offer=?)""",
                                    (offer, offer)).fetchone()[0])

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
        self.db.execute(sql, (offer, plugin))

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
