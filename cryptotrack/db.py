"""SQLite state storage for Dexter CryptoTrack.

Tables:
  users          — one row per Telegram user, holds the Premium expiry
  wallets        — wallets a user tracks (chain auto-detected, cursor = last
                   seen chain position so polling only fetches new activity)
  seen_transfers — dedupe log so a transfer is alerted exactly once
  payments       — Telegram Stars payment log
  price_alerts   — coin price alerts (scaffolded feature, see README roadmap)
"""

import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY,
    username      TEXT DEFAULT '',
    premium_until INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS user_history (
    user_id    INTEGER NOT NULL,
    first_name TEXT DEFAULT '',
    last_name  TEXT DEFAULT '',
    username   TEXT DEFAULT '',
    seen_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_history
    ON user_history(user_id, seen_at);
CREATE TABLE IF NOT EXISTS wallets (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    chain      TEXT NOT NULL,
    address    TEXT NOT NULL,
    label      TEXT DEFAULT '',
    cursor     TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(user_id, chain, address)
);
CREATE TABLE IF NOT EXISTS seen_transfers (
    chain    TEXT NOT NULL,
    tx_id    TEXT NOT NULL,
    address  TEXT NOT NULL,
    seen_at  INTEGER NOT NULL,
    PRIMARY KEY (chain, tx_id, address)
);
CREATE TABLE IF NOT EXISTS payments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    charge_id      TEXT DEFAULT '',
    amount_stars   INTEGER NOT NULL,
    days           INTEGER NOT NULL,
    created_at     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS price_alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    chain      TEXT NOT NULL,
    token      TEXT NOT NULL,
    direction  TEXT NOT NULL,
    target_usd REAL NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS coins (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    source     TEXT NOT NULL,
    ref        TEXT NOT NULL,
    chain      TEXT DEFAULT '',
    symbol     TEXT DEFAULT '',
    name       TEXT DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(user_id, source, ref, chain)
);
CREATE TABLE IF NOT EXISTS gas_alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    target_gwei REAL NOT NULL,
    active      INTEGER DEFAULT 1,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS funding_alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    symbol     TEXT NOT NULL,
    direction  TEXT NOT NULL,
    threshold  REAL NOT NULL,
    active     INTEGER DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS nft_watches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    chain       TEXT NOT NULL,
    contract    TEXT NOT NULL,
    name        TEXT DEFAULT '',
    last_cursor TEXT DEFAULT '',
    created_at  INTEGER NOT NULL,
    UNIQUE(user_id, chain, contract)
);
CREATE TABLE IF NOT EXISTS poly_watches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    slug        TEXT NOT NULL,
    question    TEXT DEFAULT '',
    outcomes    TEXT DEFAULT '',
    last_prices TEXT DEFAULT '',
    active      INTEGER DEFAULT 1,
    created_at  INTEGER NOT NULL,
    UNIQUE(user_id, slug)
);
CREATE TABLE IF NOT EXISTS referrals (
    user_id     INTEGER PRIMARY KEY,
    referrer_id INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
"""

# Columns added after the first release; applied idempotently on open so
# existing databases upgrade in place.
_MIGRATIONS = (
    ("wallets", "favorite", "INTEGER DEFAULT 0"),
    ("wallets", "muted", "INTEGER DEFAULT 0"),
    ("price_alerts", "symbol", "TEXT DEFAULT ''"),
    ("price_alerts", "mode", "TEXT DEFAULT 'target'"),
    ("price_alerts", "base_price", "REAL DEFAULT 0"),
    ("price_alerts", "active", "INTEGER DEFAULT 1"),
    ("price_alerts", "coin_id", "INTEGER DEFAULT 0"),
    ("users", "xox_balance", "INTEGER DEFAULT 0"),
    ("users", "ref_code", "TEXT DEFAULT ''"),
)


class Database:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            for table, column, decl in _MIGRATIONS:
                cols = {r[1] for r in self._conn.execute(
                    f"PRAGMA table_info({table})")}
                if column not in cols:
                    self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            self._conn.commit()

    # -- users / premium ----------------------------------------------------
    def user_exists(self, user_id):
        """True if this user already has a row (i.e. is not brand-new)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
        return row is not None

    def ensure_user(self, user_id, username=""):
        with self._lock:
            self._conn.execute(
                "INSERT INTO users(user_id, username) VALUES(?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
                (user_id, username or ""),
            )
            self._conn.commit()

    def find_user_by_username(self, username):
        """A user this bot has seen before, by @username (any case)."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM users WHERE lower(username)=lower(?)",
                (username or "",)).fetchone()

    def observe_user(self, user_id, first_name="", last_name="",
                     username=""):
        """Record an identity sighting for xinfo history — but ONLY
        when the name/username differs from the latest recorded one,
        so storage stays one row per actual change (max 25 kept)."""
        current = (first_name or "", last_name or "", username or "")
        with self._lock:
            row = self._conn.execute(
                "SELECT first_name, last_name, username FROM user_history"
                " WHERE user_id=? ORDER BY seen_at DESC LIMIT 1",
                (user_id,)).fetchone()
            if row is not None and (row["first_name"], row["last_name"],
                                    row["username"]) == current:
                return
            self._conn.execute(
                "INSERT INTO user_history(user_id, first_name, last_name,"
                " username, seen_at) VALUES(?,?,?,?,?)",
                (user_id, current[0], current[1], current[2],
                 int(time.time())))
            self._conn.execute(
                "DELETE FROM user_history WHERE user_id=? AND seen_at "
                "NOT IN (SELECT seen_at FROM user_history WHERE "
                "user_id=? ORDER BY seen_at DESC LIMIT 25)",
                (user_id, user_id))
            self._conn.commit()

    def user_history_list(self, user_id, limit=6):
        """Observed identity history, newest first (row 0 = current)."""
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM user_history WHERE user_id=? "
                "ORDER BY seen_at DESC LIMIT ?",
                (user_id, limit)).fetchall()

    def is_premium(self, user_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT premium_until FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
        return bool(row) and row["premium_until"] > int(time.time())

    def grant_premium(self, user_id, days):
        """Extend Premium by `days` from now (or from the current expiry)."""
        with self._lock:
            until = self._grant_premium_locked(user_id, days)
            self._conn.commit()
        return until

    def _grant_premium_locked(self, user_id, days):
        """grant_premium without taking the lock (caller holds it)."""
        now = int(time.time())
        row = self._conn.execute(
            "SELECT premium_until FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        base = max(now, row["premium_until"]) if row else now
        until = base + days * 86400
        self._conn.execute(
            "INSERT INTO users(user_id, premium_until) VALUES(?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET premium_until=excluded.premium_until",
            (user_id, until),
        )
        return until

    def log_payment(self, user_id, charge_id, amount_stars, days):
        with self._lock:
            self._conn.execute(
                "INSERT INTO payments(user_id, charge_id, amount_stars, days, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (user_id, charge_id or "", amount_stars, days, int(time.time())),
            )
            self._conn.commit()

    # -- tracked wallets ------------------------------------------------------
    def add_wallet(self, user_id, chain, address, label=""):
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO wallets(user_id, chain, address, label, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (user_id, chain, address, label or "", int(time.time())),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def remove_wallet(self, user_id, address):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM wallets WHERE user_id=? AND address=?", (user_id, address)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_wallets(self, user_id):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM wallets WHERE user_id=? ORDER BY id", (user_id,)
            ).fetchall()]

    def count_wallets(self, user_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM wallets WHERE user_id=?", (user_id,)
            ).fetchone()
        return row["n"]

    def all_wallets(self):
        """Every tracked wallet, grouped by (chain, address) for polling."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT chain, address, MIN(cursor) AS cursor, "
                "MIN(created_at) AS tracked_since FROM wallets "
                "GROUP BY chain, address"
            ).fetchall()
        return [dict(r) for r in rows]

    def subscribers(self, chain, address):
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, label, muted, favorite FROM wallets "
                "WHERE chain=? AND address=?",
                (chain, address),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_wallet(self, user_id, chain, address):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM wallets WHERE user_id=? AND chain=? AND address=?",
                (user_id, chain, address),
            ).fetchone()
        return dict(row) if row else None

    def rename_wallet(self, user_id, chain, address, label):
        with self._lock:
            cur = self._conn.execute(
                "UPDATE wallets SET label=? WHERE user_id=? AND chain=? AND address=?",
                (label, user_id, chain, address),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def set_wallet_flag(self, user_id, chain, address, column, value):
        if column not in ("favorite", "muted"):
            return False
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE wallets SET {column}=? WHERE user_id=? AND chain=? AND address=?",
                (1 if value else 0, user_id, chain, address),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def remove_wallet_by(self, user_id, chain, address):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM wallets WHERE user_id=? AND chain=? AND address=?",
                (user_id, chain, address),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def set_cursor(self, chain, address, cursor):
        with self._lock:
            self._conn.execute(
                "UPDATE wallets SET cursor=? WHERE chain=? AND address=?",
                (cursor, chain, address),
            )
            self._conn.commit()

    # -- dedupe ---------------------------------------------------------------
    def already_seen(self, chain, tx_id, address):
        """True if this transfer was already recorded as seen."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_transfers WHERE chain=? AND tx_id=? AND address=?",
                (chain, tx_id, address),
            ).fetchone()
        return row is not None

    def mark_seen(self, chain, tx_id, address):
        """Returns True the first time a transfer is recorded."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO seen_transfers(chain, tx_id, address, seen_at) "
                "VALUES(?, ?, ?, ?)",
                (chain, tx_id, address, int(time.time())),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # -- tracked coins --------------------------------------------------------
    def add_coin(self, user_id, source, ref, chain="", symbol="", name=""):
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO coins(user_id, source, ref, chain, symbol, name, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (user_id, source, ref, chain or "", symbol or "", name or "",
                 int(time.time())),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_coins(self, user_id):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM coins WHERE user_id=? ORDER BY id", (user_id,)
            ).fetchall()]

    def get_coin(self, coin_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM coins WHERE id=?", (coin_id,)).fetchone()
        return dict(row) if row else None

    def remove_coin(self, user_id, coin_id):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM coins WHERE user_id=? AND id=?", (user_id, coin_id))
            self._conn.execute(
                "DELETE FROM price_alerts WHERE user_id=? AND coin_id=?",
                (user_id, coin_id))
            self._conn.commit()
            return cur.rowcount > 0

    # -- price alerts -----------------------------------------------------------
    def add_price_alert(self, user_id, coin_id, symbol, source, ref, chain,
                        direction, mode, target, base_price=0.0):
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO price_alerts(user_id, chain, token, direction, target_usd, "
                "created_at, symbol, mode, base_price, active, coin_id) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (user_id, chain or "", ref, direction, float(target),
                 int(time.time()), symbol or "", mode, float(base_price or 0),
                 int(coin_id or 0)),
            )
            self._conn.commit()
            return cur.lastrowid

    def list_price_alerts(self, user_id, coin_id=None):
        sql = "SELECT * FROM price_alerts WHERE user_id=? AND active=1"
        args = [user_id]
        if coin_id is not None:
            sql += " AND coin_id=?"
            args.append(coin_id)
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                sql + " ORDER BY id", args).fetchall()]

    def all_active_price_alerts(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM price_alerts WHERE active=1 ORDER BY id").fetchall()]

    def deactivate_price_alert(self, alert_id):
        with self._lock:
            self._conn.execute(
                "UPDATE price_alerts SET active=0 WHERE id=?", (alert_id,))
            self._conn.commit()

    def delete_price_alert(self, user_id, alert_id):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM price_alerts WHERE user_id=? AND id=?",
                (user_id, alert_id))
            self._conn.commit()
            return cur.rowcount > 0

    # -- gas alerts ---------------------------------------------------------------
    def set_gas_alert(self, user_id, target_gwei):
        with self._lock:
            self._conn.execute(
                "DELETE FROM gas_alerts WHERE user_id=?", (user_id,))
            cur = self._conn.execute(
                "INSERT INTO gas_alerts(user_id, target_gwei, active, created_at) "
                "VALUES(?, ?, 1, ?)",
                (user_id, float(target_gwei), int(time.time())))
            self._conn.commit()
            return cur.lastrowid

    def get_gas_alert(self, user_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM gas_alerts WHERE user_id=? AND active=1 "
                "ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
        return dict(row) if row else None

    def all_active_gas_alerts(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM gas_alerts WHERE active=1 ORDER BY id").fetchall()]

    def deactivate_gas_alert(self, alert_id):
        with self._lock:
            self._conn.execute(
                "UPDATE gas_alerts SET active=0 WHERE id=?", (alert_id,))
            self._conn.commit()

    def clear_gas_alert(self, user_id):
        with self._lock:
            self._conn.execute(
                "DELETE FROM gas_alerts WHERE user_id=?", (user_id,))
            self._conn.commit()

    # -- funding alerts -------------------------------------------------------------
    def add_funding_alert(self, user_id, symbol, direction, threshold):
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO funding_alerts(user_id, symbol, direction, threshold, active, created_at) "
                "VALUES(?, ?, ?, ?, 1, ?)",
                (user_id, symbol.upper(), direction, float(threshold),
                 int(time.time())))
            self._conn.commit()
            return cur.lastrowid

    def list_funding_alerts(self, user_id):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM funding_alerts WHERE user_id=? AND active=1 ORDER BY id",
                (user_id,)).fetchall()]

    def all_active_funding_alerts(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM funding_alerts WHERE active=1 ORDER BY id").fetchall()]

    def deactivate_funding_alert(self, alert_id):
        with self._lock:
            self._conn.execute(
                "UPDATE funding_alerts SET active=0 WHERE id=?", (alert_id,))
            self._conn.commit()

    def delete_funding_alert(self, user_id, alert_id):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM funding_alerts WHERE user_id=? AND id=?",
                (user_id, alert_id))
            self._conn.commit()
            return cur.rowcount > 0

    # -- NFT collection watches -------------------------------------------------------
    def add_nft_watch(self, user_id, chain, contract, name=""):
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO nft_watches(user_id, chain, contract, name, created_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (user_id, chain, contract, name or "", int(time.time())))
            self._conn.commit()
            return cur.rowcount > 0

    def list_nft_watches(self, user_id):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM nft_watches WHERE user_id=? ORDER BY id",
                (user_id,)).fetchall()]

    def all_nft_watches(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM nft_watches ORDER BY id").fetchall()]

    def set_nft_cursor(self, watch_id, cursor):
        with self._lock:
            self._conn.execute(
                "UPDATE nft_watches SET last_cursor=? WHERE id=?",
                (cursor, watch_id))
            self._conn.commit()

    def remove_nft_watch(self, user_id, watch_id):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM nft_watches WHERE user_id=? AND id=?",
                (user_id, watch_id))
            self._conn.commit()
            return cur.rowcount > 0

    # -- Polymarket watches -------------------------------------------------------------
    def add_poly_watch(self, user_id, slug, question="", outcomes="", prices=""):
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO poly_watches(user_id, slug, question, outcomes, last_prices, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (user_id, slug, question or "", outcomes or "", prices or "",
                 int(time.time())))
            self._conn.commit()
            return cur.rowcount > 0

    def list_poly_watches(self, user_id):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM poly_watches WHERE user_id=? ORDER BY id",
                (user_id,)).fetchall()]

    def get_poly_watch(self, user_id, watch_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM poly_watches WHERE user_id=? AND id=?",
                (user_id, watch_id)).fetchone()
        return dict(row) if row else None

    def all_active_poly_watches(self):
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM poly_watches WHERE active=1 ORDER BY id").fetchall()]

    def update_poly_watch(self, watch_id, prices, active=None):
        with self._lock:
            if active is None:
                self._conn.execute(
                    "UPDATE poly_watches SET last_prices=? WHERE id=?",
                    (prices, watch_id))
            else:
                self._conn.execute(
                    "UPDATE poly_watches SET last_prices=?, active=? WHERE id=?",
                    (prices, 1 if active else 0, watch_id))
            self._conn.commit()

    def remove_poly_watch(self, user_id, watch_id):
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM poly_watches WHERE user_id=? AND id=?",
                (user_id, watch_id))
            self._conn.commit()
            return cur.rowcount > 0

    # -- referrals -------------------------------------------------------------------------
    # Reward currency is $XOX — an internal in-bot balance only (no
    # on-chain token is involved). Referrers earn XOX_PER_REFERRAL for
    # each genuinely new user who first starts via their link, and can
    # convert $XOX into Premium days (see bot.py for the rates).
    XOX_PER_REFERRAL = 5

    def set_referrer(self, user_id, referrer_id):
        """Record who referred this user. First referrer wins; self-referrals
        and re-assignments are ignored. Returns True only when a new
        referral row was actually inserted."""
        if not referrer_id or referrer_id == user_id:
            return False
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO referrals(user_id, referrer_id, created_at) "
                "VALUES(?, ?, ?)",
                (user_id, referrer_id, int(time.time())))
            self._conn.commit()
            return cur.rowcount > 0

    def credit_xox(self, user_id, amount):
        """Add `amount` $XOX to a user's balance; returns the new balance."""
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO users(user_id) VALUES(?)", (user_id,))
            self._conn.execute(
                "UPDATE users SET xox_balance = COALESCE(xox_balance, 0) + ? "
                "WHERE user_id=?", (int(amount), user_id))
            self._conn.commit()
            row = self._conn.execute(
                "SELECT xox_balance FROM users WHERE user_id=?",
                (user_id,)).fetchone()
        return (row["xox_balance"] or 0) if row else 0

    def xox_balance(self, user_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT xox_balance FROM users WHERE user_id=?",
                (user_id,)).fetchone()
        return (row["xox_balance"] or 0) if row else 0

    def convert_xox(self, user_id, cost, days):
        """Atomically spend `cost` $XOX on `days` of Premium (stacking on
        any current expiry). Returns (True, premium_until) on success or
        (False, current_balance) when the balance is too low."""
        with self._lock:
            row = self._conn.execute(
                "SELECT xox_balance FROM users WHERE user_id=?",
                (user_id,)).fetchone()
            balance = (row["xox_balance"] or 0) if row else 0
            if balance < cost:
                return (False, balance)
            self._conn.execute(
                "UPDATE users SET xox_balance = xox_balance - ? "
                "WHERE user_id=?", (int(cost), user_id))
            until = self._grant_premium_locked(user_id, days)
            self._conn.commit()
        return (True, until)

    def referral_stats(self, user_id):
        """{count, xox_balance} — how many users this user referred and
        their current $XOX balance."""
        with self._lock:
            count = self._conn.execute(
                "SELECT COUNT(*) AS n FROM referrals WHERE referrer_id=?",
                (user_id,)).fetchone()["n"]
            row = self._conn.execute(
                "SELECT xox_balance FROM users WHERE user_id=?",
                (user_id,)).fetchone()
        return {"count": count,
                "xox_balance": (row["xox_balance"] or 0) if row else 0}

    # -- referral code resolution ----------------------------------------------
    def find_user_by_ref_code(self, code):
        """Resolve a stored custom referral code to a user id
        (case-insensitive), or None. Referral codes are auto-generated
        (DX_XOX-<user id>) and resolved in bot.py; this lookup only
        covers any code stored in the ref_code column."""
        if not code:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM users WHERE ref_code != '' "
                "AND lower(ref_code) = lower(?)", (code,)).fetchone()
        return row["user_id"] if row else None
