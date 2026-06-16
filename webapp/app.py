# -*- coding: utf-8 -*-
"""
Flask web app: OAuth connect flow + on-demand poll endpoint + dashboard.

Routes:
  GET  /                  landing
  GET  /connect           -> redirect to Shopee seller-consent page
  GET  /shopee/callback   Shopee redirects here with ?code=&shop_id= ; we
                          exchange for tokens and store them
  GET  /run?key=RUN_KEY   poll + ship one batch (cron-job.org hits this)
                          optional: &shop_id= &limit= &order=
  GET  /healthz           JSON status
  GET  /diag              JSON diagnostics (connected, mode, counts, last error)

Free Render note: the dyno spins down when idle, killing any background
thread — so polling lives in /run, called every 5 min by cron-job.org.
That also keeps the app awake.
"""

import os
import sys
from pathlib import Path
from flask import Flask, request, redirect, jsonify, render_template_string

# make sibling modules importable (core.py, shopee_client.py at repo root)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import Engine
from shopee_client import ShopeeError

app = Flask(__name__)
engine = Engine()

RUN_KEY = os.environ.get("RUN_KEY", "")

LANDING = """
<!doctype html><meta charset="utf-8">
<title>Shopee Auto-Fulfill</title>
<body style="font-family:system-ui;max-width:640px;margin:60px auto;padding:0 20px">
<h1>🛍 Shopee Auto-Fulfill</h1>
<p>Status: <b>{{ 'CONNECTED' if connected else 'NOT CONNECTED' }}</b>
   &nbsp;|&nbsp; Mode: <b>{{ mode }}</b>
   &nbsp;|&nbsp; Env: <b>{{ env }}</b></p>
<p>Connected shops: {{ shops }}</p>
<p>
  <a href="/connect">➕ Authorize a shop</a> &nbsp;·&nbsp;
  <a href="/diag">🔎 Diagnostics</a> &nbsp;·&nbsp;
  <a href="/run?key={{ runkey }}">▶ Run once</a>
</p>
<h3>Recent activity</h3>
<pre style="background:#f5f5f5;padding:12px;border-radius:8px;max-height:360px;overflow:auto">{{ activity }}</pre>
</body>
"""


@app.route("/")
def landing():
    d = engine.diag()
    return render_template_string(
        LANDING,
        connected=d["connected"], mode=d["mode"], env=d["env"],
        shops=", ".join(d["shops"]) or "(none)",
        runkey=RUN_KEY,
        activity="\n".join(engine.activity) or "(nothing yet)",
    )


@app.route("/connect")
def connect():
    """Send the seller to Shopee's consent page."""
    try:
        return redirect(engine.client.auth_url())
    except Exception as e:
        return f"Failed to build auth URL: {e}", 500


@app.route("/shopee/callback")
def callback():
    """Shopee redirects here after consent with ?code=&shop_id=."""
    code = request.args.get("code", "")
    shop_id = request.args.get("shop_id", "")
    if not code or not shop_id:
        return ("Missing code or shop_id. Full query: "
                + request.query_string.decode()), 400
    try:
        resp = engine.client.get_token(code, shop_id)
        engine.save_shop_token(shop_id, resp)
        return (f"<h2>✅ Shop {shop_id} connected!</h2>"
                f"<p>access_token stored. You can close this tab.</p>"
                f"<p><a href='/'>← back</a></p>")
    except ShopeeError as e:
        return f"<h2>❌ Token exchange failed</h2><pre>{e}</pre>", 500


@app.route("/run")
def run():
    """Poll + ship one batch. Auth via ?key=RUN_KEY."""
    if RUN_KEY and request.args.get("key") != RUN_KEY:
        return jsonify({"error": "bad key"}), 403
    shop_id = request.args.get("shop_id")
    only = request.args.get("order")  # process ONE order (safe for testing)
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
def diag():
    return jsonify(engine.diag())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
