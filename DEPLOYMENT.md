# VPS Deployment Guide — `conferencing-service` + `leads-api` UAE Call Bridge

Handover runbook to deploy `conferencing-service` alongside `leads-api` on the VPS so incoming UAE Meta leads (`clinica-uae`) automatically trigger Maqsam conference calls to the sales reps based on IST time-of-day routing.

---

## Architecture & Routing Rules

```text
Landing / Meta Lead
   │
   ▼ POST /v1/leads
leads-api (127.0.0.1:8787)
   ├─► Slack (SLACK_WEBHOOK_CLINICA_UAE)
   └─► Fire-and-forget POST http://127.0.0.1:8130/v1/leads/uae
          │
          ▼
conferencing-service (127.0.0.1:8130)
   ├─► IST Routing (Asia/Kolkata):
   │     09:00–12:00 IST : India rep (+919940490198) first → fallback UAE (+971588245540)
   │     12:00–20:00 IST : 50/50 random split           → fallback the other rep
   │     20:00–23:00 IST : UAE rep (+971588245540) first → fallback India (+919940490198)
   │     23:00–09:00 IST : SKIP (no calls placed overnight)
   │
   ├─► POST https://api.mq.maqsam.com/v1/conferences (FirstParty=Rep1, SecondParty=Lead)
   │
   └─◄ Maqsam state callbacks via Nginx HTTPS:
         POST https://<PUBLIC_URL>/v1/webhooks/maqsam/conference?secret=<WEBHOOK_SECRET>
         • Rep #1 no-answer (FirstPartyConnected=false) → auto-dials Rep #2 → Lead
         • Rep #1 (or #2) answers, Lead no-answer       → STOPS (no further calls)
```

> **Critical:** `PUBLIC_URL` must route `/v1/webhooks/maqsam/conference` to `127.0.0.1:8130` via Nginx. Without that public callback route, initial calls will still place, but automatic Rep #1 → Rep #2 fallback will **not** fire.

---

## Prerequisites

- Ubuntu/Debian VPS running `leads-api` on `127.0.0.1:8787` and Nginx on `:443`
- Python 3.11+ (`python3 --version`, `python3-venv`)
- Maqsam API credentials (`MAQSAM_BASE_URL`, `MAQSAM_ACCESS_KEY_ID`, `MAQSAM_ACCESS_SECRET`)

---

## Step 1 — Install `conferencing-service` on the VPS

```bash
sudo mkdir -p /opt/conferencing-service
sudo chown "$USER:$USER" /opt/conferencing-service

git clone https://github.com/Aryaman3012/conferencing-service.git /opt/conferencing-service
cd /opt/conferencing-service

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

Create the dedicated runtime user:

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin conferencing || true
sudo chown -R conferencing:conferencing /opt/conferencing-service
```

---

## Step 2 — Create `/etc/conferencing-service.env`

Generate strong tokens first:

```bash
API_TOKEN=$(openssl rand -hex 32)
WEBHOOK_SECRET=$(openssl rand -hex 32)
echo "API_TOKEN=$API_TOKEN"
echo "WEBHOOK_SECRET=$WEBHOOK_SECRET"
```

Write the root-owned env file (replace the `<...>` placeholders with real secrets — never commit secrets to git):

```bash
sudo tee /etc/conferencing-service.env >/dev/null <<'EOF'
SERVICE_HOST=127.0.0.1
SERVICE_PORT=8130
DEFAULT_PROVIDER=maqsam

# Shared bearer token required on /v1/* control endpoints (also set in /etc/leads-api.env)
API_TOKEN=<PASTE_GENERATED_API_TOKEN>

# Public HTTPS origin routed to 127.0.0.1:8130 in Nginx (Step 4)
# Option A: https://conf.cashflohero.ai
# Option B: https://leads.cashflohero.ai  (if using the subpath location block)
PUBLIC_URL=https://leads.cashflohero.ai
WEBHOOK_SECRET=<PASTE_GENERATED_WEBHOOK_SECRET>

# Maqsam Conferencing API credentials (Account Settings -> API Credentials)
MAQSAM_BASE_URL=mq.maqsam.com
MAQSAM_ACCESS_KEY_ID=<MAQSAM_ACCESS_KEY_ID>
MAQSAM_ACCESS_SECRET=<MAQSAM_ACCESS_SECRET>
MAQSAM_DEFAULT_CONFERENCE_TIMEOUT=3600

# Optional: hosted MP3 URL if you want reps to press '1' before dialing the lead.
# Leave empty to bridge straight through as soon as the rep picks up.
MAQSAM_DEFAULT_CONFIRM_URL=

# UAE Meta Leads Routing (IST / Asia/Kolkata)
UAE_LEAD_UAE_AGENT_PHONE=+971588245540
UAE_LEAD_INDIA_AGENT_PHONE=+919940490198
UAE_LEAD_TIMEZONE=Asia/Kolkata
UAE_LEAD_OFF_HOURS_POLICY=skip
UAE_LEAD_DEDUPE_TTL_SECONDS=300
UAE_LEAD_FIRST_PARTY_MAX_TRIALS=1
UAE_LEAD_SECOND_PARTY_MAX_TRIALS=1

# Optional: leave empty for single-worker in-memory store (fine with --workers 1).
# Set redis://127.0.0.1:6379/1 if you ever run >1 worker or need state across restarts.
REDIS_URL=
EOF

sudo chmod 600 /etc/conferencing-service.env
sudo chown root:root /etc/conferencing-service.env
```

---

## Step 3 — Install & Start the `systemd` Service

```bash
sudo cp /opt/conferencing-service/systemd/conferencing-service.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now conferencing-service
sudo systemctl status conferencing-service --no-pager
```

Verify local health:

```bash
curl -s http://127.0.0.1:8130/health | python3 -m json.tool
```

Expected: `"status": "ok"` and `"default_provider": "maqsam"`.

---

## Step 4 — Expose Maqsam Callback URL via Nginx

Choose **one** option from `nginx.conf.example`:

### Option B (Fastest — zero new DNS or SSL cert)
Add this block inside your existing `server { server_name leads.cashflohero.ai; ... }` HTTPS block in `/etc/nginx/sites-available/leads-api`:

```nginx
  location = /v1/webhooks/maqsam/conference {
    proxy_pass http://127.0.0.1:8130;
    proxy_http_version 1.1;
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 30s;
    client_max_body_size 128k;
  }
```

Ensure `PUBLIC_URL=https://leads.cashflohero.ai` in `/etc/conferencing-service.env`.

### Option A (Dedicated subdomain `conf.cashflohero.ai`)
1. Add DNS `A` record for `conf.cashflohero.ai` → VPS IP.
2. Copy `nginx.conf.example` to `/etc/nginx/sites-available/conferencing-service`, symlink to `/etc/nginx/sites-enabled/`, and issue cert with `sudo certbot --nginx -d conf.cashflohero.ai`.
3. Set `PUBLIC_URL=https://conf.cashflohero.ai` in `/etc/conferencing-service.env`.

Reload Nginx and test the public webhook auth check (must return `401`, proving it reaches `conferencing-service` and rejects unauthenticated hits):

```bash
sudo nginx -t && sudo systemctl reload nginx
curl -i -X POST https://leads.cashflohero.ai/v1/webhooks/maqsam/conference
# Expected: HTTP/2 401 {"detail":"Invalid or missing webhook secret"}
```

---

## Step 5 — Deploy `leads-api` Update & Enable the Bridge

Pull the latest `leads-api` code on the VPS (which adds `lib/uaeCallBridge.js` and the fire-and-forget call in `server.js`), then append these lines to `/etc/leads-api.env`:

```bash
sudo tee -a /etc/leads-api.env >/dev/null <<'EOF'

# UAE Meta leads auto-call bridge (conferencing-service)
UAE_CALL_BRIDGE_ENABLED=1
UAE_CALL_BRIDGE_URL=http://127.0.0.1:8130/v1/leads/uae
UAE_CALL_BRIDGE_TOKEN=<SAME_API_TOKEN_AS_CONFERENCING_SERVICE>
# Start with DRY_RUN=1 to verify logs without dialing; change to 0 to go live:
UAE_CALL_BRIDGE_DRY_RUN=1
EOF

sudo systemctl restart leads-api
sudo systemctl status leads-api --no-pager
```

Once dry-run logs confirm triggers fire cleanly (`journalctl -u leads-api -f`), set `UAE_CALL_BRIDGE_DRY_RUN=0` in `/etc/leads-api.env` and `sudo systemctl restart leads-api`.

---

## Step 6 — Post-Deploy Verification Checklist

1. **Check all 4 IST routing windows:**
   ```bash
   TOKEN="<API_TOKEN>"
   for t in "10:00:00" "15:00:00" "21:00:00" "02:00:00"; do
     echo "=== $t IST ==="
     curl -s -H "Authorization: Bearer $TOKEN" \
       "http://127.0.0.1:8130/v1/leads/uae/routing-preview?at_iso=2026-12-15T${t}%2B05:30"
     echo
   done
   ```
   Verify:
   - `10:00` → `morning_india_priority` (`+919940490198`, fallback `+971588245540`)
   - `15:00` → `daytime_random_split` (random 50/50)
   - `21:00` → `evening_uae_priority` (`+971588245540`, fallback `+919940490198`)
   - `02:00` → `outside_hours` (`should_call: false`)

2. **Test a live conference + fallback with two test phones:**
   ```bash
   curl -s -X POST http://127.0.0.1:8130/v1/conferences \
     -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" \
     -d '{
       "agent_id": "uae-fallback-test",
       "agent_did": "+918287323455",
       "lead_phone": "+917889138650",
       "correlation_mode": "direct",
       "first_party_max_trials": 1,
       "second_party_max_trials": 1,
       "fallback_agents": ["+971588245540"]
     }' | python3 -m json.tool
   ```
   - **Test 1 (fallback):** Decline/ignore on `agent_did`. Watch `journalctl -u conferencing-service -f` — verify Maqsam POSTs `first-party-unreachable` to `/v1/webhooks/maqsam/conference` and `fallback_agents[0]` rings automatically.
   - **Test 2 (lead no-answer stop):** Answer on `agent_did`, ignore on `lead_phone` — verify `second-party-unreachable` logs and **no** call goes to `fallback_agents[0]`.

---

## Operations & Instant Kill-Switch

- **Live logs:**
  ```bash
  sudo journalctl -u conferencing-service -f
  sudo journalctl -u leads-api -f | grep uae-call-bridge
  ```
- **Inspect recent conferences & timelines:**
  ```bash
  curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8130/v1/conferences | python3 -m json.tool
  ```
- **Instant kill-switch (stop all auto-calls without touching lead capture or Slack):**
  Set `UAE_CALL_BRIDGE_ENABLED=0` in `/etc/leads-api.env` and run `sudo systemctl restart leads-api`.
- **Update rep phone numbers:**
  Edit `UAE_LEAD_INDIA_AGENT_PHONE` or `UAE_LEAD_UAE_AGENT_PHONE` in `/etc/conferencing-service.env` and run `sudo systemctl restart conferencing-service`.
