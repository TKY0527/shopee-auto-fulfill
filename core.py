# -*- coding: utf-8 -*-
"""
Fulfillment engine: poll READY_TO_SHIP orders, deliver content via chat,
ship via non_integrated channel. Per-shop tokens with auto-refresh.

Today's scope (sandbox): order -> ship works end to end.
Chat delivery (send_*) is wired but only fires when CHAT_ENABLED=true
(flip on after the Chat API whitelist is approved).

Token / state persistence is file-based under DATA_DIR. On Render's free
tier the disk is ephemeral (lost on restart) — fine for sandbox testing;
for production, point DATA_DIR at a Render persistent disk or move to a DB.
"""

import os
import json
import time
import threading
import tempfile
import unicodedata
from pathlib import Path

from shopee_client import ShopeeClient, ShopeeError


def _norm(s):
    """NFKD + lowercase so 'amazon' matches '𝔸𝕄𝔸ℤ𝕆ℕ', 'AMAZON', etc."""
    return unicodedata.normalize("NFKD", s or "").lower().strip()


class Engine:
    def __init__(self):
        self.partner_id = os.environ.get("PARTNER_ID", "")
        self.partner_key = os.environ.get("PARTNER_KEY", "")
        self.env = os.environ.get("SHOPEE_ENV", "sandbox")
        self.redirect_url = os.environ.get("REDIRECT_URL", "")
        self.dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
        self.chat_enabled = os.environ.get("CHAT_ENABLED", "false").lower() == "true"
        self.lookback_days = int(os.environ.get("POLL_LOOKBACK_DAYS", "15"))

        # Resolve a writable data dir. If DATA_DIR is unset or points at a
        # non-writable path (e.g. /var/data on Render free tier with no disk),
        # fall back to a temp dir so the app ALWAYS boots.
        requested = os.environ.get("DATA_DIR", "").strip() or "./data"
        self.data_dir = Path(requested)
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            # confirm writable
            _probe = self.data_dir / ".write_test"
            _probe.write_text("ok", encoding="utf-8")
            _probe.unlink()
        except Exception:
            self.data_dir = Path(tempfile.gettempdir()) / "shopee_fulfill_data"
            self.data_dir.mkdir(parents=True, exist_ok=True)

        self.client = ShopeeClient(
            partner_id=self.partner_id or 0,
            partner_key=self.partner_key or "x",
            redirect_url=self.redirect_url,
            env=self.env,
        )

        self._lock = threading.RLock()
        self.tokens = self._load("tokens.json", {})        # shop_id -> {access_token, refresh_token, expire_at}
        self.delivered = set(self._load("delivered.json", []))  # order_sn already messaged
        self.processed = set(self._load("processed.json", []))  # order_sn already shipped
        self.products = self._load_products()
        self.last_error = ""
        self.stats = {"fulfilled": 0, "skipped": 0, "errors": 0, "last_run": None}
        self.activity = []  # recent log lines (capped)

    # ---------- persistence ----------
    def _path(self, name):
        return self.data_dir / name

    def _load(self, name, default):
        try:
            p = self._path(name)
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
        return default

    def _save(self, name, obj):
        try:
            tmp = self._path(name + ".tmp")
            tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path(name))
        except Exception as e:
            self._log(f"save {name} failed: {e}")

    def _load_products(self):
        # PRODUCTS_JSON env (inline) takes priority, else products.json file.
        raw = os.environ.get("PRODUCTS_JSON", "").strip()
        if raw:
            try:
                return json.loads(raw)
            except Exception:
                pass
        return self._load_file_products()

    def _load_file_products(self):
        try:
            p = Path("products.json")
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _log(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.activity.insert(0, line)
        self.activity = self.activity[:100]
        print(line, flush=True)

    # ---------- connection / tokens ----------
    def connected_shops(self):
        return list(self.tokens.keys())

    def is_connected(self):
        return bool(self.tokens)

    def save_shop_token(self, shop_id, token_resp):
        """Store tokens for a shop after get_token / refresh."""
        with self._lock:
            self.tokens[str(shop_id)] = {
                "access_token": token_resp.get("access_token", ""),
                "refresh_token": token_resp.get("refresh_token", ""),
                "expire_at": int(time.time()) + int(token_resp.get("expire_in", 14400)) - 300,  # 5 min safety
            }
            self._save("tokens.json", self.tokens)
        self._log(f"token saved for shop {shop_id}")

    def _valid_access_token(self, shop_id):
        """Return a non-expired access token, refreshing (and rotating the
        refresh token) if needed. None if the shop isn't connected."""
        with self._lock:
            t = self.tokens.get(str(shop_id))
            if not t:
                return None
            if int(time.time()) < t.get("expire_at", 0):
                return t["access_token"]
            # expired -> refresh
            try:
                resp = self.client.refresh_token(t["refresh_token"], shop_id)
                # rotation: persist the NEW refresh_token
                self.save_shop_token(shop_id, resp)
                return self.tokens[str(shop_id)]["access_token"]
            except ShopeeError as e:
                self._log(f"refresh failed shop {shop_id}: {e}")
                self.last_error = f"refresh shop {shop_id}: {e}"
                return None

    # ---------- product matching ----------
    def content_for_item(self, item):
        """Resolve the chat content (link/credentials) for one order item.
        Tries SKU, exact name, then normalized-name contains. Returns str or None."""
        name = item.get("item_name", "")
        sku = item.get("item_sku", "") or item.get("model_sku", "")
        if sku and sku in self.products:
            return self._fmt(self.products[sku])
        if name in self.products:
            return self._fmt(self.products[name])
        n = _norm(name)
        for key, val in self.products.items():
            if key.startswith("_"):
                continue
            if _norm(key) and _norm(key) in n:
                return self._fmt(val)
        return self.products.get("_default")

    def _fmt(self, val):
        if isinstance(val, list):
            return "\n".join(str(v) for v in val)
        return str(val)

    # ---------- main loop ----------
    def poll_once(self, shop_id=None, limit=None, only=None):
        """Process one batch. shop_id=None -> all connected shops."""
        shops = [str(shop_id)] if shop_id else self.connected_shops()
        if not shops:
            self.last_error = "no connected shops — authorize at /connect"
            self._log(self.last_error)
            return {"fulfilled": 0, "skipped": 0, "errors": 0, "detail": "not connected"}

        run = {"fulfilled": 0, "skipped": 0, "errors": 0, "shops": {}}
        for sid in shops:
            run["shops"][sid] = self._poll_shop(sid, limit=limit, only=only, agg=run)
        self.stats["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        for k in ("fulfilled", "skipped", "errors"):
            self.stats[k] += run[k]
        return run

    def _poll_shop(self, shop_id, limit, only, agg):
        token = self._valid_access_token(shop_id)
        if not token:
            agg["errors"] += 1
            return {"error": "no valid token"}
        try:
            if only:
                order_sns = [only]
            else:
                order_sns = self.client.get_order_list(
                    token, shop_id, "READY_TO_SHIP", self.lookback_days
                )
            if limit:
                order_sns = order_sns[:limit]
            self._log(f"shop {shop_id}: {len(order_sns)} READY_TO_SHIP")
            res = {"found": len(order_sns), "fulfilled": 0, "skipped": 0, "errors": 0}
            for sn in order_sns:
                try:
                    ok = self.handle_order(shop_id, sn, token)
                    if ok == "fulfilled":
                        res["fulfilled"] += 1; agg["fulfilled"] += 1
                    elif ok == "skipped":
                        res["skipped"] += 1; agg["skipped"] += 1
                except ShopeeError as e:
                    res["errors"] += 1; agg["errors"] += 1
                    self.last_error = f"{sn}: {e}"
                    self._log(f"  ERROR {sn}: {e}")
                time.sleep(1.5)  # throttle to avoid rate-limit
            return res
        except ShopeeError as e:
            agg["errors"] += 1
            self.last_error = f"shop {shop_id}: {e}"
            self._log(self.last_error)
            return {"error": str(e)}

    def handle_order(self, shop_id, order_sn, token):
        if order_sn in self.processed:
            return "already"

        detail_list = self.client.get_order_detail(token, shop_id, [order_sn])
        if not detail_list:
            self._log(f"  {order_sn}: no detail")
            return "skipped"
        order = detail_list[0]
        buyer_id = order.get("buyer_user_id")
        items = order.get("item_list", [])

        # ----- deliver content via chat (only if enabled + not already delivered) -----
        if self.chat_enabled and order_sn not in self.delivered and buyer_id:
            blocks = []
            for it in items:
                c = self.content_for_item(it)
                if c:
                    blocks.append(f"{it.get('item_name','')[:50]}\n{c}")
            if blocks:
                msg = ("Here is your product:\n\n" + "\n\n".join(blocks) +
                       f"\n\nThank you for your purchase!\n(Order #{order_sn})")
                if self.dry_run:
                    self._log(f"  DRY: would chat buyer {buyer_id} for {order_sn} ({len(blocks)} item)")
                else:
                    self.client.send_order_message(token, shop_id, buyer_id, order_sn)
                    time.sleep(0.5)
                    self.client.send_message(token, shop_id, buyer_id, msg)
                # mark delivered immediately (before ship) so a ship failure
                # never re-triggers a duplicate chat
                self.delivered.add(order_sn)
                self._save("delivered.json", list(self.delivered))

        # ----- ship (the autoship core — works in sandbox today) -----
        param = self.client.get_shipping_parameter(token, shop_id, order_sn)
        info = param.get("info_needed", {})
        if "non_integrated" not in info:
            self._log(f"  {order_sn}: non_integrated not offered — info={list(info.keys())}")
            return "skipped"

        if self.dry_run:
            self._log(f"  DRY: would ship {order_sn} (non_integrated, needs={info.get('non_integrated')})")
            return "fulfilled"

        # If Shopee wants a tracking_no for non_integrated, any string works for virtual goods
        needs = info.get("non_integrated", []) or []
        tn = f"VG{int(time.time())}" if any("track" in str(x).lower() for x in needs) else ""
        self.client.ship_order(token, shop_id, order_sn, tracking_number=tn)
        self.processed.add(order_sn)
        self._save("processed.json", list(self.processed))
        self._log(f"  SHIPPED {order_sn}")
        return "fulfilled"

    # ---------- diagnostics ----------
    def diag(self):
        return {
            "connected": self.is_connected(),
            "shops": self.connected_shops(),
            "env": self.env,
            "mode": "DRY_RUN" if self.dry_run else "LIVE",
            "chat_enabled": self.chat_enabled,
            "products": len(self.products),
            "stats": self.stats,
            "last_error": self.last_error,
        }
