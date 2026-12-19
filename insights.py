"""Durable vendor knowledge in SQLite: discovered vendors, call outcomes, and facts pulled from transcripts.

Live-call transcripts are distilled by Gemini (structured JSON output) into facts with an evidence quote and
confidence, a summary, action items and red flags. Simulated calls store their answers directly (no network).
The database survives "Reset demo"; delete data/eventops.db to start over.
"""
import json
import os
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
CREATE INDEX IF NOT EXISTS facts_vendor ON facts(place_id, key);
CREATE INDEX IF NOT EXISTS vendors_cat_area ON vendors(category, area);
"""


def db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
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
    },
    "required": ["summary", "facts", "action_items"],
}


def extract_with_gemini(vendor, event, transcript, answers, key):
    lines = "\n".join(f"{t['speaker']}: {t['text'].strip()}" for t in transcript)
    prompt = (f"Event: {event['name']} on {event['date']}, {event['guest_count']} guests.\n"
              f"Vendor: {vendor.get('name')} ({vendor.get('category')}), {vendor.get('address', '')}.\n"
              f"Answers the call agent recorded: {json.dumps(answers, ensure_ascii=False)}\n\n"
              f"Call transcript (speech-to-text, may contain errors):\n{lines}\n\n"
              "Extract only facts the VENDOR actually stated that help an organizer choose and book vendors: "
              "prices (with basis and GST), availability, capacity, inclusions, extras, licences, policies, "
              "lead times, quote promises. Do not invent values. Note contradictions or evasions as red flags. "
              "Action items are concrete next steps for the organizer.")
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
                       "evidence": None, "confidence": "medium"} for k, v in answers.items()],
            "action_items": [], "red_flags": []}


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
    call_id = f"{record['timestamp']}:{record['id']}:{vendor['place_id']}"
    upsert_vendors([vendor])
    with _lock, db() as con:
        con.execute("INSERT OR REPLACE INTO calls VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (call_id, vendor["place_id"], vendor.get("category"), record["adapter"], record["outcome"],
                     record.get("detail"), insight.get("summary"), insight.get("sentiment"),
                     json.dumps(insight.get("red_flags") or [], ensure_ascii=False),
                     json.dumps(transcript, ensure_ascii=False), record["timestamp"]))
        for f in insight.get("facts") or []:
            con.execute("INSERT INTO facts(call_id,place_id,category,key,value,evidence,confidence,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?)", (call_id, vendor["place_id"], vendor.get("category"),
                                                    f["key"][:80], str(f["value"])[:500], f.get("evidence"),
                                                    f.get("confidence"), eo.now()))
        for item in insight.get("action_items") or []:
            con.execute("INSERT INTO action_items(call_id,place_id,item,created_at) VALUES(?,?,?,?)",
                        (call_id, vendor["place_id"], item[:300], eo.now()))
    return insight


def overview(limit=200):
    """Latest call per vendor with its facts and open action items, for the UI and for reuse."""
    with _lock, db() as con:
        rows = con.execute("""
          SELECT v.*, c.id AS call_id, c.outcome, c.summary, c.sentiment, c.red_flags, c.created_at AS called_at
          FROM vendors v JOIN calls c ON c.place_id = v.place_id
          WHERE c.created_at = (SELECT MAX(created_at) FROM calls WHERE place_id = v.place_id)
          ORDER BY c.created_at DESC LIMIT ?""", (limit,)).fetchall()
        out = []
        for r in rows:
            facts = con.execute("SELECT key, value, evidence, confidence FROM facts WHERE call_id=? ORDER BY id",
                                (r["call_id"],)).fetchall()
            items = con.execute("SELECT item FROM action_items WHERE call_id=? ORDER BY id", (r["call_id"],)).fetchall()
            out.append({**dict(r), "red_flags": json.loads(r["red_flags"] or "[]"),
                        "facts": [dict(f) for f in facts], "action_items": [i["item"] for i in items]})
        return out
