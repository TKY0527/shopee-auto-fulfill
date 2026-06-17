# -*- coding: utf-8 -*-
"""
Shopee Open Platform v2 API client.

Handles HMAC-SHA256 request signing, OAuth token exchange/refresh, and the
order + logistics + chat endpoints needed for digital-goods auto-fulfillment.

Hosts are ENV-configurable (sandbox vs live) so the same code runs in both.

Signing rules (Shopee v2):
  - PUBLIC APIs (auth/token/get, auth/access_token/get, shop/auth_partner):
        base_string = partner_id + path + timestamp
  - SHOP APIs (order, logistics, sellerchat, ...):
        base_string = partner_id + path + timestamp + access_token + shop_id
  sign = hex( HMAC-SHA256(key=partner_key, msg=base_string) )
  All of {partner_id, timestamp, sign, access_token, shop_id} go in the QUERY string.
"""

import time
import hmac
import hashlib
import json
import requests
from urllib.parse import urlencode


class ShopeeError(Exception):
    """Raised when Shopee returns an error in the response body."""
    def __init__(self, error, message, request_id=None):
        self.error = error
        self.message = message
        self.request_id = request_id
        super().__init__(f"{error}: {message}" + (f" (req {request_id})" if request_id else ""))


# Host pairs by environment. auth_host is where the seller-consent page lives;
# api_host is where signed API calls go.
HOSTS = {
    "sandbox": {
        "api":  "https://openplatform.sandbox.test-stable.shopee.sg",
        # The auth_partner endpoint is built on the API host; Shopee then
        # redirects the browser to the sandbox consent page itself.
        "auth": "https://openplatform.sandbox.test-stable.shopee.sg",
    },
    "live": {
        "api":  "https://partner.shopeemobile.com",
        "auth": "https://partner.shopeemobile.com",
    },
}


class ShopeeClient:
    def __init__(self, partner_id, partner_key, redirect_url, env="sandbox", timeout=20):
        self.partner_id = int(partner_id)
        self.partner_key = str(partner_key).encode("utf-8")
        self.redirect_url = redirect_url
        self.env = env if env in HOSTS else "sandbox"
        self.timeout = timeout

    # ---------- internals ----------
    @property
    def api_host(self):
        return HOSTS[self.env]["api"]

    @property
    def auth_host(self):
        return HOSTS[self.env]["auth"]

    def _ts(self):
        return int(time.time())

    def _sign(self, path, timestamp, access_token=None, shop_id=None):
        """Build the HMAC-SHA256 signature hex string for a request."""
        base = f"{self.partner_id}{path}{timestamp}"
        if access_token is not None and shop_id is not None:
            base += f"{access_token}{shop_id}"
        return hmac.new(self.partner_key, base.encode("utf-8"), hashlib.sha256).hexdigest()

    def _public_params(self, path):
        ts = self._ts()
        return {
            "partner_id": self.partner_id,
            "timestamp": ts,
            "sign": self._sign(path, ts),
        }

    def _shop_params(self, path, access_token, shop_id):
        ts = self._ts()
        return {
            "partner_id": self.partner_id,
            "timestamp": ts,
            "access_token": access_token,
            "shop_id": int(shop_id),
            "sign": self._sign(path, ts, access_token, int(shop_id)),
        }

    def _post(self, path, query, body):
        url = f"{self.api_host}{path}?{urlencode(query)}"
        r = requests.post(url, json=body, timeout=self.timeout)
        return self._unwrap(r)

    def _get(self, path, query):
        url = f"{self.api_host}{path}?{urlencode(query)}"
        r = requests.get(url, timeout=self.timeout)
        return self._unwrap(r)

    def _unwrap(self, r):
        try:
            data = r.json()
        except Exception:
            raise ShopeeError("http_error", f"HTTP {r.status_code}: {r.text[:300]}")
        # Shopee v2 puts errors at top level: {"error": "...", "message": "...", "request_id": "..."}
        err = data.get("error")
        if err:
            raise ShopeeError(err, data.get("message", ""), data.get("request_id"))
        return data

    # ---------- OAuth ----------
    def auth_url(self):
        """Build the seller-consent authorization link.
        Seller opens this, logs in, approves → Shopee redirects to
        redirect_url?code=XXX&shop_id=YYY (code expires in 10 min)."""
        path = "/api/v2/shop/auth_partner"
        q = self._public_params(path)
        q["redirect"] = self.redirect_url
        return f"{self.auth_host}{path}?{urlencode(q)}"

    def get_token(self, code, shop_id):
        """Exchange the one-time auth code for access + refresh tokens."""
        path = "/api/v2/auth/token/get"
        body = {"code": code, "partner_id": self.partner_id, "shop_id": int(shop_id)}
        return self._post(path, self._public_params(path), body)

    def refresh_token(self, refresh_token, shop_id):
        """Get a fresh access_token. NOTE: Shopee returns a NEW refresh_token
        each time (single-use rotation) — caller MUST persist the new one."""
        path = "/api/v2/auth/access_token/get"
        body = {"refresh_token": refresh_token, "partner_id": self.partner_id, "shop_id": int(shop_id)}
        return self._post(path, self._public_params(path), body)

    # ---------- Orders ----------
    def get_order_list(self, access_token, shop_id, order_status="READY_TO_SHIP",
                       lookback_days=15, page_size=50, cursor=""):
        """Return list of order_sn strings for the given status.
        time window max 15 days; paginates via cursor."""
        path = "/api/v2/order/get_order_list"
        now = self._ts()
        out = []
        while True:
            q = self._shop_params(path, access_token, shop_id)
            q.update({
                "time_range_field": "create_time",
                "time_from": now - lookback_days * 86400,
                "time_to": now,
                "page_size": page_size,
                "order_status": order_status,
                "cursor": cursor,
                "response_optional_fields": "order_status",
            })
            data = self._get(path, q)
            resp = data.get("response", {})
            for o in resp.get("order_list", []):
                out.append(o.get("order_sn"))
            if resp.get("more") and resp.get("next_cursor"):
                cursor = resp["next_cursor"]
                continue
            break
        return [s for s in out if s]

    def get_order_detail(self, access_token, shop_id, order_sn_list):
        """Fetch full detail for up to 50 orders. Returns list of order dicts."""
        path = "/api/v2/order/get_order_detail"
        q = self._shop_params(path, access_token, shop_id)
        q.update({
            "order_sn_list": ",".join(order_sn_list[:50]),
            "response_optional_fields": ",".join([
                "buyer_user_id", "buyer_username", "item_list", "recipient_address",
                "total_amount", "order_status", "pay_time", "ship_by_date", "package_list",
            ]),
        })
        data = self._get(path, q)
        return data.get("response", {}).get("order_list", [])

    # ---------- Payment / income ----------
    def get_escrow_detail(self, access_token, shop_id, order_sn):
        """Seller's escrow (net income) breakdown for an order.
        Returns {} on any error (escrow may not exist until order is paid/escrowed)."""
        path = "/api/v2/payment/get_escrow_detail"
        q = self._shop_params(path, access_token, shop_id)
        q["order_sn"] = order_sn
        try:
            data = self._get(path, q)
            return data.get("response", {}) or {}
        except ShopeeError:
            return {}

    # ---------- Logistics ----------
    def get_shipping_parameter(self, access_token, shop_id, order_sn, package_number=None):
        """Ask Shopee which shipping fields this order needs.
        Returns {"info_needed": {"dropoff": [...], "pickup": [...], "non_integrated": [...]}, ...}"""
        path = "/api/v2/logistics/get_shipping_parameter"
        q = self._shop_params(path, access_token, shop_id)
        q["order_sn"] = order_sn
        if package_number:
            q["package_number"] = package_number
        data = self._get(path, q)
        return data.get("response", {})

    def ship_order(self, access_token, shop_id, order_sn, package_number=None, tracking_number=""):
        """Ship a virtual-goods order via the non_integrated channel.
        For digital goods info_needed.non_integrated is usually [] (no tracking)
        or ['tracking_no'] (any string works)."""
        path = "/api/v2/logistics/ship_order"
        q = self._shop_params(path, access_token, shop_id)
        body = {"order_sn": order_sn, "non_integrated": {}}
        if package_number:
            body["package_number"] = package_number
        if tracking_number:
            body["non_integrated"] = {"tracking_number": tracking_number}
        return self._post(path, q, body)

    # ---------- Chat (requires Chat API whitelist — wired, used once approved) ----------
    def send_order_message(self, access_token, shop_id, to_user_id, order_sn):
        """Send the order card (message_type='order'). Required as the first
        message before sending free text, per Shopee chat rules."""
        path = "/api/v2/sellerchat/send_message"
        q = self._shop_params(path, access_token, shop_id)
        body = {
            "to_id": int(to_user_id),
            "message_type": "order",
            "content": {"order_sn": order_sn},
        }
        return self._post(path, q, body)

    def send_message(self, access_token, shop_id, to_user_id, text):
        """Send a free-text chat message (the actual credentials/links).
        Stamp each message with the order # so identical-content blocking
        (24h repetitive-content rule) doesn't trigger."""
        path = "/api/v2/sellerchat/send_message"
        q = self._shop_params(path, access_token, shop_id)
        body = {
            "to_id": int(to_user_id),
            "message_type": "text",
            "content": {"text": text},
        }
        return self._post(path, q, body)
