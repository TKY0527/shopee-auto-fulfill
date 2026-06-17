# -*- coding: utf-8 -*-
"""
SQLite data layer — orders log (revenue/buyer/status) + stock pool (cards).

Single-writer safe: gunicorn runs WEB_CONCURRENCY=1, and all writes go through
a module lock. DB file lives under DATA_DIR (a Render persistent disk on the
Starter plan) so it survives restarts.

Two tables:
  orders       — one row per processed order (for Dashboard + Orders pages)
  stock_cards  — the credential pool; each row = one deliverable card.
                 stock-left for a keyword = count of status='available' rows.
"""

import os
import sqlite3
import threading
import time
from pathlib import Path
from datetime import datetime

_LOCK = threading.RLock()
_DB_PATH = None


def _resolve_db_path():
    """DB file under DATA_DIR (persistent disk) with a temp fallback."""
    import tempfile
    requested = os.environ.get("DATA_DIR", "").strip() or "./data"
    p = Path(requested)
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".w"
        probe.write_text("ok", encoding="utf-8"); probe.unlink()
    except Exception:
        p = Path(tempfile.gettempdir()) / "shopee_fulfill_data"
        p.mkdir(parents=True, exist_ok=True)
    return str(p / "fulfill.db")


def _conn():
    global _DB_PATH
    if _DB_PATH is None:
        _DB_PATH = _resolve_db_path()
    c = sqlite3.connect(_DB_PATH, timeout=15, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with _LOCK, _conn() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                order_sn   TEXT UNIQUE,
                shop_id    TEXT,
                buyer_id   TEXT,
                buyer_name TEXT,
                item_names TEXT,
                keywords   TEXT,
                amount     REAL DEFAULT 0,
                status     TEXT,          -- shipped / dry / skipped / error / duplicate
                created_at TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS stock_cards (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword    TEXT,
                content    TEXT,
                status     TEXT DEFAULT 'available',  -- available / used
                used_by    TEXT,                       -- order_sn that consumed it
                created_at TEXT,
                used_at    TEXT
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS ix_orders_created ON orders(created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_stock_kw ON stock_cards(keyword, status)")
        c.commit()


# ---------------- orders ----------------
def record_order(order_sn, shop_id, buyer_id, buyer_name, item_names,
                 keywords, amount, status):
    with _LOCK, _conn() as c:
        c.execute("""
            INSERT INTO orders (order_sn, shop_id, buyer_id, buyer_name,
                                item_names, keywords, amount, status, created_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(order_sn) DO UPDATE SET
                status=excluded.status, amount=excluded.amount
        """, (order_sn, str(shop_id), str(buyer_id or ""), buyer_name or "",
              item_names or "", keywords or "", float(amount or 0), status,
              datetime.now().isoformat(timespec="seconds")))
        c.commit()


def order_exists(order_sn):
    with _conn() as c:
        r = c.execute("SELECT 1 FROM orders WHERE order_sn=? AND status IN ('shipped','duplicate')",
                      (order_sn,)).fetchone()
        return r is not None


def list_orders(shop_id=None, status=None, date_from=None, date_to=None,
                search=None, limit=500):
    q = "SELECT * FROM orders WHERE 1=1"
    args = []
    if shop_id and shop_id != "All":
        q += " AND shop_id=?"; args.append(str(shop_id))
    if status and status != "All":
        q += " AND status=?"; args.append(status)
    if date_from:
        q += " AND created_at>=?"; args.append(date_from)
    if date_to:
        q += " AND created_at<=?"; args.append(date_to + "T23:59:59")
    if search:
        q += " AND (order_sn LIKE ? OR buyer_name LIKE ? OR item_names LIKE ?)"
        s = f"%{search}%"; args += [s, s, s]
    q += " ORDER BY created_at DESC LIMIT ?"; args.append(limit)
    with _conn() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def revenue_stats(day=None):
    """Stats for one day (default today). Only status='shipped' counts as revenue."""
    day = day or datetime.now().strftime("%Y-%m-%d")
    with _conn() as c:
        rows = c.execute(
            "SELECT shop_id, amount, created_at FROM orders "
            "WHERE status='shipped' AND created_at LIKE ?", (day + "%",)
        ).fetchall()
    total_orders = len(rows)
    total_rev = sum(r["amount"] for r in rows)
    per_shop = {}
    per_hour = {h: {"orders": 0, "rev": 0.0} for h in range(24)}
    for r in rows:
        sh = r["shop_id"]
        per_shop.setdefault(sh, {"orders": 0, "rev": 0.0})
        per_shop[sh]["orders"] += 1
        per_shop[sh]["rev"] += r["amount"]
        try:
            hh = int(r["created_at"][11:13])
            per_hour[hh]["orders"] += 1
            per_hour[hh]["rev"] += r["amount"]
        except Exception:
            pass
    return {"day": day, "total_orders": total_orders, "total_rev": round(total_rev, 2),
            "per_shop": per_shop, "per_hour": per_hour}


# ---------------- stock ----------------
def add_stock(keyword, contents):
    """contents: list of strings (each a deliverable card)."""
    now = datetime.now().isoformat(timespec="seconds")
    with _LOCK, _conn() as c:
        for content in contents:
            content = content.strip()
            if content:
                c.execute("INSERT INTO stock_cards (keyword, content, status, created_at) "
                          "VALUES (?,?, 'available', ?)", (keyword.strip().lower(), content, now))
        c.commit()


def take_card(keyword):
    """Atomically claim ONE available card for keyword. Returns content or None."""
    kw = keyword.strip().lower()
    with _LOCK, _conn() as c:
        row = c.execute("SELECT id, content FROM stock_cards "
                        "WHERE keyword=? AND status='available' ORDER BY id LIMIT 1",
                        (kw,)).fetchone()
        if not row:
            return None
        c.execute("UPDATE stock_cards SET status='used', used_at=? WHERE id=?",
                  (datetime.now().isoformat(timespec="seconds"), row["id"]))
        c.commit()
        return row["content"]


def mark_card_order(content, order_sn):
    """Tag the most-recently-used card with the order_sn that consumed it."""
    with _LOCK, _conn() as c:
        c.execute("UPDATE stock_cards SET used_by=? WHERE id=("
                  "SELECT id FROM stock_cards WHERE content=? AND status='used' "
                  "ORDER BY used_at DESC LIMIT 1)", (order_sn, content))
        c.commit()


def stock_levels():
    """Return [{keyword, available, used}] sorted by available asc (low first)."""
    with _conn() as c:
        rows = c.execute("""
            SELECT keyword,
                   SUM(CASE WHEN status='available' THEN 1 ELSE 0 END) AS available,
                   SUM(CASE WHEN status='used' THEN 1 ELSE 0 END) AS used
            FROM stock_cards GROUP BY keyword ORDER BY available ASC
        """).fetchall()
        return [dict(r) for r in rows]


def all_keywords():
    with _conn() as c:
        rows = c.execute("SELECT DISTINCT keyword FROM stock_cards ORDER BY keyword").fetchall()
        return [r["keyword"] for r in rows]
