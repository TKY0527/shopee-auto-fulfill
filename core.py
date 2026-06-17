# -*- coding: utf-8 -*-
"""
Fulfillment engine: poll READY_TO_SHIP orders, deliver content via chat,
ship via non_integrated channel. Per-shop tokens with auto-refresh.

Data lives in SQLite (db.py): orders log (revenue/buyer/status) + stock pool.
Tokens persist as a small JSON under DATA_DIR.

Chat delivery fires only when CHAT_ENABLED=true (flip on after Chat API
whitelist approval). Until then, order->ship still works.
"""

import os
import json
import time
import threading
import tempfile
import unicodedata
from pathlib import Path
from datetime import datetime

import db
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

        # Writable data dir (persistent disk on Render Starter; temp fallback)
        requested = os.environ.get("DATA_DIR", "").strip() or "./data"
        self.data_dir = Path(requested)
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            probe = self.data_dir / ".w"; probe.write_text("ok", encoding="utf-8"); probe.unlink()
        except Exception:
            self.data_dir = Path(tempfile.gettempdir()) / "shopee_fulfill_data"
            self.data_dir.mkdir(parents=True, exist_ok=True)

        db.init_db()

        self.client = ShopeeClient(
            partner_id=self.partner_id or 0,
            partner_key=self.partner_key or "x",
            redirect_url=self.redirect_url,
            env=self.env,
        )

        self._lock = threading.RLock()
        self.tokens = self._load("tokens.json", {})
        self.last_error = ""
        self.stats = {"fulfilled": 0, "skipped": 0, "errors": 0, "last_run": None}
        self.activity = []

    # ---------- token persistence ----------
    def _path(self, name): return self.data_dir / name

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

    def _log(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.activity.insert(0, line)
        self.activity = self.activity[:100]
        print(line, flush=True)

    # ---------- connection / tokens ----------
    def connected_shops(self): return list(self.tokens.keys())
    def is_connected(self): return bool(self.tokens)

    def shops_status(self):
        """Per-shop token status for the Shops page."""
        now = int(time.time())
        out = []
        for sid, t in self.tokens.items():
            exp = t.get("expire_at", 0)
            out.append({
                "shop_id": sid,
                "valid": now < exp,
                "expires_in_min": max(0, (exp - now) // 60),
                "has_refresh": bool(t.get("refresh_token")),
            })
        return out

    def remove_shop(self, shop_id):
        with self._lock:
            if str(shop_id) in self.tokens:
                self.tokens.pop(str(shop_id), None)
                self._save("tokens.json", self.tokens)
                self._log(f"disconnected shop {shop_id}")
                return True
        return False

    def save_shop_token(self, shop_id, token_resp):
        with self._lock:
            self.tokens[str(shop_id)] = {
                "access_token": token_resp.get("access_token", ""),
                "refresh_token": token_resp.get("refresh_token", ""),
                "expire_at": int(time.time()) + int(token_resp.get("expire_in", 14400)) - 300,
            }
            self._save("tokens.json", self.tokens)
        self._log(f"token saved for shop {shop_id}")

    def _valid_access_token(self, shop_id):
        with self._lock:
            t = self.tokens.get(str(shop_id))
            if not t:
                return None
            if int(time.time()) < t.get("expire_at", 0):
                return t["access_token"]
            try:
                resp = self.client.refresh_token(t["refresh_token"], shop_id)
                self.save_shop_token(shop_id, resp)
                return self.tokens[str(shop_id)]["access_token"]
            except ShopeeError as e:
                self._log(f"refresh failed shop {shop_id}: {e}")
                self.last_error = f"refresh shop {shop_id}: {e}"
                return None

    # ---------- keyword matching (against DB stock keywords) ----------
    def match_keyword(self, item_name):
        """Find which stock keyword matches this product name (NFKD substring)."""
        n = _norm(item_name)
        for kw in db.all_keywords():
            if kw and _norm(kw) in n:
                return kw
        return None

    # ---------- main loop ----------
    def poll_once(self, shop_id=None, limit=None, only=None):
        shops = [str(shop_id)] if shop_id else self.connected_shops()
        if not shops:
            self.last_error = "no connected shops — authorize at /connect"
            self._log(self.last_error)
            return {"fulfilled": 0, "skipped": 0, "errors": 0, "detail": "not connected"}
        run = {"fulfilled": 0, "skipped": 0, "errors": 0, "shops": {}}
        for sid in shops:
            run["shops"][sid] = self._poll_shop(sid, limit, only, run)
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
            order_sns = [only] if only else self.client.get_order_list(
                token, shop_id, "READY_TO_SHIP", self.lookback_days)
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
                time.sleep(1.5)
            return res
        except ShopeeError as e:
            agg["errors"] += 1
            self.last_error = f"shop {shop_id}: {e}"
            self._log(self.last_error)
            return {"error": str(e)}

    def handle_order(self, shop_id, order_sn, token):
        detail = self.client.get_order_detail(token, shop_id, [order_sn])
        if not detail:
            self._log(f"  {order_sn}: no detail")
            return "skipped"
        order = detail[0]
        buyer_id = order.get("buyer_user_id")
        buyer_name = order.get("buyer_username", "")
        items = order.get("item_list", [])
        buyer_paid = order.get("total_amount", 0) or 0

        # buyer / address (may be masked depending on data-access tier)
        addr = order.get("recipient_address", {}) or {}
        phone = addr.get("phone", "")
        full_addr = addr.get("full_address", "")

        # gift detection: any zero-priced item, or item name flagged "gift"
        def _price(it):
            return it.get("model_discounted_price", it.get("item_price", 0)) or 0
        has_gift = "Yes" if any(_price(it) == 0 or "gift" in _norm(it.get("item_name", ""))
                                for it in items) else "No"
        item_names = " + ".join(it.get("item_name", "")[:40] for it in items)

        # dedup — record as duplicate so it shows on the Orders page
        if db.order_exists(order_sn):
            db.record_order(order_sn, shop_id, buyer_id, buyer_name, item_names,
                            "", buyer_paid, 0, "duplicate", has_gift, phone, full_addr)
            return "already"

        # ----- match keywords (alias-aware) + pull stock content -----
        matched_kws, contents = [], []
        for it in items:
            kw = self.match_keyword(it.get("item_name", ""))
            if not kw:
                continue
            matched_kws.append(kw)
            if self.chat_enabled:
                card = db.take_content(kw)   # pool decrement OR unlimited message OR alias->master
                if card:
                    contents.append((it.get("item_name", "")[:40], card))
                else:
                    self._log(f"  ⚠ {order_sn}: '{kw}' pool EMPTY")

        # ----- deliver via chat (only if enabled) -----
        if self.chat_enabled and contents and buyer_id:
            msg = ("Here is your product:\n\n" +
                   "\n\n".join(f"{n}\n{c}" for n, c in contents) +
                   f"\n\nThank you for your purchase!\n(Order #{order_sn})")
            if self.dry_run:
                self._log(f"  DRY: would chat buyer {buyer_id} ({len(contents)} item)")
            else:
                self.client.send_order_message(token, shop_id, buyer_id, order_sn)
                time.sleep(0.5)
                self.client.send_message(token, shop_id, buyer_id, msg)
            for _, card in contents:
                db.mark_card_order(card, order_sn)

        # ----- estimated income (escrow, best-effort) -----
        est_income = 0
        try:
            esc = self.client.get_escrow_detail(token, shop_id, order_sn)
            oi = esc.get("order_income", {}) if isinstance(esc, dict) else {}
            est_income = oi.get("escrow_amount", esc.get("escrow_amount", 0)) or 0
        except Exception:
            pass

        kw_str = "+".join(matched_kws)

        # ----- ship via non_integrated -----
        param = self.client.get_shipping_parameter(token, shop_id, order_sn)
        info = param.get("info_needed", {})
        if "non_integrated" not in info:
            self._log(f"  {order_sn}: non_integrated not offered — info={list(info.keys())}")
            db.record_order(order_sn, shop_id, buyer_id, buyer_name, item_names, kw_str,
                            buyer_paid, est_income, "skipped", has_gift, phone, full_addr)
            return "skipped"

        if self.dry_run:
            self._log(f"  DRY: would ship {order_sn} (paid={buyer_paid})")
            db.record_order(order_sn, shop_id, buyer_id, buyer_name, item_names, kw_str,
                            buyer_paid, est_income, "dry", has_gift, phone, full_addr)
            return "fulfilled"

        needs = info.get("non_integrated", []) or []
        tn = f"VG{int(time.time())}" if any("track" in str(x).lower() for x in needs) else ""
        self.client.ship_order(token, shop_id, order_sn, tracking_number=tn)
        db.record_order(order_sn, shop_id, buyer_id, buyer_name, item_names, kw_str,
                        buyer_paid, est_income, "shipped", has_gift, phone, full_addr)
        self._log(f"  SHIPPED {order_sn} (paid={buyer_paid})")
        return "fulfilled"

    def diag(self):
        return {
            "connected": self.is_connected(),
            "shops": self.connected_shops(),
            "env": self.env,
            "mode": "DRY_RUN" if self.dry_run else "LIVE",
            "chat_enabled": self.chat_enabled,
            "stats": self.stats,
            "last_error": self.last_error,
        }
