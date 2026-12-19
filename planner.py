"""Chat event planner: turn free-text requirements into a vendor plan with cost estimates.

Each user message goes to Gemini (structured JSON) together with the current plan; the model replies in chat,
updates the event details, and lists which vendor types are needed. For every needed vendor type the planner
finds live listings, suggests a vendor, and estimates the cost: from that vendor's rate card when one is on
file, otherwise a Gemini market estimate grounded in Google Search (labelled unverified).
Sessions persist in SQLite (planner_sessions). The planner never confirms bookings or takes payment.
"""
import json
import math
import os
import re

import eventops as eo
import insights

MODEL = os.environ.get("GEMINI_TEXT_MODEL", "gemini-3.5-flash")

PLAN_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "reply": {"type": "STRING", "description": "Short, friendly chat reply to the organizer"},
        "event": {"type": "OBJECT", "properties": {
            "event_type": {"type": "STRING"},
            "area": {"type": "STRING", "description": "Locality and city, e.g. 'Whitefield, Bengaluru'"},
            "date": {"type": "STRING", "description": "YYYY-MM-DD, or empty if unknown"},
            "guests": {"type": "INTEGER"},
            "budget": {"type": "INTEGER", "description": "Total budget in rupees, 0 if not given"},
            "preferences": {"type": "ARRAY", "items": {"type": "STRING"}}}},
        "items": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "category": {"type": "STRING", "enum": sorted(eo.CATEGORIES)},
            "requirement": {"type": "STRING", "description": "What exactly is needed from this vendor type"},
            "priority": {"type": "STRING", "enum": ["must", "nice"]}},
            "required": ["category", "requirement", "priority"]}},
        "missing": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Essential details still unknown"},
    },
    "required": ["reply", "event", "items", "missing"],
}


def system_prompt():
    cats = "; ".join(f"{k} = {v['label']}" for k, v in eo.CATEGORIES.items())
    return f"""You are an event-planning assistant for organizers in India. From the organizer's messages, work out
which vendor types they need to book and keep a running plan. Vendor types you can use: {cats}.
- Update `event` with everything known so far (keep earlier details unless the organizer changes them).
  Resolve relative dates against today, {eo.now()[:10]}.
- `items`: one entry per vendor type needed, with a specific requirement (e.g. "veg buffet dinner for 300 with
  live counters"). Infer sensible needs from the event type (a wedding reception usually needs venue, catering,
  decor, photography, DJ/sound, makeup), mark inferred extras as "nice" and anything the organizer asked for as
  "must". Remove items the organizer says they do not need.
- `missing`: only essentials that block finding vendors or checking availability: area, date, guest count.
- `reply`: 1-3 short sentences. Ask for missing essentials in one question. When nothing essential is missing,
  say the plan with estimates is on the right and they can confirm to start calling vendors.
- Never claim anything is booked or paid. You can only estimate, then call vendors to confirm availability and
  prices after the organizer confirms."""


def _gemini(body, key):
    import urllib.request
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with eo.urlopen(req, 90) as resp:
        raw = json.load(resp)
    return "".join(p.get("text", "") for p in raw["candidates"][0]["content"]["parts"])


def llm_plan(messages, plan, key):
    """One planner turn. Tests replace this function."""
    contents = [{"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["text"]}]}
                for m in messages if m["role"] in ("user", "assistant")]
    contents.append({"role": "user", "parts": [{"text": "Current plan JSON (update it): " + json.dumps(
        {"event": plan.get("event", {}), "items": [{k: i[k] for k in ("category", "requirement", "priority")}
                                                    for i in plan.get("items", [])]})}]})
    body = {"systemInstruction": {"parts": [{"text": system_prompt()}]}, "contents": contents,
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": PLAN_SCHEMA}}
    return json.loads(_gemini(body, key))


def llm_estimate(event, item, key):
    """Market price range for one vendor type, grounded in Google Search. Tests replace this function."""
    cat = eo.CATEGORIES[item["category"]]
    prompt = (f"Using current prices you find online, estimate the typical total cost in Indian rupees in "
              f"{event.get('area')} for: {cat['label']} — {item['requirement']}, for an event of "
              f"{event.get('guests')} guests. Reply with ONLY a JSON object: "
              '{"low": int, "high": int, "basis": "how the total was computed, e.g. 300 plates x Rs 700-900", '
              '"notes": "one short sentence"}')
    text = _gemini({"contents": [{"parts": [{"text": prompt}]}], "tools": [{"googleSearch": {}}]}, key)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no estimate returned")
    est = json.loads(m.group(0))
    return {"low": int(est["low"]), "high": int(est["high"]), "basis": est.get("basis", ""), "notes": est.get("notes", "")}


# ---------------------------------------------------------------- sessions

def _db():
    con = insights.db()
    con.execute("CREATE TABLE IF NOT EXISTS planner_sessions(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, "
                "created_at TEXT, updated_at TEXT)")
    return con


def new_session():
    data = {"messages": [{"role": "assistant", "text": "Hi! Tell me about your event: what it is, where, when, "
                          "how many guests, your budget, and anything you already know you want.", "ts": eo.now()}],
            "event": {}, "items": [], "missing": ["area", "date", "guest count"], "status": "PLANNING", "calls": []}
    with insights._lock, _db() as con:
        sid = con.execute("INSERT INTO planner_sessions(data, created_at, updated_at) VALUES(?,?,?)",
                          (json.dumps(data), eo.now(), eo.now())).lastrowid
    return {"id": sid, **data}


def load(sid):
    with insights._lock, _db() as con:
        r = con.execute("SELECT data FROM planner_sessions WHERE id = ?", (sid,)).fetchone()
    if not r:
        raise KeyError(f"planner session {sid} not found")
    return {"id": sid, **json.loads(r["data"])}


def save(session):
    data = {k: v for k, v in session.items() if k != "id"}
    with insights._lock, _db() as con:
        con.execute("UPDATE planner_sessions SET data = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(data, ensure_ascii=False), eo.now(), session["id"]))


def say(session, text, kind=None):
    session["messages"].append({"role": "assistant", "text": text, "ts": eo.now(), **({"kind": kind} if kind else {})})


# ---------------------------------------------------------------- planning

def vendor_score(v):
    return (v.get("rating") or 0) * math.log10((v.get("rating_count") or 0) + 10)


def estimate_item(state, event, item, key, budget_share=None):
    """Find vendors for one item and estimate its cost. Mutates and returns item."""
    area, cat, guests = event.get("area"), item["category"], int(event.get("guests") or 0)
    vendors = [v for v in state["vendors"].values() if v.get("category") == cat and v.get("area") == area]
    if not vendors:
        found = eo.discover(state, area, cat)
        insights.upsert_vendors(found["results"])
        vendors = found["results"]
    listings = insights.plan(vendors, guests, budget_share)
    researched = [l for l in listings if l["researched"] and l["best"] and l["best"]["estimate"]]
    pick = researched[0] if researched else max(listings, key=vendor_score) if listings else None
    item.update(vendor_count=len(listings), alternatives=[{"place_id": l["place_id"], "name": l["name"],
                                                           "rating": l.get("rating")} for l in listings[:5]])
    if pick:
        item["vendor"] = {k: pick.get(k) for k in ("place_id", "name", "address", "rating", "rating_count",
                                                    "website", "maps_url")}
    if researched:
        b = pick["best"]
        item["estimate"] = {"low": b["estimate"][0], "high": b["estimate"][1], "source": "rate_card",
                            "basis": f"{pick['name']}: {b['option_name']} {b['price_min']}-{b['price_max']} {b['unit']}",
                            "option_name": b["option_name"]}
    elif key:
        try:
            item["estimate"] = {**llm_estimate(event, item, key), "source": "ai_market_estimate"}
        except Exception as e:
            item["estimate"] = {"low": None, "high": None, "source": "unavailable", "basis": f"estimate failed: {e}"}
    else:
        item["estimate"] = {"low": None, "high": None, "source": "unavailable", "basis": "no rate card and no API key"}
    return item


def handle_message(session, text, state, key=None):
    """Apply one organizer message: update the plan with the LLM, then refresh estimates for new items."""
    if session["status"] not in ("PLANNING", "DONE"):
        raise ValueError("calls are running; wait until they finish")
    session["messages"].append({"role": "user", "text": text.strip()[:2000], "ts": eo.now()})
    out = llm_plan(session["messages"], session, key)
    old = {(i["category"], i.get("requirement")): i for i in session["items"]}
    event = {**session.get("event", {}), **{k: v for k, v in (out.get("event") or {}).items() if v not in (None, "", 0, [])}}
    if event.get("date"):
        event["date"] = eo.parse_date(event["date"]) or ""
    changed = any(event.get(k) != session.get("event", {}).get(k) for k in ("area", "guests"))
    session["event"], session["missing"] = event, out.get("missing") or []
    items = []
    for it in out.get("items") or []:
        if it.get("category") not in eo.CATEGORIES:
            continue
        prev = old.get((it["category"], it.get("requirement")))
        items.append(prev if prev and not changed else {**it, "status": "PLANNED"})
    session["items"] = items
    session["status"] = "PLANNING"
    if event.get("area") and event.get("guests"):
        from concurrent.futures import ThreadPoolExecutor
        share = (event.get("budget") or 0) // max(1, len(items)) or None
        todo = [it for it in items if "estimate" not in it]
        with ThreadPoolExecutor(max(1, min(6, len(todo)))) as pool:  # each item = live search + estimate
            list(pool.map(lambda it: estimate_item(state, event, it, key, share), todo))
    say(session, out.get("reply") or "Updated the plan.")
    return session


def totals(session):
    lows = [i["estimate"]["low"] for i in session["items"] if i.get("estimate", {}).get("low") is not None]
    highs = [i["estimate"]["high"] for i in session["items"] if i.get("estimate", {}).get("high") is not None]
    budget = session.get("event", {}).get("budget") or None
    t = {"low": sum(lows), "high": sum(highs), "budget": budget,
         "unestimated": sum(1 for i in session["items"] if i.get("estimate", {}).get("low") is None)}
    t["within_budget"] = None if not budget or not lows else t["low"] <= budget
    t["budget_fit"] = None if not budget or not lows else "within" if t["high"] <= budget else \
        "may_exceed" if t["low"] <= budget else "over"
    return t


def ready_to_confirm(session):
    e = session.get("event", {})
    return bool(session["items"] and e.get("area") and e.get("date") and e.get("guests")
                and all(i.get("vendor") for i in session["items"]))
