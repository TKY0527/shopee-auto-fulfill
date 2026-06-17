# -*- coding: utf-8 -*-
"""
Cloud control panel — feature parity with the original tkinter shopee-autoship
Dashboard / Orders / Stock tabs.

Login-protected pages:
  /            Dashboard — 3 money cards, compare vs yesterday/7-day-avg (delta
               chips), hourly chart (peak/active header), per-shop Orders/Sales/Income
  /orders      Orders — date range + quick ranges, 11 columns, footer totals
  /orders/export  filtered CSV download
  /stock       Stock — Limited pool + Unlimited, alerts (EMPTY/LOW<20/BURN-3x),
               add / edit-mode / delete / bulk-add, shipped count + next-paste preview
Ops (no login):
  /run /connect /shopee/callback /healthz
"""

import os
import io
import csv
import json
import sys
import functools
from pathlib import Path
from datetime import datetime, timedelta
from flask import (Flask, request, redirect, jsonify, session,
                   render_template_string, url_for, Response)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db
from core import Engine
from shopee_client import ShopeeError

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
engine = Engine()

RUN_KEY = os.environ.get("RUN_KEY", "")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "admin")
LOW = int(os.environ.get("LOW_STOCK_THRESHOLD", "20"))
BURN = int(os.environ.get("STOCK_BURN_MULTIPLIER", "3"))

# shop_id -> friendly label, from env JSON e.g. {"227650533":"TEST · sandbox"}
try:
    SHOP_ALIASES = json.loads(os.environ.get("SHOP_ALIASES", "{}"))
except Exception:
    SHOP_ALIASES = {}

def shop_label(sid):
    return SHOP_ALIASES.get(str(sid), str(sid))


def login_required(fn):
    @functools.wraps(fn)
    def wrap(*a, **k):
        if not session.get("auth"):
            return redirect(url_for("login"))
        return fn(*a, **k)
    return wrap


CSS = """
<style>
 *{box-sizing:border-box} body{font-family:system-ui,Segoe UI,Arial;margin:0;background:#f6f7f9;color:#1c2330}
 .top{background:#5b2e8c;color:#fff;padding:12px 20px;display:flex;gap:18px;align-items:center}
 .top a{color:#fff;text-decoration:none;opacity:.85;font-weight:600}.top a:hover{opacity:1}.top .sp{flex:1}
 .wrap{max-width:1180px;margin:22px auto;padding:0 18px}
 .cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:8px}
 .card{background:#fff;border-radius:12px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.06);flex:1;min-width:150px}
 .card .n{font-size:28px;font-weight:700}.card .l{color:#7a8699;font-size:13px;margin-top:4px}
 table{width:100%;border-collapse:collapse;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.06)}
 th,td{padding:9px 11px;text-align:left;border-bottom:1px solid #eef0f3;font-size:13px}
 th{background:#fafbfc;color:#7a8699;font-weight:600}
 .pill{padding:2px 9px;border-radius:20px;font-size:12px;font-weight:600}
 .ship{background:#e3f6e9;color:#1a7f4b}.dry{background:#eef;color:#456}.skip{background:#fff3d6;color:#9a6a00}
 .err{background:#fde3e3;color:#c0392b}.dup{background:#eee;color:#666}
 .empty{background:#c0392b;color:#fff}.low{background:#ffe8e8;color:#c0392b}.burn{background:#fff4d6;color:#995c00}.ok{background:#e3f6e9;color:#1a7f4b}
 .red{color:#c0392b;font-weight:700}.grn{color:#1a7f4b;font-weight:700}.mut{color:#7a8699}
 input,select,textarea{padding:8px 10px;border:1px solid #d4d9e0;border-radius:8px;font-size:14px;font-family:inherit}
 button{background:#5b2e8c;color:#fff;border:0;padding:9px 16px;border-radius:8px;font-weight:600;cursor:pointer}
 .btn2{background:#e9e3f3;color:#5b2e8c} a.qr{padding:6px 12px;border:1px solid #d4d9e0;border-radius:8px;text-decoration:none;color:#1c2330;font-size:13px}
 .bar{height:14px;background:#cdbfe6;border-radius:3px;display:inline-block;vertical-align:middle}
 .bar.peak{background:#5b2e8c}.bar.cur{background:#e08a1e}
 h2{margin:6px 0 14px}h3{margin:18px 0 8px} form.inline{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
 .chip{padding:2px 9px;border-radius:20px;font-size:13px;font-weight:700;margin-left:6px}
 .panel{background:#fff;border-radius:12px;padding:14px 18px;box-shadow:0 1px 4px rgba(0,0,0,.06);margin-bottom:16px}
</style>
"""

NAV = """
<div class="top"><b>🛍 Shopee Fulfill</b>
 <a href="/">Dashboard</a><a href="/orders">Orders</a><a href="/stock">Stock</a><a href="/shops">Shops</a>
 <span class="sp"></span>
 <span style="opacity:.85">{{ mode }} · {{ env }} · {{ 'connected' if conn else 'NOT connected' }}</span>
 <a href="/logout">Logout</a></div>
"""

def nav():
    d = engine.diag()
    return render_template_string(NAV, mode=d["mode"], env=d["env"], conn=d["connected"])


# ---------------- auth ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    err = ""
    if request.method == "POST":
        if request.form.get("password") == DASHBOARD_PASSWORD:
            session["auth"] = True
            return redirect(url_for("dashboard"))
        err = "Wrong password."
    return render_template_string(CSS + """
      <div class="wrap" style="max-width:420px;margin-top:80px">
        <h2>🛍 Shopee Fulfill</h2>
        {% if err %}<p class="red">{{ err }}</p>{% endif %}
        <form method="post" class="inline">
          <input type="password" name="password" placeholder="Password" autofocus>
          <button>Login</button></form></div>""", err=err)


@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("login"))


# ---------------- dashboard ----------------
def _chip(today, base, money=False):
    delta = today - base
    if abs(delta) < (0.005 if money else 0.5):
        return ('<span class="chip" style="background:#eee;color:#7a6684">= 0</span>')
    up = delta > 0
    col = ("#1B7A1B", "#e3f6e9") if up else ("#B00020", "#fde3e3")
    arrow = "▲" if up else "▼"
    val = f"RM {abs(delta):,.2f}" if money else f"{abs(delta):g}"
    return f'<span class="chip" style="background:{col[1]};color:{col[0]}">{arrow} {val}</span>'


@app.route("/")
@login_required
def dashboard():
    compare = request.args.get("compare", "yesterday")
    s = db.revenue_stats()
    base = db.comparison(compare)

    # hourly
    ph = s["per_hour"]
    peak_hr = max(range(24), key=lambda h: ph[h]["orders"])
    active = sum(1 for h in range(24) if ph[h]["orders"] > 0)
    max_hr = max([ph[h]["orders"] for h in range(24)] + [1])
    cur = datetime.now().hour
    hours = [(h, ph[h]) for h in range(24) if ph[h]["orders"] > 0]

    # per-shop: union of connected shops + shops with orders
    shop_ids = list(dict.fromkeys(list(SHOP_ALIASES.keys()) +
                                  engine.connected_shops() + list(s["per_shop"].keys())))
    shop_rows = [(shop_label(sid), s["per_shop"].get(sid, {"orders": 0, "sales": 0.0, "income": 0.0}))
                 for sid in shop_ids]

    return render_template_string(CSS + nav() + """
      <div class="wrap">
        <h2>Dashboard · {{ s.day }}</h2>
        <div class="cards">
          <div class="card"><div class="n">{{ s.total_orders }}</div><div class="l">Orders shipped today</div></div>
          <div class="card"><div class="n">RM {{ '%.2f'|format(s.total_sales) }}</div><div class="l">Sales (buyer paid)</div></div>
          <div class="card"><div class="n">RM {{ '%.2f'|format(s.total_income) }}</div><div class="l">Est. income (net)</div></div>
        </div>

        <div class="panel">
          vs <b>{{ base.label }}</b>:
          Orders {{ chip_o|safe }} &nbsp; Sales {{ chip_s|safe }} &nbsp; Income {{ chip_i|safe }}
          <span class="sp"></span>
          <span class="mut" style="margin-left:14px">compare:</span>
          <a class="qr" href="/?compare=yesterday">yesterday</a>
          <a class="qr" href="/?compare=avg7">7-day avg</a>
        </div>

        <div class="panel">
          <b>Hourly</b> — {{ s.total_orders }} orders · RM {{ '%.2f'|format(s.total_sales) }} sales ·
          Peak {{ '%02d'|format(peak_hr) }}:00 ({{ ph[peak_hr].orders }}) · Active {{ active }}/24 h
          <table style="box-shadow:none;margin-top:8px">
            {% for h,v in hours %}
            <tr><td style="width:60px">{{ '%02d'|format(h) }}:00</td>
                <td style="width:50px">{{ v.orders }}</td>
                <td><span class="bar {{ 'peak' if h==peak_hr else ('cur' if h==cur else '') }}"
                     style="width:{{ (v.orders / max_hr * 420)|int }}px"></span></td></tr>
            {% else %}<tr><td class="mut">No shipped orders yet today.</td></tr>{% endfor %}
          </table>
        </div>

        <div class="panel">
          <b>By shop</b>
          <table style="box-shadow:none;margin-top:8px">
            <tr><th>Shop</th><th>Orders</th><th>Sales</th><th>Est. Income</th></tr>
            {% for label,v in shop_rows %}
            <tr><td>{{ label }}</td><td>{{ v.orders }}</td>
                <td>RM {{ '%.2f'|format(v.sales) }}</td><td>RM {{ '%.2f'|format(v.income) }}</td></tr>
            {% else %}<tr><td colspan=4 class="mut">No shops yet.</td></tr>{% endfor %}
          </table>
        </div>
      </div>""", s=s, base=base, ph=ph, hours=hours, peak_hr=peak_hr, active=active,
        max_hr=max_hr, cur=cur, shop_rows=shop_rows,
        chip_o=_chip(s["total_orders"], base["orders"]),
        chip_s=_chip(s["total_sales"], base["sales"], True),
        chip_i=_chip(s["total_income"], base["income"], True))


# ---------------- orders ----------------
def _order_filters():
    today = datetime.now().date()
    qr = request.args.get("range")
    df = request.args.get("date_from", "")
    dt = request.args.get("date_to", "")
    if qr == "today":
        df = dt = today.strftime("%Y-%m-%d")
    elif qr == "7d":
        df = (today - timedelta(days=6)).strftime("%Y-%m-%d"); dt = today.strftime("%Y-%m-%d")
    elif qr == "month":
        df = today.replace(day=1).strftime("%Y-%m-%d"); dt = today.strftime("%Y-%m-%d")
    elif qr == "clear":
        df = dt = ""
    return df, dt


@app.route("/orders")
@login_required
def orders():
    shop = request.args.get("shop", "All")
    status = request.args.get("status", "shipped")
    search = request.args.get("search", "").strip()
    df, dt = _order_filters()
    rows = db.list_orders(shop_id=shop, status=status, date_from=df or None,
                          date_to=dt or None, search=search or None)
    for r in rows:
        r["label"] = shop_label(r["shop_id"])
    shops = ["All"] + list(dict.fromkeys(list(SHOP_ALIASES.keys()) + engine.connected_shops()))
    statuses = ["All", "shipped", "dry", "skipped", "duplicate", "error"]
    total = len(rows)
    shipped_rows = [r for r in rows if r["status"] == "shipped"]
    sum_sales = sum(r["buyer_paid"] for r in shipped_rows)
    sum_income = sum(r["estimated_income"] for r in shipped_rows)
    return render_template_string(CSS + nav() + """
      <div class="wrap">
        <h2>Orders</h2>
        <form class="inline" method="get">
          <select name="shop">{% for x in shops %}<option value="{{x}}" {{ 'selected' if x==shop }}>{{ slabel(x) }}</option>{% endfor %}</select>
          <select name="status">{% for x in statuses %}<option {{ 'selected' if x==status }}>{{ x }}</option>{% endfor %}</select>
          <input type="date" name="date_from" value="{{ df }}">
          <input type="date" name="date_to" value="{{ dt }}">
          <input name="search" placeholder="order / buyer / product / keyword" value="{{ search }}">
          <button>Filter</button>
        </form>
        <div style="margin-bottom:12px">
          <a class="qr" href="/orders?range=today">Today</a>
          <a class="qr" href="/orders?range=7d">7 days</a>
          <a class="qr" href="/orders?range=month">This month</a>
          <a class="qr" href="/orders?range=clear">Clear</a>
          <a class="qr" href="/orders/export?{{ qs }}">⬇ Export CSV</a>
        </div>
        <table>
          <tr><th>Date</th><th>Time</th><th>Shop</th><th>Order ID</th><th>Buyer</th>
              <th>Product</th><th>Keyword</th><th>Gift</th><th>Paid</th><th>Income</th><th>Status</th></tr>
          {% for r in rows %}
          <tr>
            <td>{{ r.created_at[0:10] }}</td><td>{{ r.created_at[11:19] }}</td>
            <td>{{ r.label }}</td><td>{{ r.order_sn }}</td>
            <td>{{ r.buyer_name or r.buyer_id }}</td><td>{{ r.item_names }}</td>
            <td>{{ r.keywords }}</td><td>{{ r.has_gift }}</td>
            <td>{{ ('RM %.2f'|format(r.buyer_paid)) if r.buyer_paid else '' }}</td>
            <td>{{ ('RM %.2f'|format(r.estimated_income)) if r.estimated_income else '' }}</td>
            <td><span class="pill {{ {'shipped':'ship','dry':'dry','skipped':'skip','duplicate':'dup','error':'err'}.get(r.status,'dry') }}">{{ r.status }}</span></td>
          </tr>
          {% else %}<tr><td colspan=11 class="mut">No orders.</td></tr>{% endfor %}
        </table>
        <p class="mut" style="margin-top:10px">
          {{ total }} rows · {{ shipped_rows|length }} shipped ·
          Sales RM {{ '%.2f'|format(sum_sales) }} · Income RM {{ '%.2f'|format(sum_income) }}</p>
      </div>""", rows=rows, shops=shops, statuses=statuses, shop=shop, status=status,
        search=search, df=df, dt=dt, total=total, shipped_rows=shipped_rows,
        sum_sales=sum_sales, sum_income=sum_income, slabel=shop_label,
        qs=request.query_string.decode())


@app.route("/orders/export")
@login_required
def orders_export():
    shop = request.args.get("shop", "All")
    status = request.args.get("status", "shipped")
    search = request.args.get("search", "").strip()
    df, dt = _order_filters()
    rows = db.list_orders(shop_id=shop, status=status, date_from=df or None,
                          date_to=dt or None, search=search or None)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "time", "shop", "order_sn", "buyer_name", "buyer_id",
                "product", "keyword", "has_gift", "buyer_paid", "estimated_income", "status"])
    for r in rows:
        w.writerow([r["created_at"][0:10], r["created_at"][11:19], shop_label(r["shop_id"]),
                    r["order_sn"], r["buyer_name"], r["buyer_id"], r["item_names"],
                    r["keywords"], r["has_gift"], r["buyer_paid"], r["estimated_income"], r["status"]])
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=orders_{ts}.csv"})


# ---------------- stock ----------------
def _classify(available, recent_ship):
    """Return (pill_class, label). available=None => unlimited."""
    if available is None:
        return ("ok", "∞")
    if available <= 0:
        return ("empty", "EMPTY")
    if available < LOW:
        return ("low", "LOW")
    if recent_ship > 0 and recent_ship * BURN >= available:
        return ("burn", "BURN")
    return ("ok", "OK")


@app.route("/stock")
@login_required
def stock():
    levels = db.stock_levels()
    # today's shipped-per-keyword for the 3x burn rule
    today = datetime.now().strftime("%Y-%m-%d")
    recent = {}
    for o in db.list_orders(status="shipped", date_from=today, date_to=today):
        for kw in (o["keywords"] or "").split("+"):
            kw = kw.strip().lower()
            if kw:
                recent[kw] = recent.get(kw, 0) + 1

    limited, unlimited = [], []
    alerts = {"empty": [], "low": [], "burn": []}
    for r in levels:
        cls, lbl = _classify(r["available"], recent.get(r["keyword"], 0))
        r["cls"], r["lbl"] = cls, lbl
        if cls in alerts:
            alerts[cls].append(r["keyword"])
        (unlimited if r["mode"] == "unlimited" else limited).append(r)

    return render_template_string(CSS + nav() + """
      <div class="wrap">
        <h2>Stock</h2>
        {% if alerts.empty or alerts.low or alerts.burn %}
        <div class="panel">
          {% if alerts.empty %}<span class="pill empty">EMPTY ({{alerts.empty|length}})</span> {{ alerts.empty|join(', ') }}<br>{% endif %}
          {% if alerts.low %}<span class="pill low">LOW &lt;{{low}} ({{alerts.low|length}})</span> {{ alerts.low|join(', ') }}<br>{% endif %}
          {% if alerts.burn %}<span class="pill burn">BURN {{burn}}× ({{alerts.burn|length}})</span> {{ alerts.burn|join(', ') }}{% endif %}
        </div>
        {% else %}<div class="panel grn">✅ No stock issues.</div>{% endif %}

        <div class="panel">
          <b>Add stock</b>
          <form class="inline" method="post" action="/stock/add" style="margin-top:10px">
            <input name="keyword" placeholder="keyword e.g. amazon" required>
            <select name="mode"><option value="pool">pool (finite)</option><option value="unlimited">unlimited (reuse)</option></select>
            <textarea name="contents" rows="3" cols="46"
              placeholder="pool: one card per line.   unlimited: the single reusable message."></textarea>
            <button>Add</button>
          </form>
          <form class="inline" method="post" action="/stock/bulk" style="margin-top:4px">
            <input name="master" placeholder="master kw" required>
            <input name="aliases" placeholder="alias1, alias2, ..." size="30">
            <button class="btn2">Bulk alias → master</button>
          </form>
        </div>

        <h3>Limited (pool)</h3>
        <table>
          <tr><th>Keyword</th><th>Mode</th><th>Available</th><th>Shipped</th><th>Next paste</th><th>Status</th><th></th></tr>
          {% for r in limited %}
          <tr><td>{{ r.keyword }}</td><td class="mut">{{ r.mode }}</td>
              <td class="{{ 'red' if (r.available is not none and r.available < low) else 'grn' }}">{{ '∞' if r.available is none else r.available }}</td>
              <td class="mut">{{ r.shipped }}</td><td class="mut">{{ r.preview }}</td>
              <td><span class="pill {{ r.cls }}">{{ r.lbl }}</span></td>
              <td><form method="post" action="/stock/del" onsubmit="return confirm('Delete {{r.keyword}}?')">
                  <input type="hidden" name="keyword" value="{{ r.keyword }}">
                  <button class="btn2" style="padding:4px 10px">Del</button></form></td></tr>
          {% else %}<tr><td colspan=7 class="mut">No pool keywords.</td></tr>{% endfor %}
        </table>

        <h3>Unlimited (reused each order)</h3>
        <table>
          <tr><th>Keyword</th><th>Shipped</th><th>Message preview</th><th></th></tr>
          {% for r in unlimited %}
          <tr><td>{{ r.keyword }}</td><td class="mut">{{ r.shipped }}</td><td class="mut">{{ r.preview }}</td>
              <td><form method="post" action="/stock/del" onsubmit="return confirm('Delete {{r.keyword}}?')">
                  <input type="hidden" name="keyword" value="{{ r.keyword }}">
                  <button class="btn2" style="padding:4px 10px">Del</button></form></td></tr>
          {% else %}<tr><td colspan=4 class="mut">No unlimited keywords.</td></tr>{% endfor %}
        </table>
      </div>""", limited=limited, unlimited=unlimited, alerts=alerts, low=LOW, burn=BURN)


@app.route("/stock/add", methods=["POST"])
@login_required
def stock_add():
    kw = request.form.get("keyword", "").strip()
    mode = request.form.get("mode", "pool")
    raw = request.form.get("contents", "")
    if kw:
        if mode == "unlimited":
            db.set_keyword(kw, mode="unlimited", message=raw.strip())
        else:
            lines = [l for l in raw.splitlines() if l.strip()]
            if lines:
                db.add_stock(kw, lines, mode="pool")
    return redirect(url_for("stock"))


@app.route("/stock/bulk", methods=["POST"])
@login_required
def stock_bulk():
    master = request.form.get("master", "").strip().lower()
    aliases = [a.strip().lower() for a in request.form.get("aliases", "").replace("\n", ",").split(",") if a.strip()]
    if master:
        db.set_keyword(master, mode="pool")
        for a in aliases:
            db.set_keyword(a, mode="alias", link=master)
    return redirect(url_for("stock"))


@app.route("/stock/del", methods=["POST"])
@login_required
def stock_del():
    kw = request.form.get("keyword", "").strip()
    if kw:
        db.delete_keyword(kw)
    return redirect(url_for("stock"))


# ---------------- shops (authorize / manage) ----------------
@app.route("/shops")
@login_required
def shops():
    rows = engine.shops_status()
    for r in rows:
        r["label"] = shop_label(r["shop_id"])
    return render_template_string(CSS + nav() + """
      <div class="wrap">
        <h2>Shops</h2>
        <div class="panel">
          <b>Authorize a new shop</b>
          <p class="mut">Opens Shopee's consent page. Log in with that shop's seller
             account and approve — the token is stored automatically. ({{ env }} environment)</p>
          <a class="qr" style="background:#5b2e8c;color:#fff;border:0;padding:9px 16px"
             href="/connect">➕ Authorize a shop</a>
        </div>

        <table>
          <tr><th>Shop</th><th>Token</th><th>Expires in</th><th>Auto-refresh</th><th></th></tr>
          {% for r in rows %}
          <tr>
            <td>{{ r.label }}</td>
            <td><span class="pill {{ 'ship' if r.valid else 'err' }}">{{ 'valid' if r.valid else 'expired' }}</span></td>
            <td class="mut">{{ r.expires_in_min }} min</td>
            <td class="mut">{{ 'yes' if r.has_refresh else 'no' }}</td>
            <td><form method="post" action="/shops/disconnect" onsubmit="return confirm('Disconnect {{ r.label }}?')">
                <input type="hidden" name="shop_id" value="{{ r.shop_id }}">
                <button class="btn2" style="padding:4px 10px">Disconnect</button></form></td>
          </tr>
          {% else %}<tr><td colspan=5 class="mut">No shops connected yet — click Authorize above.</td></tr>{% endfor %}
        </table>
        <p class="mut" style="margin-top:10px">Access tokens last 4h and auto-refresh.
           Shop authorization itself expires after up to 365 days — re-authorize here when it does.</p>
      </div>""", rows=rows, env=engine.env)


@app.route("/shops/disconnect", methods=["POST"])
@login_required
def shops_disconnect():
    sid = request.form.get("shop_id", "").strip()
    if sid:
        engine.remove_shop(sid)
    return redirect(url_for("shops"))


# ---------------- ops ----------------
@app.route("/connect")
def connect():
    try:
        return redirect(engine.client.auth_url())
    except Exception as e:
        return f"Failed to build auth URL: {e}", 500


@app.route("/shopee/callback")
def callback():
    code = request.args.get("code", ""); shop_id = request.args.get("shop_id", "")
    if not code or not shop_id:
        return "Missing code or shop_id. " + request.query_string.decode(), 400
    try:
        resp = engine.client.get_token(code, shop_id)
        engine.save_shop_token(shop_id, resp)
        return f"<h2>✅ Shop {shop_id} connected!</h2><p><a href='/'>← dashboard</a></p>"
    except ShopeeError as e:
        return f"<h2>❌ Token exchange failed</h2><pre>{e}</pre>", 500


@app.route("/run")
def run():
    if RUN_KEY and request.args.get("key") != RUN_KEY:
        return jsonify({"error": "bad key"}), 403
    shop_id = request.args.get("shop_id"); only = request.args.get("order")
    limit = request.args.get("limit"); limit = int(limit) if (limit and limit.isdigit()) else None
    try:
        result = engine.poll_once(shop_id=shop_id, limit=limit, only=only)
        return jsonify({"ok": True, "result": result, "diag": engine.diag()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "connected": engine.is_connected()})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
