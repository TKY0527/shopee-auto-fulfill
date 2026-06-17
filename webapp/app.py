# -*- coding: utf-8 -*-
"""
Flask web app — the cloud control panel (web version of the old tkinter UI).

Public/ops:
  GET  /healthz              JSON status
  GET  /run?key=RUN_KEY      poll + ship one batch (cron-job.org hits this)
  GET  /connect              -> Shopee seller-consent
  GET  /shopee/callback      OAuth callback -> store tokens

Login-protected (password = DASHBOARD_PASSWORD):
  GET  /login  /logout
  GET  /                     Dashboard (revenue, orders, per-shop, hourly)
  GET  /orders               Orders table + filters
  GET  /stock                Stock pool levels + alerts + restock
  POST /stock/add            Add cards to a keyword's pool
  GET  /diag                 JSON diagnostics
"""

import os
import sys
import functools
from pathlib import Path
from datetime import datetime
from flask import (Flask, request, redirect, jsonify, session,
                   render_template_string, url_for, flash)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db
from core import Engine
from shopee_client import ShopeeError

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
engine = Engine()

RUN_KEY = os.environ.get("RUN_KEY", "")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "admin")
LOW_STOCK = int(os.environ.get("LOW_STOCK_THRESHOLD", "20"))

# ---------------- auth ----------------
def login_required(fn):
    @functools.wraps(fn)
    def wrap(*a, **k):
        if not session.get("auth"):
            return redirect(url_for("login"))
        return fn(*a, **k)
    return wrap


BASE_CSS = """
<style>
  *{box-sizing:border-box} body{font-family:system-ui,Segoe UI,Arial;margin:0;background:#f6f7f9;color:#1c2330}
  .top{background:#5b2e8c;color:#fff;padding:12px 20px;display:flex;gap:18px;align-items:center}
  .top a{color:#fff;text-decoration:none;opacity:.85;font-weight:600} .top a:hover{opacity:1}
  .top .sp{flex:1}
  .wrap{max-width:1100px;margin:22px auto;padding:0 18px}
  .cards{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:18px}
  .card{background:#fff;border-radius:12px;padding:18px 22px;box-shadow:0 1px 4px rgba(0,0,0,.06);flex:1;min-width:160px}
  .card .n{font-size:30px;font-weight:700} .card .l{color:#7a8699;font-size:13px;margin-top:4px}
  table{width:100%;border-collapse:collapse;background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 1px 4px rgba(0,0,0,.06)}
  th,td{padding:10px 12px;text-align:left;border-bottom:1px solid #eef0f3;font-size:13px}
  th{background:#fafbfc;color:#7a8699;font-weight:600}
  .pill{padding:2px 9px;border-radius:20px;font-size:12px;font-weight:600}
  .ship{background:#e3f6e9;color:#1a7f4b} .dry{background:#eef;color:#456}
  .skip{background:#fff3d6;color:#9a6a00} .err{background:#fde3e3;color:#c0392b} .dup{background:#eee;color:#666}
  .low{color:#c0392b;font-weight:700} .ok{color:#1a7f4b;font-weight:700}
  input,select,textarea{padding:8px 10px;border:1px solid #d4d9e0;border-radius:8px;font-size:14px}
  button{background:#5b2e8c;color:#fff;border:0;padding:9px 16px;border-radius:8px;font-weight:600;cursor:pointer}
  .bar{height:14px;background:#5b2e8c;border-radius:3px;display:inline-block;vertical-align:middle}
  h2{margin:6px 0 14px} .muted{color:#7a8699}
  form.inline{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:14px}
</style>
"""

NAV = """
<div class="top">
  <b>🛍 Shopee Fulfill</b>
  <a href="/">Dashboard</a><a href="/orders">Orders</a><a href="/stock">Stock</a>
  <span class="sp"></span>
  <span style="opacity:.8">{{ mode }} · {{ env }} · {{ 'connected' if connected else 'NOT connected' }}</span>
  <a href="/logout">Logout</a>
</div>
"""


def nav():
    d = engine.diag()
    return render_template_string(NAV, mode=d["mode"], env=d["env"], connected=d["connected"])


# ---------------- login ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if request.form.get("password") == DASHBOARD_PASSWORD:
            session["auth"] = True
            return redirect(url_for("dashboard"))
        return render_template_string(BASE_CSS + """
            <div class="wrap"><h2>Login</h2><p class="low">Wrong password.</p>
            <form method="post" class="inline">
              <input type="password" name="password" placeholder="Password" autofocus>
              <button>Login</button></form></div>""")
    return render_template_string(BASE_CSS + """
        <div class="wrap" style="max-width:420px;margin-top:80px">
          <h2>🛍 Shopee Fulfill</h2>
          <form method="post" class="inline">
            <input type="password" name="password" placeholder="Password" autofocus>
            <button>Login</button></form></div>""")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------- dashboard ----------------
@app.route("/")
@login_required
def dashboard():
    s = db.revenue_stats()
    max_hr = max([h["orders"] for h in s["per_hour"].values()] + [1])
    hours = [(hh, s["per_hour"][hh]) for hh in range(24) if s["per_hour"][hh]["orders"] > 0]
    return render_template_string(BASE_CSS + nav() + """
      <div class="wrap">
        <h2>Dashboard · {{ s.day }}</h2>
        <div class="cards">
          <div class="card"><div class="n">{{ s.total_orders }}</div><div class="l">Orders today</div></div>
          <div class="card"><div class="n">RM {{ '%.2f'|format(s.total_rev) }}</div><div class="l">Revenue today</div></div>
          <div class="card"><div class="n">{{ s.per_shop|length }}</div><div class="l">Active shops</div></div>
        </div>

        <div class="card" style="margin-bottom:18px">
          <b>By shop</b>
          <table style="box-shadow:none;margin-top:8px">
            <tr><th>Shop ID</th><th>Orders</th><th>Revenue</th></tr>
            {% for sh,v in s.per_shop.items() %}
            <tr><td>{{ sh }}</td><td>{{ v.orders }}</td><td>RM {{ '%.2f'|format(v.rev) }}</td></tr>
            {% else %}<tr><td colspan=3 class="muted">No shipped orders today yet.</td></tr>{% endfor %}
          </table>
        </div>

        <div class="card">
          <b>By hour</b>
          <table style="box-shadow:none;margin-top:8px">
            {% for hh,v in hours %}
            <tr><td style="width:60px">{{ '%02d'|format(hh) }}:00</td>
                <td style="width:60px">{{ v.orders }}</td>
                <td><span class="bar" style="width:{{ (v.orders / max_hr * 400)|int }}px"></span></td></tr>
            {% else %}<tr><td class="muted">No orders yet.</td></tr>{% endfor %}
          </table>
        </div>
      </div>""", s=s, hours=hours, max_hr=max_hr)


# ---------------- orders ----------------
@app.route("/orders")
@login_required
def orders():
    shop = request.args.get("shop", "All")
    status = request.args.get("status", "All")
    search = request.args.get("search", "").strip()
    rows = db.list_orders(shop_id=shop, status=status, search=search or None)
    shops = ["All"] + engine.connected_shops()
    statuses = ["All", "shipped", "dry", "skipped", "error", "duplicate"]
    return render_template_string(BASE_CSS + nav() + """
      <div class="wrap">
        <h2>Orders ({{ rows|length }})</h2>
        <form class="inline" method="get">
          <select name="shop">{% for x in shops %}<option {{ 'selected' if x==shop }}>{{ x }}</option>{% endfor %}</select>
          <select name="status">{% for x in statuses %}<option {{ 'selected' if x==status }}>{{ x }}</option>{% endfor %}</select>
          <input name="search" placeholder="order / buyer / product" value="{{ search }}">
          <button>Filter</button>
        </form>
        <table>
          <tr><th>Time</th><th>Order SN</th><th>Shop</th><th>Buyer</th><th>Product</th><th>Amount</th><th>Status</th></tr>
          {% for r in rows %}
          <tr>
            <td>{{ r.created_at[5:16].replace('T',' ') }}</td>
            <td>{{ r.order_sn }}</td><td>{{ r.shop_id }}</td>
            <td>{{ r.buyer_name or r.buyer_id }}</td>
            <td>{{ r.item_names }}</td>
            <td>RM {{ '%.2f'|format(r.amount) }}</td>
            <td><span class="pill {{ {'shipped':'ship','dry':'dry','skipped':'skip','error':'err','duplicate':'dup'}.get(r.status,'dry') }}">{{ r.status }}</span></td>
          </tr>
          {% else %}<tr><td colspan=7 class="muted">No orders.</td></tr>{% endfor %}
        </table>
      </div>""", rows=rows, shops=shops, statuses=statuses, shop=shop, status=status, search=search)


# ---------------- stock ----------------
@app.route("/stock")
@login_required
def stock():
    levels = db.stock_levels()
    return render_template_string(BASE_CSS + nav() + """
      <div class="wrap">
        <h2>Stock pool</h2>
        <div class="card" style="margin-bottom:18px">
          <b>Add stock</b>
          <form class="inline" method="post" action="/stock/add" style="margin-top:10px">
            <input name="keyword" placeholder="keyword (e.g. amazon)" required>
            <textarea name="contents" rows="4" cols="50"
              placeholder="one card per line — each line is one deliverable card/account"></textarea>
            <button>Add to pool</button>
          </form>
          <div class="muted">Each line becomes one available card. Stock-left = lines not yet used.</div>
        </div>

        <table>
          <tr><th>Keyword</th><th>Available</th><th>Used</th><th>Status</th></tr>
          {% for r in levels %}
          <tr>
            <td>{{ r.keyword }}</td>
            <td class="{{ 'low' if (r.available or 0) < low else 'ok' }}">{{ r.available or 0 }}</td>
            <td class="muted">{{ r.used or 0 }}</td>
            <td>{% if (r.available or 0) == 0 %}<span class="pill err">EMPTY</span>
                {% elif (r.available or 0) < low %}<span class="pill skip">LOW</span>
                {% else %}<span class="pill ship">OK</span>{% endif %}</td>
          </tr>
          {% else %}<tr><td colspan=4 class="muted">No stock yet — add some above.</td></tr>{% endfor %}
        </table>
      </div>""", levels=levels, low=LOW_STOCK)


@app.route("/stock/add", methods=["POST"])
@login_required
def stock_add():
    kw = request.form.get("keyword", "").strip()
    contents = [l for l in request.form.get("contents", "").splitlines() if l.strip()]
    if kw and contents:
        db.add_stock(kw, contents)
    return redirect(url_for("stock"))


# ---------------- ops (no login) ----------------
@app.route("/connect")
def connect():
    try:
        return redirect(engine.client.auth_url())
    except Exception as e:
        return f"Failed to build auth URL: {e}", 500


@app.route("/shopee/callback")
def callback():
    code = request.args.get("code", "")
    shop_id = request.args.get("shop_id", "")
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
    shop_id = request.args.get("shop_id")
    only = request.args.get("order")
    limit = request.args.get("limit")
    limit = int(limit) if (limit and limit.isdigit()) else None
    try:
        result = engine.poll_once(shop_id=shop_id, limit=limit, only=only)
        return jsonify({"ok": True, "result": result, "diag": engine.diag()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "connected": engine.is_connected()})


@app.route("/diag")
@login_required
def diag():
    return jsonify(engine.diag())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
