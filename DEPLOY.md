# Deploy & Sandbox Autoship — Step by Step

Goal today: **sandbox order → auto-ship** working. Chat delivery comes later
(needs Chat API whitelist; code is already wired, just flip `CHAT_ENABLED=true`).

The deploy gives you a real `https://...onrender.com` URL — that URL solves the
"Test Redirect URL Domain" field that rejected localhost.

---

## Part A — Put code on GitHub (5 min)

1. github.com → New repository → name `shopee-auto-fulfill` → Private → Create
2. On your PC, in this folder (`shopee-api-fulfill`):
   ```
   git init
   git add .
   git commit -m "initial: shopee api auto-fulfill"
   git branch -M main
   git remote add origin https://github.com/<you>/shopee-auto-fulfill.git
   git push -u origin main
   ```
   (If `git` asks login, use a GitHub Personal Access Token as the password.)

---

## Part B — Deploy to Render (10 min)

1. render.com → sign up / log in (GitHub login is easiest)
2. New → **Web Service** → connect your `shopee-auto-fulfill` repo
3. Settings:
   - Runtime: **Python**
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn webapp.app:app --bind 0.0.0.0:$PORT --timeout 120`
   - Instance type: **Starter ($7/mo)** — no idle spin-down, persistent disk
4. **Environment** tab → add these (leave PARTNER_ID/KEY blank for now, fill in Part C):
   ```
   SHOPEE_ENV        = sandbox
   DRY_RUN           = true
   CHAT_ENABLED      = false
   POLL_LOOKBACK_DAYS= 15
   DATA_DIR          = /var/data
   RUN_KEY           = <make up a secret, e.g. mm-9f3k2x>
   PARTNER_ID        = (fill in Part C)
   PARTNER_KEY       = (fill in Part C)
   REDIRECT_URL      = (fill in Part C)
   ```
5. (Optional but recommended) Disks → add disk, mount path `/var/data`, 1 GB
   → makes tokens survive restarts
6. Create Web Service → wait for first deploy → note your URL:
   `https://shopee-auto-fulfill-XXXX.onrender.com`
7. Open that URL → you should see the landing page (NOT CONNECTED — that's expected)

---

## Part C — Finish the Shopee app (the part you were stuck on)

Back in open.shopee.com app creation:

1. **Test Redirect URL Domain** → enter your Render DOMAIN (no path):
   ```
   https://shopee-auto-fulfill-XXXX.onrender.com
   ```
   ✅ This passes validation (real domain).
2. Finish creating the app → open the app detail page
3. Copy **Test Partner ID** and **Test Partner Key**
4. Back in Render → Environment → fill in:
   ```
   PARTNER_ID   = <Test Partner ID>
   PARTNER_KEY  = <Test Partner Key>
   REDIRECT_URL = https://shopee-auto-fulfill-XXXX.onrender.com/shopee/callback
   ```
   (note REDIRECT_URL has the `/shopee/callback` PATH; the Shopee field above is domain-only)
5. Render → Manual Deploy / Save → it redeploys with the keys

---

## Part D — Connect a sandbox shop + test autoship

1. open.shopee.com → Test Account (Sandbox V2) → create a **test shop** + a **test order**
   (set the order to READY_TO_SHIP)
2. Visit `https://<your-app>.onrender.com/connect`
   → redirects to Shopee sandbox consent → log in with the **sandbox test account**
   → approve → redirects back to `/shopee/callback` → "✅ Shop XXXX connected!"
3. Check `https://<your-app>.onrender.com/diag` → `"connected": true`, your shop listed
4. **Dry run first** (DRY_RUN=true): visit
   `https://<your-app>.onrender.com/run?key=<RUN_KEY>`
   → JSON shows `"would ship <order_sn>"` in activity
5. Flip to live ship in sandbox: Render env `DRY_RUN=false` → redeploy →
   `/run?key=<RUN_KEY>` again → order ships → check the test order is now SHIPPED 🎉

---

## Part E — Automate (cron) — after the manual test works

cron-job.org → new job → URL `https://<your-app>.onrender.com/run?key=<RUN_KEY>`
→ every 5 min → enable. Now sandbox orders auto-ship hands-off.

---

## Later (not today)
- Chat API whitelist approved → set `CHAT_ENABLED=true` → buyers get content via chat
- Wire real product→content map (replace products.json placeholder, or move to a DB)
- Add a web restock page
- Switch `SHOPEE_ENV=live` + Live Partner ID/Key + Go-Live review → authorize 7 real shops

---

## Troubleshooting
- `/diag` → `"connected": false` → re-do `/connect`
- `error_sign` / `error_auth` → PARTNER_ID/KEY wrong, or SHOPEE_ENV mismatch
- `/connect` doesn't redirect to a login page → sandbox auth host may differ;
  tell Claude Code "the sandbox /connect doesn't reach a login page" and it'll
  adjust the `HOSTS["sandbox"]["auth"]` value (one line in shopee_client.py)
- ship error `logistics.ship_order_unsupport_non_integrated` → that test order's
  channel isn't virtual/non-integrated; create the test order with a non-integrated
  logistics channel
