"""Durable vendor knowledge in SQLite: discovered vendors, call outcomes, and facts pulled from transcripts.

Live-call transcripts are distilled by Gemini (structured JSON output) into facts with an evidence quote and
confidence, a summary, action items and red flags. Simulated calls store their answers directly (no network).
The database survives "Reset demo"; delete data/eventops.db to start over.
"""
import json
import os
import re
import sqlite3
import threading
import urllib.request

import eventops as eo

DB_PATH = os.environ.get("EVENTOPS_DB", str(eo.DATA / "eventops.db"))
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors(
  place_id TEXT PRIMARY KEY, name TEXT, category TEXT, area TEXT, address TEXT, rating REAL,
  rating_count INTEGER, website TEXT, maps_url TEXT, source TEXT, first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS calls(
  id TEXT PRIMARY KEY, place_id TEXT, category TEXT, adapter TEXT, outcome TEXT, detail TEXT,
  summary TEXT, sentiment TEXT, red_flags TEXT, transcript TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS facts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, place_id TEXT, category TEXT, key TEXT, value TEXT,
  evidence TEXT, confidence TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS action_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, place_id TEXT, item TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS rate_cards(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, place_id TEXT, category TEXT, option_name TEXT,
  price_min INTEGER, price_max INTEGER, unit TEXT, capacity_min INTEGER, capacity_max INTEGER, includes TEXT,
  gst_included INTEGER, created_at TEXT);
CREATE INDEX IF NOT EXISTS rate_cat_unit ON rate_cards(category, unit);
CREATE TABLE IF NOT EXISTS booking_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, place_id TEXT, category TEXT, option_name TEXT, event_date TEXT,
  guests INTEGER, budget INTEGER, estimate_low INTEGER, estimate_high INTEGER, status TEXT, notes TEXT,
  quoted_total INTEGER, advance_percent INTEGER, hold_days INTEGER, cancellation_policy TEXT, booking_steps TEXT,
  last_call_id TEXT, created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS facts_vendor ON facts(place_id, key);
CREATE INDEX IF NOT EXISTS vendors_cat_area ON vendors(category, area);
"""


MIGRATIONS = {"booking_requests": {"initial_quote": "INTEGER", "concessions": "TEXT", "negotiation_notes": "TEXT",
                                   "target_price": "INTEGER"}}


def db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():  # add columns introduced after a database was created
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    return con


def upsert_vendors(vendors):
    with _lock, db() as con:
        for v in vendors:
            con.execute("""INSERT INTO vendors VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(place_id) DO UPDATE SET name=excluded.name, rating=excluded.rating,
                rating_count=excluded.rating_count, website=excluded.website, last_seen=excluded.last_seen""",
                        (v["place_id"], v["name"], v.get("category"), v.get("area"), v.get("address"),
                         v.get("rating"), v.get("rating_count"), v.get("website"), v.get("maps_url"),
                         v.get("source"), eo.now(), eo.now()))


EXTRACT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "summary": {"type": "STRING", "description": "Two sentences for an event organizer"},
        "sentiment": {"type": "STRING", "enum": ["positive", "neutral", "negative"]},
        "facts": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "key": {"type": "STRING", "description": "snake_case, e.g. price_all_in, max_capacity, gst_included"},
            "value": {"type": "STRING"},
            "evidence": {"type": "STRING", "description": "Short verbatim quote from the vendor"},
            "confidence": {"type": "STRING", "enum": ["high", "medium", "low"]}},
            "required": ["key", "value", "confidence"]}},
        "action_items": {"type": "ARRAY", "items": {"type": "STRING"}},
        "red_flags": {"type": "ARRAY", "items": {"type": "STRING"}},
        "rate_options": {"type": "ARRAY", "description": "Each priced option or package the vendor stated",
                         "items": {"type": "OBJECT", "properties": {
                             "name": {"type": "STRING"}, "price_min": {"type": "INTEGER"},
                             "price_max": {"type": "INTEGER"}, "unit": {"type": "STRING"},
                             "capacity_min": {"type": "INTEGER"}, "capacity_max": {"type": "INTEGER"},
                             "includes": {"type": "ARRAY", "items": {"type": "STRING"}}},
                             "required": ["name"]}},
        "gst_included": {"type": "BOOLEAN"},
    },
    "required": ["summary", "facts", "action_items"],
}


def extract_with_gemini(vendor, event, transcript, answers, key):
    lines = "\n".join(f"{t['speaker']}: {t['text'].strip()}" for t in transcript)
    prompt = ("This was a general price-research call (no booking) to learn a vendor's options, rates and capacity.\n"
              f"Vendor: {vendor.get('name')} ({vendor.get('category')}), {vendor.get('address', '')}.\n"
              f"Answers the call agent recorded: {json.dumps(answers, ensure_ascii=False)}\n\n"
              f"Call transcript (speech-to-text, may contain errors):\n{lines}\n\n"
              "Extract only what the VENDOR actually stated: every priced option as rate_options (rupees as integers, "
              "unit such as per plate / per day / per hour / per person / per piece / per event, capacity range, "
              "inclusions), plus facts on minimum order, max capacity, GST, extras, advance, policies, licences. "
              "Do not invent values. Note contradictions or evasions as red flags. "
              "Action items are concrete next steps for the planner.")
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": EXTRACT_SCHEMA}}
    model = os.environ.get("GEMINI_TEXT_MODEL", "gemini-3.5-flash")
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with eo.urlopen(req, 60) as resp:
        raw = json.load(resp)
    return json.loads(raw["candidates"][0]["content"]["parts"][0]["text"])


def from_answers(answers, record):
    return {"summary": record.get("detail") or f"Call {record['outcome'].lower()}.", "sentiment": "neutral",
            "facts": [{"key": k, "value": json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else str(v),
                       "evidence": None, "confidence": "medium"} for k, v in answers.items() if k != "options"],
            "rate_options": answers.get("options") or [], "gst_included": answers.get("taxes_included"),
            "action_items": [], "red_flags": []}


def _int(v):
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def store_call(vendor, event, record, use_llm=False):
    """Persist one finished call and its distilled facts. Returns the stored insight."""
    answers, transcript = record.get("answers") or {}, record.get("transcript") or []
    insight, key = None, eo.google_api_key() if use_llm else None
    if key and transcript and record["outcome"] != eo.NOT_REACHED:
        try:
            insight = extract_with_gemini(vendor, event, transcript, answers, key)
        except Exception as e:  # keep the call even if extraction fails
            insight = from_answers(answers, record)
            insight["red_flags"] = [f"automatic extraction failed: {type(e).__name__}"]
    insight = insight or from_answers(answers, record)
    if not insight.get("rate_options") and answers.get("options"):
        insight["rate_options"] = answers["options"]  # the agent's live-recorded options are the fallback
    if insight.get("gst_included") is None:
        insight["gst_included"] = answers.get("taxes_included")
    call_id = f"{record['timestamp']}:{record['id']}:{vendor['place_id']}"
    upsert_vendors([vendor])
    with _lock, db() as con:
        con.execute("INSERT INTO calls VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (call_id, vendor["place_id"], vendor.get("category"), record["adapter"], record["outcome"],
                     record.get("detail"), insight.get("summary"), insight.get("sentiment"),
                     json.dumps(insight.get("red_flags") or [], ensure_ascii=False),
                     json.dumps(transcript, ensure_ascii=False), record["timestamp"]))
        for f in insight.get("facts") or []:
            con.execute("INSERT INTO facts(call_id,place_id,category,key,value,evidence,confidence,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?)", (call_id, vendor["place_id"], vendor.get("category"),
                                                    f["key"][:80], str(f["value"])[:500], f.get("evidence"),
                                                    f.get("confidence"), eo.now()))
        gst = insight.get("gst_included")
        for o in insight.get("rate_options") or []:
            lo, hi = _int(o.get("price_min")), _int(o.get("price_max"))
            lo, hi = lo if lo is not None else hi, hi if hi is not None else lo
            con.execute("INSERT INTO rate_cards(call_id,place_id,category,option_name,price_min,price_max,unit,"
                        "capacity_min,capacity_max,includes,gst_included,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (call_id, vendor["place_id"], vendor.get("category"), str(o.get("name", ""))[:120], lo, hi,
                         normalize_unit(o.get("unit")), _int(o.get("capacity_min")), _int(o.get("capacity_max")),
                         json.dumps(o.get("includes") or [], ensure_ascii=False),
                         None if gst is None else int(bool(gst)), eo.now()))
        for item in insight.get("action_items") or []:
            con.execute("INSERT INTO action_items(call_id,place_id,item,created_at) VALUES(?,?,?,?)",
                        (call_id, vendor["place_id"], item[:300], eo.now()))
    return insight


def normalize_unit(u):
    u = re.sub(r"\s+", " ", str(u or "").strip().lower()).replace("/", "per ")
    u = re.sub(r"^(per )+", "per ", u if u.startswith("per") or not u else "per " + u)
    return u[:40] or None


def market(category=None):
    """Rate ranges across vendors per (category, unit), using each vendor's latest call only."""
    q = """SELECT r.category, r.unit, COUNT(DISTINCT r.place_id) AS vendors, COUNT(*) AS options,
             MIN(r.price_min) AS low, MAX(r.price_max) AS high,
             CAST(AVG((r.price_min + r.price_max) / 2.0) AS INTEGER) AS typical,
             MIN(r.capacity_min) AS cap_min, MAX(r.capacity_max) AS cap_max
           FROM rate_cards r
           WHERE r.call_id IN (SELECT c.id FROM calls c WHERE c.rowid =
                               (SELECT MAX(rowid) FROM calls WHERE place_id = c.place_id))
             AND r.price_min IS NOT NULL {where}
           GROUP BY r.category, r.unit ORDER BY r.category, vendors DESC"""
    with _lock, db() as con:
        rows = con.execute(q.format(where="AND r.category = ?" if category else ""),
                           (category,) if category else ()).fetchall()
        return [dict(r) for r in rows]


def overview(limit=200):
    """Latest call per vendor with its facts and open action items, for the UI and for reuse."""
    with _lock, db() as con:
        rows = con.execute("""
          SELECT v.*, c.id AS call_id, c.outcome, c.summary, c.sentiment, c.red_flags, c.created_at AS called_at
          FROM vendors v JOIN calls c ON c.place_id = v.place_id
          WHERE c.rowid = (SELECT MAX(rowid) FROM calls WHERE place_id = v.place_id)
          ORDER BY c.rowid DESC LIMIT ?""", (limit,)).fetchall()
        out = []
        for r in rows:
            facts = con.execute("SELECT key, value, evidence, confidence FROM facts WHERE call_id=? ORDER BY id",
                                (r["call_id"],)).fetchall()
            items = con.execute("SELECT item FROM action_items WHERE call_id=? ORDER BY id", (r["call_id"],)).fetchall()
            rates = con.execute("SELECT option_name, price_min, price_max, unit, capacity_min, capacity_max, includes, "
                                "gst_included FROM rate_cards WHERE call_id=? ORDER BY id", (r["call_id"],)).fetchall()
            out.append({**dict(r), "red_flags": json.loads(r["red_flags"] or "[]"),
                        "facts": [dict(f) for f in facts], "action_items": [i["item"] for i in items],
                        "rates": [{**dict(x), "includes": json.loads(x["includes"] or "[]")} for x in rates]})
        return out


# ---------------------------------------------------------------- planning & booking requests
# The app never confirms a booking or takes payment: it ranks options, records booking requests, and tracks
# what the vendor said on an availability call. The organizer pays and signs directly with the vendor.

BOOKING_STATUSES = ["DRAFT", "CHECKING_AVAILABILITY", "AVAILABLE", "NOT_AVAILABLE", "QUOTE_RECEIVED",
                    "BOOKED_BY_ORGANIZER", "CANCELLED"]
PER_HEAD = ("plate", "person", "head", "guest", "pax", "cover")


def estimate(rate, guests):
    """(low, high) cost of one option for this many guests; None when the rate has no price."""
    lo, hi = rate.get("price_min"), rate.get("price_max")
    if lo is None and hi is None:
        return None
    lo, hi = lo if lo is not None else hi, hi if hi is not None else lo
    mult = guests if any(w in (rate.get("unit") or "") for w in PER_HEAD) and guests else 1
    return lo * mult, hi * mult


def plan(vendors, guests, budget=None):
    """Rank discovered vendors for an event using their latest rate card. Returns listing dicts."""
    with _lock, db() as con:
        latest = {r["place_id"]: r["id"] for r in con.execute(
            "SELECT place_id, id FROM calls c WHERE rowid = (SELECT MAX(rowid) FROM calls WHERE place_id = c.place_id)")}
        out = []
        for v in vendors:
            rates = [dict(r) for r in con.execute(
                "SELECT option_name, price_min, price_max, unit, capacity_min, capacity_max, includes, gst_included "
                "FROM rate_cards WHERE call_id = ?", (latest.get(v["place_id"]),))] if v["place_id"] in latest else []
            facts = {r["key"]: r["value"] for r in con.execute(
                "SELECT key, value FROM facts WHERE call_id = ?", (latest.get(v["place_id"]),))}
            options = []
            for r in rates:
                r["includes"] = json.loads(r["includes"] or "[]")
                est = estimate(r, guests)
                fits_capacity = not guests or ((r["capacity_min"] or 0) <= guests <= (r["capacity_max"] or 10**9))
                fits_budget = None if not budget or not est else est[0] <= budget
                options.append({**r, "estimate": est, "fits_capacity": fits_capacity, "fits_budget": fits_budget})
            main_unit = set(re.findall(r"[a-z]+", eo.CATEGORIES.get(v.get("category"), {}).get("unit", ""))) - {"per", "or"}
            for o in options:  # add-ons (e.g. a per-event live counter at a caterer) must not be the headline price
                o["primary"] = bool(main_unit & set(re.findall(r"[a-z]+", o.get("unit") or ""))) or not main_unit
            options.sort(key=lambda o: (not o["primary"], not o["fits_capacity"], o["fits_budget"] is False,
                                        o["estimate"][0] if o["estimate"] else 10**12))
            best = next((o for o in options if o["estimate"] and o["primary"]), None) or \
                next((o for o in options if o["estimate"]), None)
            out.append({**v, "options": options, "best": best, "researched": bool(rates),
                        "advance_percent": _int(facts.get("advance_percent")),
                        "rate_card_shared": facts.get("rate_card_shared") == "True"})
    rank = lambda x: (not x["researched"], not (x["best"] and x["best"]["fits_capacity"]),
                      bool(x["best"] and x["best"]["fits_budget"] is False),
                      x["best"]["estimate"][0] if x["best"] else 10**12, -(x.get("rating") or 0))
    return sorted(out, key=rank)


def create_booking(place_id, category, option_name, event_date, guests, budget, est):
    with _lock, db() as con:
        cur = con.execute("INSERT INTO booking_requests(place_id,category,option_name,event_date,guests,budget,"
                          "estimate_low,estimate_high,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (place_id, category, option_name, event_date, guests, budget,
                           est[0] if est else None, est[1] if est else None, "DRAFT", eo.now(), eo.now()))
        return cur.lastrowid


def get_booking(booking_id):
    with _lock, db() as con:
        r = con.execute("SELECT * FROM booking_requests WHERE id = ?", (booking_id,)).fetchone()
        return dict(r) if r else None


def set_booking(booking_id, **fields):
    fields = {k: v for k, v in fields.items() if k in {
        "status", "notes", "quoted_total", "advance_percent", "hold_days", "cancellation_policy", "booking_steps",
        "last_call_id", "initial_quote", "concessions", "negotiation_notes", "target_price"}}
    if "status" in fields and fields["status"] not in BOOKING_STATUSES:
        raise ValueError(f"unknown status {fields['status']!r}")
    if not fields:
        return get_booking(booking_id)
    with _lock, db() as con:
        con.execute(f"UPDATE booking_requests SET {', '.join(k + ' = ?' for k in fields)}, updated_at = ? WHERE id = ?",
                    (*fields.values(), eo.now(), booking_id))
    return get_booking(booking_id)


def booking_from_call(booking_id, answers, record):
    """Fold an availability call's answers into the booking request."""
    if record["outcome"] != eo.COMPLETED:
        return set_booking(booking_id, status="DRAFT", notes=f"call {record['outcome'].lower()}: {record.get('detail') or ''}")
    avail = answers.get("available")
    final = _int(answers.get("final_quote")) or _int(answers.get("quoted_total"))
    status = "NOT_AVAILABLE" if avail is False else "QUOTE_RECEIVED" if final else "AVAILABLE" if avail else "DRAFT"
    return set_booking(booking_id, status=status, quoted_total=final,
                       initial_quote=_int(answers.get("initial_quote")) or final,
                       concessions=json.dumps(answers.get("concessions") or [], ensure_ascii=False),
                       negotiation_notes=answers.get("negotiation_notes"),
                       advance_percent=_int(answers.get("advance_percent")), hold_days=_int(answers.get("hold_days")),
                       cancellation_policy=answers.get("cancellation_policy"),
                       booking_steps=json.dumps(answers.get("booking_steps") or [], ensure_ascii=False),
                       last_call_id=record["id"])


def bookings():
    with _lock, db() as con:
        rows = con.execute("SELECT b.*, v.name, v.website, v.maps_url FROM booking_requests b "
                           "LEFT JOIN vendors v USING(place_id) ORDER BY b.id DESC").fetchall()
        return [{**dict(r), "booking_steps": json.loads(r["booking_steps"] or "[]"),
                 "concessions": json.loads(r["concessions"] or "[]")} for r in rows]
