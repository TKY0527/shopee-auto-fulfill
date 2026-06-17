# -*- coding: utf-8 -*-
"""
SQLite data layer — parity with the original tkinter bot.

Tables
  orders          one row per processed order: buyer_paid (total buyer payment)
                  AND estimated_income (seller net via escrow), gift, phone,
                  address, keyword, status. Powers Dashboard + Orders pages.
  stock_keywords  per-keyword meta: mode = pool | unlimited | alias.
                  unlimited -> reuse `message`; alias -> `link` points to master.
  stock_cards     the pool credentials; one row = one deliverable card.
                  stock-left(keyword) = count(status='available').

Single-writer safe (gunicorn WEB_CONCURRENCY=1 + module RLock). DB file lives
under DATA_DIR (Render persistent disk) so it survives restarts.
"""

import os
import sqlite3
import threading
import tempfile
from pathlib import Path
from datetime import datetime, timedelta

_LOCK = threading.RLock()
_DB_PATH = None


def _resolve_db_path():
    requested = os.environ.get("DATA_DIR", "").strip() or "./data"
    p = Path(requested)
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".w"; probe.write_text("ok", encoding="utf-8"); probe.unlink()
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


def _ensure_columns(c, table, cols):
    """ALTER TABLE ADD COLUMN for any missing column (safe migration)."""
    existing = {r["name"] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
    for name, decl in cols.items():
        if name not in existing:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init_db():
    with _LOCK, _conn() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_sn TEXT UNIQUE, shop_id TEXT, buyer_id TEXT, buyer_name TEXT,
                item_names TEXT, keywords TEXT, amount REAL DEFAULT 0,
                status TEXT, created_at TEXT )
        """)
        _ensure_columns(c, "orders", {
            "buyer_paid": "REAL DEFAULT 0",
            "estimated_income": "REAL DEFAULT 0",
            "has_gift": "TEXT DEFAULT 'No'",
            "phone": "TEXT DEFAULT ''",
            "buyer_address": "TEXT DEFAULT ''",
        })
        c.execute("""
            CREATE TABLE IF NOT EXISTS stock_cards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                keyword TEXT, content TEXT, status TEXT DEFAULT 'available',
                used_by TEXT, created_at TEXT, used_at TEXT )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS stock_keywords (
                keyword TEXT PRIMARY KEY,
                mode TEXT DEFAULT 'pool',     -- pool | unlimited | alias
                message TEXT DEFAULT '',      -- unlimited: the reusable content
                link TEXT DEFAULT '',         -- alias: master keyword
                shipped INTEGER DEFAULT 0 )   -- lifetime shipped count
        """)
        c.execute("CREATE INDEX IF NOT EXISTS ix_orders_created ON orders(created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_stock_kw ON stock_cards(keyword, status)")
        c.commit()


# ================= orders =================
def record_order(order_sn, shop_id, buyer_id, buyer_name, item_names, keywords,
                 buyer_paid, estimated_income, status,
                 has_gift="No", phone="", buyer_address=""):
    with _LOCK, _conn() as c:
        c.execute("""
            INSERT INTO orders (order_sn, shop_id, buyer_id, buyer_name, item_names,
                keywords, amount, buyer_paid, estimated_income, has_gift, phone,
                buyer_address, status, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(order_sn) DO UPDATE SET
                status=excluded.status, buyer_paid=excluded.buyer_paid,
                estimated_income=excluded.estimated_income, amount=excluded.amount
        """, (order_sn, str(shop_id), str(buyer_id or ""), buyer_name or "",
              item_names or "", keywords or "", float(buyer_paid or 0),
              float(buyer_paid or 0), float(estimated_income or 0), has_gift,
              phone or "", buyer_address or "", status,
              datetime.now().isoformat(timespec="seconds")))
        c.commit()


def order_exists(order_sn):
    with _conn() as c:
        return c.execute("SELECT 1 FROM orders WHERE order_sn=? AND status IN "
                         "('shipped','duplicate')", (order_sn,)).fetchone() is not None


def list_orders(shop_id=None, status=None, date_from=None, date_to=None,
                search=None, limit=1000):
    q = "SELECT * FROM orders WHERE 1=1"; args = []
    if shop_id and shop_id != "All":
        q += " AND shop_id=?"; args.append(str(shop_id))
    if status and status != "All":
        q += " AND status=?"; args.append(status)
    if date_from:
        q += " AND created_at>=?"; args.append(date_from)
    if date_to:
        q += " AND created_at<=?"; args.append(date_to + "T23:59:59")
    if search:
        q += " AND (order_sn LIKE ? OR buyer_name LIKE ? OR item_names LIKE ? OR keywords LIKE ?)"
        s = f"%{search}%"; args += [s, s, s, s]
    q += " ORDER BY created_at DESC LIMIT ?"; args.append(limit)
    with _conn() as c:
        return [dict(r) for r in c.execute(q, args).fetchall()]


def _stats_for_days(day_list):
    """Aggregate shipped orders over a set of YYYY-MM-DD days."""
    if not day_list:
        return {"orders": 0, "sales": 0.0, "income": 0.0}
    ph = " OR ".join("created_at LIKE ?" for _ in day_list)
    args = [d + "%" for d in day_list]
    with _conn() as c:
        rows = c.execute(f"SELECT buyer_paid, estimated_income FROM orders "
                         f"WHERE status='shipped' AND ({ph})", args).fetchall()
    return {"orders": len(rows),
            "sales": round(sum(r["buyer_paid"] for r in rows), 2),
            "income": round(sum(r["estimated_income"] for r in rows), 2)}


def revenue_stats(day=None):
    """Full stats for one day (default today): totals + per-shop + per-hour."""
    day = day or datetime.now().strftime("%Y-%m-%d")
    with _conn() as c:
        rows = c.execute("SELECT shop_id, buyer_paid, estimated_income, created_at "
                         "FROM orders WHERE status='shipped' AND created_at LIKE ?",
                         (day + "%",)).fetchall()
    per_shop, per_hour = {}, {h: {"orders": 0, "sales": 0.0, "income": 0.0} for h in range(24)}
    tot_sales = tot_income = 0.0
    for r in rows:
        sh = r["shop_id"]; bp = r["buyer_paid"]; inc = r["estimated_income"]
        tot_sales += bp; tot_income += inc
        d = per_shop.setdefault(sh, {"orders": 0, "sales": 0.0, "income": 0.0})
        d["orders"] += 1; d["sales"] += bp; d["income"] += inc
        try:
            hh = int(r["created_at"][11:13])
            per_hour[hh]["orders"] += 1; per_hour[hh]["sales"] += bp
        except Exception:
            pass
    return {"day": day, "total_orders": len(rows),
            "total_sales": round(tot_sales, 2), "total_income": round(tot_income, 2),
            "per_shop": per_shop, "per_hour": per_hour}


def comparison(mode="yesterday", custom_date=None):
    """Return baseline {orders,sales,income} for delta vs today."""
    today = datetime.now().date()
    if mode == "avg7":
        days = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(1, 8)]
        agg = _stats_for_days(days)
        return {"label": "7-day avg",
                "orders": agg["orders"] / 7.0, "sales": agg["sales"] / 7.0,
                "income": agg["income"] / 7.0}
    if mode == "custom" and custom_date:
        agg = _stats_for_days([custom_date])
        return {"label": custom_date, **agg}
    y = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    return {"label": "yesterday", **_stats_for_days([y])}


# ================= stock =================
def _meta(c, keyword):
    r = c.execute("SELECT * FROM stock_keywords WHERE keyword=?", (keyword,)).fetchone()
    return dict(r) if r else None


def resolve_master(keyword):
    """Follow alias chain to the master keyword (max 5 hops)."""
    kw = keyword.strip().lower()
    with _conn() as c:
        for _ in range(5):
            m = _meta(c, kw)
            if m and m["mode"] == "alias" and m["link"]:
                kw = m["link"].strip().lower()
            else:
                break
    return kw


def set_keyword(keyword, mode="pool", message="", link=""):
    kw = keyword.strip().lower()
    with _LOCK, _conn() as c:
        c.execute("""INSERT INTO stock_keywords (keyword, mode, message, link)
                     VALUES (?,?,?,?)
                     ON CONFLICT(keyword) DO UPDATE SET
                       mode=excluded.mode, message=excluded.message, link=excluded.link""",
                  (kw, mode, message, link.strip().lower()))
        c.commit()


def delete_keyword(keyword):
    kw = keyword.strip().lower()
    with _LOCK, _conn() as c:
        c.execute("DELETE FROM stock_keywords WHERE keyword=?", (kw,))
        c.execute("DELETE FROM stock_cards WHERE keyword=? AND status='available'", (kw,))
        c.commit()


def add_stock(keyword, contents, mode="pool"):
    """Add pool cards. Ensures a stock_keywords meta row exists."""
    kw = keyword.strip().lower()
    now = datetime.now().isoformat(timespec="seconds")
    with _LOCK, _conn() as c:
        if not _meta(c, kw):
            c.execute("INSERT INTO stock_keywords (keyword, mode) VALUES (?, ?)", (kw, mode))
        for content in contents:
            content = content.strip()
            if content:
                c.execute("INSERT INTO stock_cards (keyword, content, status, created_at) "
                          "VALUES (?,?, 'available', ?)", (kw, content, now))
        c.commit()


def take_content(keyword):
    """Resolve alias->master, then return one card (pool, decrements) or the
    reusable message (unlimited). None if pool empty / keyword unknown."""
    master = resolve_master(keyword)
    with _LOCK, _conn() as c:
        m = _meta(c, master)
        if m and m["mode"] == "unlimited":
            c.execute("UPDATE stock_keywords SET shipped=shipped+1 WHERE keyword=?", (master,))
            c.commit()
            return m["message"]
        row = c.execute("SELECT id, content FROM stock_cards WHERE keyword=? AND "
                        "status='available' ORDER BY id LIMIT 1", (master,)).fetchone()
        if not row:
            return None
        c.execute("UPDATE stock_cards SET status='used', used_at=? WHERE id=?",
                  (datetime.now().isoformat(timespec="seconds"), row["id"]))
        c.execute("UPDATE stock_keywords SET shipped=shipped+1 WHERE keyword=?", (master,))
        c.commit()
        return row["content"]


def mark_card_order(content, order_sn):
    with _LOCK, _conn() as c:
        c.execute("UPDATE stock_cards SET used_by=? WHERE id=(SELECT id FROM stock_cards "
                  "WHERE content=? AND status='used' ORDER BY used_at DESC LIMIT 1)",
                  (order_sn, content))
        c.commit()


def stock_levels():
    """Per-keyword view merging pool counts + meta. Returns list of dicts:
    {keyword, mode, available, used, shipped, link, preview}."""
    with _conn() as c:
        counts = {r["keyword"]: dict(r) for r in c.execute("""
            SELECT keyword,
                   SUM(CASE WHEN status='available' THEN 1 ELSE 0 END) AS available,
                   SUM(CASE WHEN status='used' THEN 1 ELSE 0 END) AS used
            FROM stock_cards GROUP BY keyword""").fetchall()}
        metas = {r["keyword"]: dict(r) for r in
                 c.execute("SELECT * FROM stock_keywords").fetchall()}
        # next-paste preview per master pool
        previews = {}
        for kw in counts:
            row = c.execute("SELECT content FROM stock_cards WHERE keyword=? AND "
                            "status='available' ORDER BY id LIMIT 1", (kw,)).fetchone()
            previews[kw] = (row["content"][:60] if row else "")

    out = []
    for kw in sorted(set(list(counts.keys()) + list(metas.keys()))):
        m = metas.get(kw, {"mode": "pool", "message": "", "link": "", "shipped": 0})
        cnt = counts.get(kw, {"available": 0, "used": 0})
        if m["mode"] == "unlimited":
            avail = None  # ∞
            preview = (m.get("message") or "")[:60]
        elif m["mode"] == "alias":
            master = m.get("link", "")
            mc = counts.get(master, {"available": 0})
            avail = mc.get("available", 0)
            preview = f"→ {master} ({avail})"
        else:
            avail = cnt.get("available", 0) or 0
            preview = previews.get(kw, "")
        out.append({"keyword": kw, "mode": m["mode"], "available": avail,
                    "used": cnt.get("used", 0) or 0, "shipped": m.get("shipped", 0) or 0,
                    "link": m.get("link", ""), "preview": preview})
    # low/empty first
    out.sort(key=lambda r: (r["available"] is None, r["available"] if r["available"] is not None else 1e9))
    return out


def all_keywords():
    with _conn() as c:
        a = {r["keyword"] for r in c.execute("SELECT DISTINCT keyword FROM stock_cards")}
        b = {r["keyword"] for r in c.execute("SELECT keyword FROM stock_keywords")}
    return sorted(a | b)
