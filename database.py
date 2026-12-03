"""
SQLite databáze pro Gaming Content Agent.
WAL mode, connection factory, schema init.
"""

import os
import sqlite3
import threading
from logger import setup_logger

log = setup_logger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'data', 'gamefo.db')

_wal_lock = threading.Lock()
_wal_initialized = set()

SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_articles (
    url TEXT UNIQUE NOT NULL,
    date_added TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publish_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    action TEXT,
    topic TEXT,
    title TEXT,
    score REAL,
    data_json TEXT
);

CREATE TABLE IF NOT EXISTS feed_health (
    feed_name TEXT UNIQUE NOT NULL,
    consecutive_failures INTEGER DEFAULT 0,
    total_success INTEGER DEFAULT 0,
    total_failure INTEGER DEFAULT 0,
    last_success TEXT,
    last_failure TEXT
);

CREATE TABLE IF NOT EXISTS social_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date TEXT NOT NULL,
    platform TEXT NOT NULL,
    post_id TEXT,
    article_title TEXT,
    timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS cleanup_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    post_id INTEGER NOT NULL,
    post_title TEXT,
    lang TEXT,
    paired_post_id INTEGER,
    media_deleted INTEGER DEFAULT 0,
    dry_run INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_publish_log_action_ts ON publish_log(action, timestamp);
CREATE INDEX IF NOT EXISTS idx_publish_log_ts ON publish_log(timestamp);
CREATE INDEX IF NOT EXISTS idx_processed_articles_date ON processed_articles(date_added);
CREATE INDEX IF NOT EXISTS idx_social_posts_date_plat ON social_posts(date, platform);
"""


def get_db(path=None):
    """Vrátí SQLite connection s WAL mode, busy_timeout a foreign keys."""
    db_path = path or DB_PATH
    if db_path != ':memory:':
        dirname = os.path.dirname(db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    # PRAGMA journal_mode=WAL bere write/schema lock — spouštíme jen jednou
    # za proces pro danou cestu (ne při každém read-only dotazu).
    if db_path != ':memory:':
        norm_path = os.path.abspath(db_path)
        if norm_path not in _wal_initialized:
            with _wal_lock:
                if norm_path not in _wal_initialized:
                    conn.execute("PRAGMA journal_mode=WAL")
                    _wal_initialized.add(norm_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path=None):
    """Inicializuje schéma databáze (idempotentní — doplní nové tabulky i indexy)."""
    conn = get_db(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    log.info("SQLite databáze inicializována: %s", path or DB_PATH)


# Idempotentní auto-init při prvním importu — doplní i nově přidané tabulky/indexy
init_db()
