# Number Info API v2

A phone-number intelligence API that returns **only data that actually exists**, with a
source and a confidence score attached to every field. No placeholders, no "N/A" padding,
no scraping a template site.

## Why v1 (the calltracer.in scraper) could never work

`calltracer.in` (and the dozens of clones: `callertunez`, `truecaller-lookup` sites,
"SIM owner details" pages) render a **template** with fields like *Owner Name*,
*Owner Address*, *IMEI Number*, *MAC Address*, *Tower Locations*, *Tracking History*.

Those fields are not backed by any database. They are placeholders that get unlocked
behind "recharge ₹99". There is nothing to scrape — which is why your parser returned
`N/A` on all 19 fields, and why the page sits behind Cloudflare and rotates markup.

Two hard facts that make those fields impossible, not merely hard:

1. **Subscriber identity is not public in India.** Name, address, KYC, activation date
   live in the operator's system and are released only against a lawful request from
   police / CERT-In / a court order. TRAI's own Number Portability and DoT numbering
   rules exist precisely so a number does not disclose who owns it.
2. **IMEI / MAC / live location / tower history are not properties of a number.**
   An IMEI belongs to a handset (queryable only for *your own* device via CEIR
   self-service). A MAC never travels in call signalling. Location requires an
   intercept order. Any API claiming to sell these for arbitrary numbers is selling
   the same template.

So: any "better API" that promises those fields is a better **fake**. What can be
delivered for real is listed below.

## What this API returns (and where each field comes from)

| Field | Source | Confidence | Notes |
|---|---|---|---|
| `number.e164` / `national` / `international` | libphonenumber (offline) | exact | Free, unlimited, no key |
| `number.valid`, `possible` | libphonenumber | exact | Range + checksum rules |
| `number.region_code`, `country_code`, `timezones` | libphonenumber | exact | |
| `line_type` (mobile / fixed / voip / toll-free) | libphonenumber 0.80, providers 0.90 | high | |
| `carrier` | providers 0.85–0.92, libphonenumber 0.55 | medium/high | Prefix-derived value is **not** MNP-aware — a ported number keeps its original prefix |
| `mccmnc` | Twilio Lookup | high | 405-70 = Jio etc. |
| `region` | libphonenumber / providers | high for fixed lines | **Indian mobiles are not geographically encoded** — a mobile number does not tell you a state or city. Fixed lines do (e.g. `011` → New Delhi) |
| `reputation` | your own SQLite report DB | growing | The only honest "who is calling me" signal, because your users label it |
| `owner_name`, `owner_address`, `live_location`, `tower_history`, `imei`, `mac_address` | — | — | Returned as `null` plus an entry in `unavailable[]` explaining why |

## Provider options (pick one, or run several — they run in parallel and merge by confidence)

| Provider | Free tier | Gives you | Get a key |
|---|---|---|---|
| **libphonenumber** | unlimited, offline | format, validity, line type, prefix carrier, timezone | pip package, nothing to sign up for |
| **numverify / apilayer** | ~100 calls/mo | carrier, line_type, validity | apilayer.com → numverify |
| **Veriphone** | ~1000 calls/mo | carrier, line_type, region, validity | veriphone.io |
| **AbstractAPI phone validation** | ~100–250 calls/mo | carrier, type, validity | abstractapi.com |
| **Twilio Lookup v2** | pay per lookup (~$0.008) | best carrier + line-type intelligence, MCC/MNC | twilio.com → Lookup |

Free-tier limits change — check each site before you scale. Numbers above are the
publicly advertised ones at time of writing.

If you configure none of them the API still works: it answers from libphonenumber and
your own reports, and marks carrier as low-confidence with `reason: no_provider_configured`.

## Endpoints

```bash
# single
curl "http://localhost:8000/v1/number?number=9119319551&region=IN"
curl "http://localhost:8000/v1/number?number=%2B919119319551"

# batch (max 25)
curl -X POST http://localhost:8000/v1/batch \
  -H 'Content-Type: application/json' \
  -d '{"numbers":["+919119319551","+919876543210"],"region":"IN"}'

# record a spam report (feeds the reputation layer)
curl -X POST http://localhost:8000/v1/report \
  -H 'Content-Type: application/json' \
  -d '{"number":"+919119319551","tag":"scam","note":"insurance telemarketing"}'

curl http://localhost:8000/health
```

Sample response (no providers configured):

```json
{
  "query": {"input": "9119319551", "region_hint": "IN", "e164": "+919119319551"},
  "number": {
    "e164": "+919119319551", "national": "091193 19551",
    "international": "+91 91193 19551", "valid": true,
    "country_code": 91, "region_code": "IN", "timezones": ["Asia/Calcutta"]
  },
  "line_type": {"value": "mobile", "source": "libphonenumber", "confidence": 0.8},
  "carrier": {"value": "Airtel", "source": "libphonenumber", "confidence": 0.55,
              "note": "Prefix-derived; not MNP-aware."},
  "region": null,
  "reputation": null,
  "owner_name": null,
  "unavailable": [
    {"field": "owner_name", "reason": "not_publicly_available", "detail": "..."},
    {"field": "live_carrier_confirmation", "reason": "no_provider_configured", "detail": "..."}
  ]
}
```

`null` + `unavailable[]` is deliberate: your bot can say "carrier confirmed" or
"not available" truthfully instead of printing a blank table.

## Layout (deploy-ready as-is)

```
main.py            the application (Flask app object: `app`)
api/index.py       serverless entrypoint — re-exports `app`
requirements.txt
vercel.json        routes every path to the function
.env.example
```

## Run it locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # optional: fill in provider keys
set -a && source .env && set +a

python3 main.py               # http://0.0.0.0:8000
```

On a VPS / Docker, add gunicorn (`pip install gunicorn`) and use
`gunicorn -w 2 -b 0.0.0.0:8000 main:app`. Vercel provides its own server, so
gunicorn is not in `requirements.txt`.

## Deploy to Vercel

```bash
npm i -g vercel     # once
vercel              # preview deployment
vercel --prod       # production
```

Nothing to configure: `vercel.json` rewrites everything to `api/index.py`, which
imports `app` from `main.py`. Set provider keys (optional) under
**Project → Settings → Environment Variables**, then redeploy.

### Why you were getting `500 FUNCTION_INVOCATION_FAILED`

That code is not your route returning 500 — it means the function **crashed before
it finished importing**, so Vercel had nothing to route to and no traceback to show.

The cause was one line at module level:

```python
else:
    init_db()          # ran on import
```

`init_db()` opened `reports.sqlite3` next to `main.py`. On Vercel the code directory
is **read-only** (only `/tmp` is writable), so `sqlite3.connect()` raised
`sqlite3.OperationalError: unable to open database file` during import, the WSGI
module never loaded, and every request became `FUNCTION_INVOCATION_FAILED`.

Fixed in three places:

1. `DB_PATH` resolution falls back to `tempfile.gettempdir()` on serverless/read-only hosts.
2. `init_db()` is **lazy** — called on first use, never at import — and returns
   `False` instead of raising, so a broken store can only disable the reputation
   layer, never the API.
3. `reputation_layer()` and the `/v1/report` route handle the no-store case
   (`reputation: null`, `503 reports_unavailable`) instead of throwing.
   `GET /health` now reports `report_store.ready` so you can see this at a glance.

### Caveat: reports do not persist on Vercel

`/tmp` is per-instance and wiped on cold start, and you may have several instances
running at once — so a report written by one request is not reliably visible to the
next. Lookups (`/v1/number`, `/v1/batch`) are unaffected; only the crowd-reputation
layer is. Persistent options, in order of effort:

- **Postgres** (Neon / Supabase free tier) — set `DATABASE_URL`; the report layer is
  ~30 lines, I can swap SQLite for Postgres on request.
- **A host with a real disk** — Render/Railway/Fly with a volume mounted, or any
  small VPS, then `DB_PATH=/data/reports.sqlite3`.
- Keep Vercel for lookups and accept that reputation is per-instance.

Docker-free, no database server needed for a single-instance deployment — reports
live in SQLite next to `main.py` (override with `DB_PATH`).

## If you need identity for a specific number

These are the routes that actually produce a name, in order of reliability:

1. **UPI payee verification** — most Indian banks show the registered name before you
   confirm a transfer. In your own app: use a PSP/payout API's beneficiary-verification
   endpoint (RazorpayX, Cashfree, Setu). Legitimate, API-friendly, and the closest thing
   to an authoritative name for a mobile number.
2. **Business/landline numbers** — searchable in Google Places, JustDial, IndiaMART.
   Wire one of those APIs in and you get real business identity for landlines.
3. **Truecaller** — has the crowd data but no public API; the unofficial endpoints
   violate their ToS and break constantly. Not worth building on.
4. **Lawful requests** — police / cyber cell / CERT-In via the operator. Not something
   an API can shortcut.

Adding (1) or (2) as another provider layer is a real upgrade. Adding another
"SIM owner details" scraper is not.
