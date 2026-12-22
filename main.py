#!/usr/bin/env python3
"""
Number Info API v2 — layered phone-number intelligence.

Design principle: every field is either REAL (with a named source and a confidence
score) or null. Nothing is ever padded with "N/A", guessed, or scraped off a
template site that invents data.

Layers, highest trust first:
  1. libphonenumber  (offline, free, always on)
       -> E.164 / national format, validity, country, line type, carrier, timezone
  2. Carrier providers (optional, key-gated, run in parallel)
       Twilio Lookup v2 / numverify / Veriphone / Abstract  -> carrier confirmation,
       line type, MCC-MNC, ported status, risk signals
  3. Your own report database (SQLite) -> spam / robocall reputation you collect

Fields that no legitimate API can supply for Indian mobiles (owner name, address,
IMEI, MAC, live location, tower history) are returned as null and listed under
"unavailable" with a reason, so callers can branch on it instead of showing junk.

Run:  gunicorn -w 2 -b 0.0.0.0:8000 main:app
"""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone as dt_timezone
from typing import Any, Dict, List, Optional, Tuple

import phonenumbers
import requests
from flask import Flask, jsonify, request
from phonenumbers import NumberParseException, PhoneNumberType
from phonenumbers import carrier as pn_carrier
from phonenumbers import geocoder as pn_geocoder
from phonenumbers import timezone as pn_timezone

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("number-info")

app = Flask(__name__)

HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "6"))
CACHE_TTL = int(os.getenv("CACHE_TTL", "21600"))
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "60"))
MAX_BATCH = int(os.getenv("MAX_BATCH", "25"))
def _resolve_db_path() -> str:
    """Pick a writable location for the SQLite report store.

    Serverless hosts (Vercel, Lambda, Cloud Run) mount the code directory
    read-only and only offer /tmp as scratch space. Opening SQLite in the code
    directory there raises "unable to open database file" at import time, which
    the platform surfaces as FUNCTION_INVOCATION_FAILED rather than a normal
    500 — the function never finishes importing.
    """
    explicit = os.getenv("DB_PATH", "").strip()
    if explicit:
        return explicit
    app_dir = os.path.dirname(os.path.abspath(__file__))
    if os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME") or not os.access(app_dir, os.W_OK):
        return os.path.join(tempfile.gettempdir(), "number-info-reports.sqlite3")
    return os.path.join(app_dir, "reports.sqlite3")


DB_PATH = _resolve_db_path()

# ---------------------------------------------------------------------------
# provider credentials (all optional; any missing key just disables that layer)
# ---------------------------------------------------------------------------
TWILIO_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
NUMVERIFY_KEY = os.getenv("NUMVERIFY_KEY", "").strip()
VERIPHONE_KEY = os.getenv("VERIPHONE_KEY", "").strip()
ABSTRACT_KEY = os.getenv("ABSTRACT_PHONE_KEY", "").strip()

LINE_TYPE_NAMES = {
    PhoneNumberType.FIXED_LINE: "fixed_line",
    PhoneNumberType.MOBILE: "mobile",
    PhoneNumberType.FIXED_LINE_OR_MOBILE: "fixed_or_mobile",
    PhoneNumberType.TOLL_FREE: "toll_free",
    PhoneNumberType.PREMIUM_RATE: "premium_rate",
    PhoneNumberType.SHARED_COST: "shared_cost",
    PhoneNumberType.VOIP: "voip",
    PhoneNumberType.PERSONAL_NUMBER: "personal_number",
    PhoneNumberType.PAGER: "pager",
    PhoneNumberType.UAN: "uan",
    PhoneNumberType.VOICEMAIL: "voicemail",
    PhoneNumberType.UNKNOWN: "unknown",
}

# fields that genuinely do not exist in any public dataset (IN + most countries)
NEVER_PUBLIC = {
    "owner_name": "Subscriber identity is held by the operator and released only to "
    "law enforcement / CERT-In requests. No public or commercial API exposes it.",
    "owner_address": "Same as owner_name — operator-held KYC data.",
    "imei": "The IMEI belongs to the handset, never to the number. Only CEIR self-service "
    "shows your own device.",
    "mac_address": "Not transmitted or stored against a phone number.",
    "live_location": "Real-time location requires a lawful intercept order.",
    "tower_history": "Cell-tower records are retained by the operator for lawful requests only.",
    "sim_activation_date": "Operator-internal field.",
}


# ---------------------------------------------------------------------------
# normalized per-field result
# ---------------------------------------------------------------------------
def field(value: Any, source: str, confidence: float, note: Optional[str] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"value": value, "source": source, "confidence": round(confidence, 2)}
    if note:
        out["note"] = note
    return out


# ---------------------------------------------------------------------------
# layer 1 — offline libphonenumber
# ---------------------------------------------------------------------------
def parse_number(raw: str, region_hint: Optional[str]) -> Tuple[Optional[phonenumbers.PhoneNumber], Optional[str]]:
    cleaned = raw.strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    tried: List[str] = []
    if region_hint:
        tried.append(region_hint.upper())
    tried.extend(["IN", "US", None])  # type: ignore[list-item]
    last_err = None
    for region in tried:
        try:
            parsed = phonenumbers.parse(cleaned, region)
        except NumberParseException as exc:
            last_err = str(exc)
            continue
        if phonenumbers.is_possible_number(parsed):
            return parsed, None
    return None, last_err or "Could not parse number"


def local_layer(raw: str, region_hint: Optional[str]) -> Dict[str, Any]:
    parsed, err = parse_number(raw, region_hint)
    if not parsed:
        return {"ok": False, "error": err}

    e164 = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)
    valid = phonenumbers.is_valid_number(parsed)
    line_type = LINE_TYPE_NAMES.get(phonenumbers.number_type(parsed), "unknown")

    carrier_name = pn_carrier.name_for_number(parsed, "en") or None
    geo = pn_geocoder.description_for_number(parsed, "en") or None
    zones = list(pn_timezone.time_zones_for_number(parsed))

    out: Dict[str, Any] = {
        "ok": True,
        "e164": e164,
        "valid": valid,
        "possible": phonenumbers.is_possible_number(parsed),
        "country_code": parsed.country_code,
        "region_code": phonenumbers.region_code_for_number(parsed),
        "national": phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.NATIONAL),
        "international": phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.INTERNATIONAL),
        "line_type": line_type,
        "timezones": zones,
    }
    if carrier_name:
        out["carrier"] = carrier_name
        out["carrier_confidence"] = 0.55
        out["carrier_note"] = (
            "Derived from the number range prefix. Indian MNP lets a number keep its "
            "prefix on another network, so confirm with a live lookup provider."
        )
    # geocoder is reliable for fixed lines, useless for mobiles
    if geo and line_type in ("fixed_line", "fixed_or_mobile"):
        out["region"] = geo
        out["region_confidence"] = 0.8
        out["region_note"] = "Fixed-line circle / city."
    elif geo:
        out["region_country"] = geo
    return out


# ---------------------------------------------------------------------------
# layer 2 — carrier providers
# ---------------------------------------------------------------------------
def http_get(url: str, **kwargs) -> requests.Response:
    resp = requests.get(url, timeout=HTTP_TIMEOUT, **kwargs)
    resp.raise_for_status()
    return resp


def provider_twilio(e164: str) -> Dict[str, Any]:
    if not (TWILIO_SID and TWILIO_TOKEN):
        return {}
    url = f"https://lookups.twilio.com/v2/PhoneNumbers/{e164}"
    resp = http_get(url, params={"Fields": "line_type_intelligence"}, auth=(TWILIO_SID, TWILIO_TOKEN))
    body = resp.json()
    intel = body.get("line_type_intelligence") or {}
    out: Dict[str, Any] = {}
    if intel.get("carrier_name"):
        out["carrier"] = intel["carrier_name"]
        out["carrier_confidence"] = 0.92
    if intel.get("type"):
        out["line_type"] = intel["type"]
    if intel.get("mobile_country_code") and intel.get("mobile_network_code"):
        out["mccmnc"] = f"{intel['mobile_country_code']}{intel['mobile_network_code']}"
    out["ported"] = bool(body.get("caller_name") is None and False)  # reserved
    if body.get("valid") is not None:
        out["valid"] = bool(body["valid"])
    return out


def provider_numverify(e164: str) -> Dict[str, Any]:
    if not NUMVERIFY_KEY:
        return {}
    body = http_get(
        "https://apilayer.net/api/validate",
        params={"access_key": NUMVERIFY_KEY, "number": e164, "format": "1"},
    ).json()
    if body.get("success") is False:
        raise RuntimeError(body.get("error", {}).get("info", "numverify error"))
    out: Dict[str, Any] = {}
    if body.get("carrier"):
        out["carrier"] = body["carrier"]
        out["carrier_confidence"] = 0.85
    if body.get("line_type"):
        out["line_type"] = body["line_type"]
    if body.get("location") and body.get("line_type") in ("landline", "special_services"):
        out["region"] = body["location"]
        out["region_confidence"] = 0.7
    if body.get("valid") is not None:
        out["valid"] = bool(body["valid"])
    return out


def provider_veriphone(e164: str) -> Dict[str, Any]:
    if not VERIPHONE_KEY:
        return {}
    body = http_get(
        "https://api.veriphone.io/v2/verify",
        params={"phone": e164, "key": VERIPHONE_KEY, "default_country": "IN"},
    ).json()
    if str(body.get("status", "")).lower() == "error":
        raise RuntimeError(body.get("message", "veriphone error"))
    out: Dict[str, Any] = {}
    if body.get("carrier"):
        out["carrier"] = body["carrier"]
        out["carrier_confidence"] = 0.85
    if body.get("phone_type"):
        out["line_type"] = str(body["phone_type"]).lower()
    if body.get("phone_valid") is not None:
        out["valid"] = bool(body["phone_valid"])
    if body.get("phone_region") and str(body.get("phone_type", "")).lower() == "landline":
        out["region"] = body["phone_region"]
        out["region_confidence"] = 0.65
    return out


def provider_abstract(e164: str) -> Dict[str, Any]:
    if not ABSTRACT_KEY:
        return {}
    body = http_get(
        "https://phonevalidation.abstractapi.com/v1/",
        params={"api_key": ABSTRACT_KEY, "phone": e164},
    ).json()
    if body.get("error"):
        raise RuntimeError(str(body["error"]))
    out: Dict[str, Any] = {}
    if body.get("carrier"):
        out["carrier"] = body["carrier"]
        out["carrier_confidence"] = 0.8
    if body.get("type"):
        out["line_type"] = str(body["type"]).lower()
    if body.get("valid") is not None:
        out["valid"] = bool(body["valid"])
    return out


PROVIDERS = {
    "twilio": provider_twilio,
    "numverify": provider_numverify,
    "veriphone": provider_veriphone,
    "abstract": provider_abstract,
}


def provider_layer(e164: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Run every configured provider in parallel; one failing never kills the response."""
    enabled = {name: fn for name, fn in PROVIDERS.items() if fn is not None and _is_enabled(name)}
    merged: Dict[str, Any] = {}
    trace: List[Dict[str, Any]] = []
    if not enabled:
        return merged, trace

    with ThreadPoolExecutor(max_workers=len(enabled)) as pool:
        futures = {pool.submit(fn, e164): name for name, fn in enabled.items()}
        for fut in futures:
            name = futures[fut]
            started = time.perf_counter()
            try:
                result = fut.result()
                ms = int((time.perf_counter() - started) * 1000)
                trace.append({"name": name, "ok": True, "ms": ms})
                for key, value in result.items():
                    if key.endswith("_confidence"):
                        if key not in merged or value > merged.get(key, 0):
                            merged[key] = value
                    elif key == "carrier":
                        if value:
                            incoming = result.get("carrier_confidence", 0.75)
                            if incoming >= merged.get("carrier_confidence", 0):
                                merged["carrier"] = value
                    elif key not in merged or not merged.get(key):
                        merged[key] = value
            except Exception as exc:  # noqa: BLE001 - provider isolation is intentional
                ms = int((time.perf_counter() - started) * 1000)
                log.warning("provider %s failed: %s", name, exc)
                trace.append({"name": name, "ok": False, "ms": ms, "error": type(exc).__name__})
    return merged, trace


def _is_enabled(name: str) -> bool:
    return {
        "twilio": bool(TWILIO_SID and TWILIO_TOKEN),
        "numverify": bool(NUMVERIFY_KEY),
        "veriphone": bool(VERIPHONE_KEY),
        "abstract": bool(ABSTRACT_KEY),
    }.get(name, False)


# ---------------------------------------------------------------------------
# layer 3 — your own crowd reports (SQLite)
# ---------------------------------------------------------------------------
_db_lock = threading.Lock()
_init_lock = threading.Lock()
_db_ready = False
_db_error: Optional[str] = None


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(force: bool = False) -> bool:
    """Create the reports table. Returns False instead of raising.

    Called lazily from the functions that need the table, never at import time:
    a read-only or exhausted filesystem must degrade the reputation layer, not
    kill the whole function.
    """
    global _db_ready, _db_error
    if _db_ready and not force:
        return True
    with _init_lock:
        if _db_ready and not force:
            return True
        try:
            with db() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS reports (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        e164 TEXT NOT NULL,
                        tag TEXT NOT NULL,
                        note TEXT,
                        reporter TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_e164 ON reports(e164)")
            _db_ready = True
            _db_error = None
            log.info("report store ready at %s", DB_PATH)
        except (sqlite3.Error, OSError) as exc:
            _db_ready = False
            _db_error = str(exc)
            log.warning("report store unavailable at %s (%s) - reputation layer disabled",
                        DB_PATH, exc)
        return _db_ready


def db_status() -> Dict[str, Any]:
    return {"ready": _db_ready, "path": DB_PATH, "error": _db_error}


def add_report(e164: str, tag: str, note: Optional[str], reporter: Optional[str]) -> Optional[Dict[str, Any]]:
    if not init_db():
        return None
    now = datetime.now(dt_timezone.utc).isoformat()
    try:
        with _db_lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO reports(e164, tag, note, reporter, created_at) VALUES (?,?,?,?,?)",
                (e164, tag[:40], (note or "")[:500], (reporter or "")[:80], now),
            )
            return {"id": cur.lastrowid, "e164": e164, "tag": tag, "created_at": now}
    except sqlite3.Error as exc:
        log.warning("could not store report: %s", exc)
        return None


def reputation_layer(e164: str) -> Optional[Dict[str, Any]]:
    if not init_db():
        return None  # no report store on this host: reputation is simply absent
    try:
        with db() as conn:
            rows = conn.execute(
                "SELECT tag, COUNT(*) AS n, MAX(created_at) AS last_seen "
                "FROM reports WHERE e164 = ? GROUP BY tag ORDER BY n DESC",
                (e164,),
            ).fetchall()
    except sqlite3.Error as exc:
        log.warning("reputation lookup failed for %s: %s", e164, exc)
        return None
    if not rows:
        return None
    tags = [{"tag": r["tag"], "count": r["n"]} for r in rows]
    total = sum(t["count"] for t in tags)
    spam = sum(t["count"] for t in tags if t["tag"] in ("spam", "scam", "fraud", "telemarketing"))
    score = "low"
    if total >= 3:
        score = "medium"
    if total >= 10 or spam / max(total, 1) > 0.6:
        score = "high"
    return field(
        {"reports": total, "spam_reports": spam, "tags": tags,
         "last_seen": rows[0]["last_seen"], "risk": score},
        "local_reports",
        0.85,
        "Collected by this service. Grows with your own user reports.",
    )


# ---------------------------------------------------------------------------
# cache + rate limit
# ---------------------------------------------------------------------------
class TTLCache:
    def __init__(self, ttl: int) -> None:
        self.ttl = ttl
        self._data: Dict[str, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            hit = self._data.get(key)
            if not hit:
                return None
            expires, value = hit
            if expires < time.time():
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if len(self._data) > 5000:
                self._data.clear()
            self._data[key] = (time.time() + self.ttl, value)


cache = TTLCache(CACHE_TTL)
_hits: Dict[str, deque] = defaultdict(deque)
_hits_lock = threading.Lock()


def rate_limited(ip: str) -> bool:
    now = time.time()
    with _hits_lock:
        bucket = _hits[ip]
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_PER_MIN:
            return True
        bucket.append(now)
        return False


# ---------------------------------------------------------------------------
# assembly
# ---------------------------------------------------------------------------
def lookup(raw: str, region_hint: Optional[str] = None) -> Tuple[Dict[str, Any], int]:
    cache_key = f"{raw}|{region_hint or ''}".lower()
    cached = cache.get(cache_key)
    if cached:
        payload = dict(cached)
        payload["cached"] = True
        return payload, 200

    local = local_layer(raw, region_hint)
    if not local.get("ok"):
        return {
            "error": "invalid_number",
            "message": local.get("error", "Could not parse that number"),
            "hint": "Send E.164 (+919119319551) or a national number with ?region=IN",
        }, 400

    e164 = local["e164"]
    remote, trace = provider_layer(e164)

    result: Dict[str, Any] = {
        "query": {"input": raw, "region_hint": region_hint, "e164": e164},
        "number": {
            "e164": e164,
            "national": local["national"],
            "international": local["international"],
            "valid": local["valid"],
            "country_code": local["country_code"],
            "region_code": local["region_code"],
            "timezones": local["timezones"],
        },
        "line_type": None,
        "carrier": None,
        "mccmnc": None,
        "region": None,
        "reputation": None,
        "owner_name": None,
        "unavailable": [],
        "providers": trace,
        "cached": False,
        "generated_at": datetime.now(dt_timezone.utc).isoformat(),
    }

    # line type: provider > local
    lt_provider = (remote.get("line_type") or "").lower() or None
    lt_local = local.get("line_type")
    if lt_provider and lt_provider not in ("unknown", "null"):
        result["line_type"] = field(lt_provider, _lt_source(trace), 0.9)
    elif lt_local and lt_local != "unknown":
        result["line_type"] = field(lt_local, "libphonenumber", 0.8,
                                    "From number range metadata.")

    # carrier: provider > local prefix
    if remote.get("carrier"):
        result["carrier"] = field(
            remote["carrier"], _carrier_source(trace), remote.get("carrier_confidence", 0.85)
        )
    elif local.get("carrier"):
        result["carrier"] = field(
            local["carrier"], "libphonenumber", local.get("carrier_confidence", 0.55),
            local.get("carrier_note"),
        )

    if remote.get("mccmnc"):
        result["mccmnc"] = field(remote["mccmnc"], _carrier_source(trace), 0.9)

    if remote.get("region"):
        result["region"] = field(remote["region"], _carrier_source(trace), 0.7)
    elif local.get("region"):
        result["region"] = field(local["region"], "libphonenumber", local.get("region_confidence", 0.7),
                                 local.get("region_note"))

    rep = reputation_layer(e164)
    if rep:
        result["reputation"] = rep

    # explicit, honest gaps
    for name, reason in NEVER_PUBLIC.items():
        if name in ("imei", "mac_address", "live_location", "tower_history", "sim_activation_date"):
            continue  # only list the identity ones people actually ask for
        result["unavailable"].append({"field": name, "reason": "not_publicly_available", "detail": reason})
    if result["carrier"] is None:
        result["unavailable"].append({
            "field": "carrier",
            "reason": "no_provider_configured" if not trace else "not_found",
            "detail": "Set NUMVERIFY_KEY / VERIPHONE_KEY / TWILIO_* for a live carrier lookup.",
        })
    if not trace:
        result["unavailable"].append({
            "field": "live_carrier_confirmation",
            "reason": "no_provider_configured",
            "detail": "Offline metadata only — prefix-derived carrier is not MNP-aware.",
        })

    status = 200 if local["valid"] else 200
    cache.set(cache_key, result)
    return result, status


def _carrier_source(trace: List[Dict[str, Any]]) -> str:
    for item in trace:
        if item["ok"] and item["name"] in ("twilio", "numverify", "veriphone", "abstract"):
            return item["name"]
    return "provider"


def _lt_source(trace: List[Dict[str, Any]]) -> str:
    return _carrier_source(trace)


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.get("/")
def home() -> Any:
    return jsonify({
        "service": "Number Info API v2",
        "endpoints": {
            "GET /v1/number?number=+919119319551&region=IN": "single lookup",
            "POST /v1/batch": "{\"numbers\": [\"+91...\"], \"region\": \"IN\"}",
            "POST /v1/report": "{\"number\": \"+91...\", \"tag\": \"scam\", \"note\": \"...\"}",
            "GET /health": "liveness + which layers are enabled",
        },
        "policy": "Only verifiable fields are returned. Owner identity/address/IMEI/location "
                  "are not available from any public source and are reported as unavailable.",
    })


@app.get("/health")
def health() -> Any:
    db_ok = init_db()  # cheap after the first call; makes /health a real probe
    return jsonify({
        "status": "ok",
        "layers": {
            "libphonenumber": True,
            "twilio": bool(TWILIO_SID and TWILIO_TOKEN),
            "numverify": bool(NUMVERIFY_KEY),
            "veriphone": bool(VERIPHONE_KEY),
            "abstract": bool(ABSTRACT_KEY),
            "local_reports": db_ok,
        },
        "report_store": db_status(),
    })


@app.get("/v1/number")
def v1_number() -> Any:
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()
    if rate_limited(ip):
        return jsonify({"error": "rate_limited", "message": f"Max {RATE_LIMIT_PER_MIN}/min"}), 429

    number = request.args.get("number") or request.args.get("phone")
    if not number:
        return jsonify({"error": "missing_parameter", "message": "?number= is required"}), 400
    region = request.args.get("region")
    payload, status = lookup(number, region)
    return jsonify(payload), status


@app.post("/v1/batch")
def v1_batch() -> Any:
    body = request.get_json(silent=True) or {}
    numbers = body.get("numbers") or []
    if not isinstance(numbers, list) or not numbers:
        return jsonify({"error": "invalid_body", "message": "numbers[] required"}), 400
    if len(numbers) > MAX_BATCH:
        return jsonify({"error": "too_many", "message": f"Max {MAX_BATCH} numbers per call"}), 400
    region = body.get("region")
    results = []
    for item in numbers:
        payload, status = lookup(str(item), region)
        results.append({"status": status, "result": payload})
    return jsonify({"count": len(results), "results": results})


@app.post("/v1/report")
def v1_report() -> Any:
    body = request.get_json(silent=True) or {}
    number = body.get("number")
    tag = (body.get("tag") or "spam").strip().lower()
    if not number:
        return jsonify({"error": "invalid_body", "message": "number required"}), 400
    parsed = local_layer(str(number), body.get("region"))
    if not parsed.get("ok"):
        return jsonify({"error": "invalid_number"}), 400
    saved = add_report(parsed["e164"], tag, body.get("note"), body.get("reporter"))
    if saved is None:
        return jsonify({
            "ok": False,
            "error": "reports_unavailable",
            "message": "This host has no writable report store. Set DB_PATH to writable "
                       "storage (or point it at a volume) to collect reports.",
        }), 503
    return jsonify({"ok": True, "report": saved})


@app.errorhandler(404)
def not_found(_: Any) -> Any:
    return jsonify({"error": "not_found", "message": "See GET / for endpoints"}), 404


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), debug=False)
# No import-time side effects: the report store is initialised lazily on first
# use so a read-only filesystem can never break the WSGI import.
