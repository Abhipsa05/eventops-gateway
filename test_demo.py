"""End-to-end check of the demo, from a clean state with no keys. Run: python3 test_demo.py"""
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

os.environ["EVENTOPS_FIXTURES"] = "1"
for k in ("GOOGLE_PLACES_API_KEY", "GOOGLE_API_KEY", "LIVE_DIALING", "VOICE_PROVIDER", "EVIDENCE_LIVE", "TEST_NUMBERS_FILE",
          "TELEGRAM_API_ID", "TELEGRAM_API_HASH"):
    os.environ.pop(k, None)
tmp = tempfile.mkdtemp()
os.environ["EVENTOPS_STATE"] = str(Path(tmp) / "state.json")
os.environ["EVENTOPS_DB"] = str(Path(tmp) / "eventops.db")

import eventops as eo  # noqa: E402
import server  # noqa: E402

srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_port}"


def post(path, body, expect=200):
    req = urllib.request.Request(BASE + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            code, data = r.status, json.load(r)
    except urllib.error.HTTPError as e:
        code, data = e.code, json.load(e)
    assert code == expect, (path, code, data)
    return data


def shortlist():
    with urllib.request.urlopen(BASE + "/api/state") as r:
        return {row["vendor"]["place_id"]: row for row in json.load(r)["shortlist"]}


def upload(pid, name):
    text = (eo.FIXTURES / "quotes" / name).read_text()
    q = post("/api/quote", {"place_id": pid, "filename": name, "text": text})
    return post("/api/quote/confirm", {"quote_id": q["id"], "fields": q["extracted"]})


# Clean reset, no keys: fixture discovery, simulated calls, fixture evidence, live dialing off.
post("/api/reset", {})
with urllib.request.urlopen(BASE + "/api/state") as r:
    cfg = json.load(r)["config"]
assert cfg["places_adapter"] == "fixture" and cfg["evidence_adapter"] == "fixture"
assert cfg["voice_live_enabled"] is False and cfg["recording"] is False
assert shortlist() == {}

# 1. Discover: city/category filter + dedupe by place ID; listing fields only.
d = post("/api/discover", {"area": "Bengaluru", "category": "catering"})
ids = [p["place_id"] for p in d["results"]]
assert sorted(ids) == ["fx-annapurna", "fx-green-leaf", "fx-royal-feast", "fx-saffron-spoon"], ids
assert all(set(p) == {"place_id", "name", "address", "types", "rating", "website", "business_status", "source",
                      "category", "area"} for p in d["results"])
assert not any("phone" in json.dumps(p).lower() for p in d["results"])
post("/api/discover", {"area": "Bengaluru", "category": "astrology"}, expect=400)  # only event-planning categories
post("/api/discover", {"city": "Bengaluru", "category": "catering"})  # re-run adds no duplicates
assert len(shortlist()) == 4

# 2. Acceptance: verbal ₹1,35,000 vs written ₹1,60,000 on the same terms -> PRICE_CONFLICT, Needs review.
SAF = "fx-saffron-spoon"
call = post("/api/call", {"place_id": SAF, "mode": "simulated", "human_initiated": True})
assert call["outcome"] == "COMPLETED" and call["recorded"] is False
assert "automated assistant" in call["transcript"][0]["text"]
assert shortlist()[SAF]["fields"]["price"]["status"] == "VERBAL_ONLY"
q = post("/api/quote", {"place_id": SAF, "filename": "saffron_spoon_quote.txt",
                        "text": (eo.FIXTURES / "quotes" / "saffron_spoon_quote.txt").read_text()})
x = q["extracted"]
assert (x["event_date"], x["guest_count"], x["total"], x["price_basis"], x["expiry"]) == \
    ("2027-02-14", 200, 160000, "all_in", "2027-01-31"), x
assert x["dietary_coverage"] == ["jain", "non-veg", "veg"] and x["taxes_included"] is True and x["tax_amount"] == 24407
assert x["inclusions"] == ["buffet dinner", "crockery and cutlery", "live counter", "service staff", "setup and cleanup"]
post("/api/quote/confirm", {"quote_id": q["id"], "fields": x})
ev = post("/api/evidence", {"place_id": SAF})
assert ev["added"] == 1 and [r["field"] for r in ev["rejected"]] == ["price"], ev  # public page can't support price

row = shortlist()[SAF]
price = row["fields"]["price"]
amounts = sorted(c["value"]["amount"] for c in price["claims"])
assert amounts == [135000, 160000], amounts                      # both amounts kept visible
assert {c["source_type"] for c in price["claims"]} == {"CALL", "WRITTEN_QUOTE"}
assert price["status"] == "CONFLICT" and all(c["status"] == "CONFLICT" for c in price["claims"])
assert "PRICE_CONFLICT" in row["flags"] and row["case_status"] == "Needs review"
assert row["fields"]["business_identity"]["status"] == "CORROBORATED"
assert any(c["source_type"] == "PUBLIC_PROFILE" for c in row["fields"]["business_identity"]["claims"])
assert not any(c["source_type"] == "PUBLIC_PROFILE" for f in ("price", "availability")
               for c in row["fields"][f]["claims"])
for f in ("availability", "guest_count", "inclusions", "dietary_coverage", "taxes"):
    assert row["fields"][f]["status"] == "CORROBORATED", (f, row["fields"][f]["status"])
assert any("₹1,35,000" in n and "₹1,60,000" in n for n in row["next_followups"]), row["next_followups"]
for c in price["claims"]:
    assert {"value", "source_type", "source_ref", "timestamp", "status"} <= set(c)

# 3. No answer -> NOT_REACHED, human follow-up allowed.
GL = "fx-green-leaf"
call = post("/api/call", {"place_id": GL, "mode": "simulated", "human_initiated": True})
assert call["outcome"] == "NOT_REACHED" and call["answers"] == {}
row = shortlist()[GL]
assert row["case_status"] == "Follow-up needed" and row["fields"]["price"]["status"] == "UNKNOWN"
assert any("Human follow-up call" in n for n in row["next_followups"])
post("/api/followup", {"place_id": GL, "note": "Call back after 6pm"})
assert len(shortlist()[GL]["followups"]) == 1 and any("(scheduled)" in n for n in shortlist()[GL]["next_followups"])

# 4. Missing quote -> verbal only, written quote requested.
RF = "fx-royal-feast"
post("/api/call", {"place_id": RF, "mode": "simulated", "human_initiated": True})
row = shortlist()[RF]
assert row["fields"]["price"]["status"] == "VERBAL_ONLY" and row["quotes"] == []
assert row["case_status"] == "Follow-up needed" and "Request a written quote" in row["next_followups"]
assert row["fields"]["business_identity"]["status"] == "UNKNOWN"  # listing alone, no website

# 5. Agreeing call + quote -> CORROBORATED, Ready for decision.
AN = "fx-annapurna"
post("/api/call", {"place_id": AN, "mode": "simulated", "human_initiated": True})
upload(AN, "annapurna_quote.txt")
row = shortlist()[AN]
assert row["fields"]["price"]["status"] == "CORROBORATED" and row["flags"] == []
assert row["case_status"] == "Ready for decision", row["case_status"]

# 6. Only equivalent terms are compared: per-plate verbal vs all-in written is not a conflict.
st = eo.Store(Path(tmp) / "unit.json").empty()
st["vendors"]["v"] = {"place_id": "v"}
eo.add_claim(st, "v", "price", {"amount": 700, "basis": "per_plate"}, eo.CALL, "c", eo.price_terms("per_plate", "2027-02-14", 200, ["a"]))
eo.add_claim(st, "v", "price", {"amount": 160000, "basis": "all_in"}, eo.QUOTE, "q", eo.price_terms("all_in", "2027-02-14", 200, ["a"]))
assert eo.resolve_field("price", [c for c in st["claims"]]) == ("WRITTEN_QUOTE", "terms differ, values not compared")
st["claims"][0]["terms"] = eo.price_terms("all_in", "2027-02-14", 150, ["a"])   # different headcount
st["claims"][0]["value"] = {"amount": 135000, "basis": "all_in"}
assert eo.resolve_field("price", st["claims"])[0] != "CONFLICT"
try:
    eo.add_claim(st, "v", "availability", {"date": "2027-02-14", "available": True}, eo.PUBLIC, "insta")
    raise AssertionError("public evidence must not support availability")
except ValueError:
    pass

# 7. Live dialing guard rails.
post("/api/call", {"place_id": AN, "mode": "live", "human_initiated": True, "test_number": "+911234"}, expect=403)
nums = Path(tmp) / "nums.json"
nums.write_text(json.dumps([{"number": "+910000000001", "approved": True, "consent": True},
                            {"number": "+910000000002", "approved": True, "consent": False}]))
live = eo.LiveVoiceAdapter({"LIVE_DIALING": "1", "VOICE_PROVIDER": "x", "TEST_NUMBERS_FILE": str(nums)})
for number, human in (("+910000000001", False), ("+910000000002", True), ("+919999999999", True)):
    try:
        live.check(number, human)
        raise AssertionError(f"guard let through {number} human={human}")
    except PermissionError:
        pass
live.check("+910000000001", True)  # the only allowed combination

# 8. Request hardening: other origins, non-JSON and malformed bodies are refused with JSON errors.
def raw_post(body, headers):
    req = urllib.request.Request(BASE + "/api/reset", body, headers)
    try:
        urllib.request.urlopen(req)
        return 200
    except urllib.error.HTTPError as e:
        json.load(e)
        return e.code
assert raw_post(b"{}", {"Content-Type": "text/plain"}) == 403                       # CSRF simple request
assert raw_post(b"{}", {"Content-Type": "application/json", "Origin": "http://evil.example"}) == 403
assert raw_post(b"[]", {"Content-Type": "application/json"}) == 400
assert raw_post(b"\xff", {"Content-Type": "application/json"}) == 400
post("/api/quote/confirm", {"quote_id": "quote-1", "fields": []}, expect=400)

# 9. Live (Telegram) answer path, without Telegram: number normalization + organizer-typed answers.
live2 = eo.LiveVoiceAdapter({"LIVE_DIALING": "1", "VOICE_PROVIDER": "telegram", "TEST_NUMBERS_FILE": str(nums)})
assert live2.check("+91 00000-00001", True) == "+910000000001"
bad = Path(tmp) / "bad.json"; bad.write_text("{not json")
assert eo.LiveVoiceAdapter({"LIVE_DIALING": "1", "VOICE_PROVIDER": "telegram", "TEST_NUMBERS_FILE": str(bad)}).approved == set()
typed = server.clean_answers({"business_name": "Royal Feast Catering Co.", "fssai_license": "1122 3344 5566 77",
                              "available": "yes", "guest_count": "200", "price": "1,42,000", "price_basis": "all_in",
                              "taxes_included": "yes", "dietary_coverage": ["veg", "jain"], "inclusions": ["buffet dinner"],
                              "written_quote_promised": "no"})
assert typed["price"] == 142000 and typed["available"] is True and typed["written_quote_promised"] is False
st2 = eo.Store(Path(tmp) / "u2.json").empty()
st2["vendors"]["v"] = {"place_id": "v"}
rec = eo.record_call(st2, "v", "telegram", "COMPLETED", typed, [], True)
fields = {c["field"] for c in st2["claims"]}
assert {"business_identity", "fssai_license", "availability", "price", "written_quote_promised"} <= fields, fields
rec = eo.record_call(st2, "v", "telegram", "NOT_REACHED", typed, [], True, "no answer within 45s")
assert rec["answers"] == {} and not [c for c in st2["claims"] if c["source_type"] == "CALL"]
assert [k for k, _ in eo.call_script(eo.EVENT)][0] == "intro" and "automated assistant" in eo.call_script(eo.EVENT)[0][1]

# 10. Live agent call routes end to end over HTTP, with a fake Telegram+Gemini caller (no network).
import time as _time
class FakeCaller:
    def agent_call(self, number, event, live, vendor=None):
        if number != "+910000000001":
            return {"outcome": "NOT_REACHED", "detail": "no answer within 45s", "answers": {}, "transcript": []}
        live.update(status="IN_CALL", transcript=[{"speaker": "assistant", "text": "Hello, I'm an automated assistant"}])
        _time.sleep(0.3)
        return {"outcome": "COMPLETED", "detail": "all covered", "transcript": live["transcript"],
                "answers": {"business_name": "Royal Feast Catering", "price": 150000, "price_basis": "all_in",
                            "available": True, "guest_count": 200, "taxes_included": True}}
server._caller = FakeCaller()
os.environ.update({"LIVE_DIALING": "1", "VOICE_PROVIDER": "telegram", "TEST_NUMBERS_FILE": str(nums)})
nums.write_text(json.dumps([{"number": "+910000000001", "approved": True, "consent": True},
                            {"number": "+910000000003", "approved": True, "consent": True}]))
def wait_done(live_id):
    for _ in range(50):
        st = post("/api/call/status", {"live_id": live_id})
        if st["status"] == "DONE":
            return st
        _time.sleep(0.1)
    raise AssertionError("live call never finished")
r = post("/api/call", {"place_id": RF, "mode": "live", "human_initiated": True, "test_number": "+91 00000 00001"})
post("/api/call", {"place_id": RF, "mode": "live", "human_initiated": True, "test_number": "+910000000001"}, expect=403)
st = wait_done(r["live_id"])
assert st["result"]["adapter"] == "telegram" and st["result"]["outcome"] == "COMPLETED", st
row = shortlist()[RF]
assert row["fields"]["price"]["claims"][0]["value"]["amount"] == 150000 and row["fields"]["business_identity"]["status"]
r = post("/api/call", {"place_id": RF, "mode": "live", "human_initiated": True, "test_number": "+910000000003"})
assert wait_done(r["live_id"])["result"]["outcome"] == "NOT_REACHED"
post("/api/call", {"place_id": RF, "mode": "live", "human_initiated": False, "test_number": "+910000000001"}, expect=403)
for k in ("LIVE_DIALING", "VOICE_PROVIDER", "TEST_NUMBERS_FILE"):
    os.environ.pop(k)

# 11. Insights DB: every finished call is stored with its facts; vendors persist from discovery.
with urllib.request.urlopen(BASE + "/api/insights") as r:
    ins = {v["place_id"]: v for v in json.load(r)["vendors"]}
assert {"fx-saffron-spoon", "fx-green-leaf", "fx-royal-feast", "fx-annapurna"} <= set(ins), sorted(ins)
saf = {f["key"]: f["value"] for f in ins["fx-saffron-spoon"]["facts"]}
assert saf["price"] == "135000" and saf["price_basis"] == "all_in", saf
assert ins["fx-green-leaf"]["outcome"] == "NOT_REACHED" and ins["fx-green-leaf"]["facts"] == []
assert ins["fx-royal-feast"]["outcome"] == "NOT_REACHED"  # latest call wins (the fake live no-answer)
import sqlite3
con = sqlite3.connect(os.environ["EVENTOPS_DB"])
assert con.execute("SELECT COUNT(*) FROM vendors").fetchone()[0] >= 4
assert con.execute("SELECT COUNT(*) FROM calls WHERE adapter='telegram'").fetchone()[0] == 2
assert con.execute("SELECT value FROM facts WHERE key='business_name' AND place_id='fx-royal-feast'").fetchone()[0] == "Royal Feast Catering"

# 11b. Rate cards: options stored per vendor, market summary per (category, unit).
ann = ins["fx-annapurna"]
assert {r["option_name"] for r in ann["rates"]} == {"Veg buffet", "Non-veg buffet", "Live dosa counter"}, ann["rates"]
with urllib.request.urlopen(BASE + "/api/insights") as r:
    mk = {(m["category"], m["unit"]): m for m in json.load(r)["market"]}
plate = mk[("catering", "per plate")]
assert plate["vendors"] == 2 and plate["low"] == 550 and plate["high"] == 950, plate  # saffron + annapurna (royal's latest call was not reached)
assert mk[("catering", "per event")]["low"] == 12000
import voice_agent as va
merged = {}
va.merge_answers(merged, {"options": [{"name": "Main hall", "price_min": 150000}]})
va.merge_answers(merged, {"options": [{"name": "main hall", "price_max": 200000, "capacity_max": 600}], "max_capacity": 600})
assert merged["options"] == [{"name": "main hall", "price_min": 150000, "price_max": 200000, "capacity_max": 600}] and merged["max_capacity"] == 600
p_ = va.system_prompt(eo.EVENT, {"name": "Z Hall", "category": "venue"})
assert "NOT a booking" in p_ and "automated assistant" in p_ and eo.EVENT["date"] not in p_
assert server.clean_answers({"options": [{"name": "Lawn", "price_min": "90000", "unit": "per day"}, {"bad": 1}], "advance_percent": 30}) == \
    {"options": [{"name": "Lawn", "price_min": "90000", "unit": "per day"}], "advance_percent": 30}

# 11c. Plan & book: ranking with estimates, booking requests, availability call folds into the request.
with urllib.request.urlopen(BASE + "/book") as r:
    page = r.read()
    assert b"Plan &amp; Book" in page and b"chatForm" in page and b"Confirm &amp; start calls" in page
pl = post("/api/plan", {"area": "Bengaluru", "category": "catering", "event_date": "2027-03-06", "guests": 200, "budget": 140000})
top = pl["listings"][0]
assert top["researched"] and top["best"]["estimate"] == [110000, 130000] and top["best"]["fits_budget"] is True, top["best"]
assert top["place_id"] == "fx-saffron-spoon" and not pl["listings"][-1]["researched"]   # cheapest fitting first, unresearched last
ann_l = next(l for l in pl["listings"] if l["place_id"] == "fx-annapurna")
assert next(o for o in ann_l["options"] if o["option_name"] == "Veg buffet")["fits_capacity"] is True
assert next(o for o in ann_l["options"] if o["option_name"] == "Live dosa counter")["estimate"] == [12000, 12000]  # per event, not x guests
cached = post("/api/plan", {"area": "Bengaluru", "category": "catering", "guests": 200, "cached": True})
assert cached["adapter"] == "cached" and len(cached["listings"]) == len(pl["listings"])
post("/api/plan", {"area": "Bengaluru", "category": "catering", "guests": 0}, expect=400)
bk = post("/api/bookings", {"place_id": "fx-annapurna", "option_name": "Veg buffet", "event_date": "2027-03-06", "guests": 200, "budget": 140000})
assert bk["status"] == "DRAFT" and (bk["estimate_low"], bk["estimate_high"]) == (120000, 140000)
post("/api/bookings/status", {"id": bk["id"], "status": "PAID_BY_APP"}, expect=400)   # no such status: the app never books/pays
class BookingCaller:
    def agent_call(self, number, event, live, vendor=None):
        assert vendor["booking"]["event_date"] == "2027-03-06" and vendor["booking"]["guests"] == 200
        return {"outcome": "COMPLETED", "detail": None, "transcript": [], "answers": {
            "available": True, "quoted_total": 132000, "advance_percent": 25, "hold_days": 3,
            "cancellation_policy": "50% refund up to 15 days before",
            "booking_steps": ["Share final menu", "Pay 25% advance by UPI", "Sign agreement"]}}
server._caller = BookingCaller()
os.environ.update({"LIVE_DIALING": "1", "VOICE_PROVIDER": "telegram", "TEST_NUMBERS_FILE": str(nums)})
r = post("/api/call", {"place_id": "fx-annapurna", "mode": "live", "human_initiated": True, "test_number": "+910000000001", "booking_id": bk["id"]})
wait_done(r["live_id"])
with urllib.request.urlopen(BASE + "/api/bookings") as r:
    b = next(x for x in json.load(r)["bookings"] if x["id"] == bk["id"])
assert b["status"] == "QUOTE_RECEIVED" and b["quoted_total"] == 132000 and b["advance_percent"] == 25 and b["hold_days"] == 3, b
assert b["booking_steps"] == ["Share final menu", "Pay 25% advance by UPI", "Sign agreement"]  # order kept
assert not any(c["source_ref"] == shortlist()["fx-annapurna"]["last_call"]["id"] and c["field"] in ("availability", "price")
               for f in shortlist()["fx-annapurna"]["fields"].values() for c in f["claims"])  # booking date never pollutes event claims
post("/api/call", {"place_id": "fx-saffron-spoon", "mode": "live", "human_initiated": True, "test_number": "+910000000001", "booking_id": bk["id"]}, expect=400)
for k in ("LIVE_DIALING", "VOICE_PROVIDER", "TEST_NUMBERS_FILE"):
    os.environ.pop(k)

# 11d. Chat planner: message -> plan with estimates -> confirm -> sequential availability calls -> results.
import planner
post("/api/discover", {"area": "Bengaluru", "category": "decor"})          # fixture vendors, before the fake key
def fake_plan(messages, plan, key):
    said = " ".join(m["text"] for m in messages if m["role"] == "user")
    have_date = "6 March" in said
    return {"reply": "Got it." if have_date else "What date is the event?",
            "event": {"event_type": "reception", "area": "Bengaluru", "guests": 200, "budget": 400000,
                      "date": "2027-03-06" if have_date else ""},
            "items": [{"category": "catering", "requirement": "veg buffet for 200", "priority": "must"},
                      {"category": "decor", "requirement": "stage and entrance decor", "priority": "nice"}],
            "missing": [] if have_date else ["date"]}
estimates = []
def fake_estimate(event, item, key):
    estimates.append(item["category"])
    return {"low": 60000, "high": 90000, "basis": "typical stage + entrance package", "notes": ""}
planner.llm_plan, planner.llm_estimate = fake_plan, fake_estimate
real_key, eo.google_api_key = eo.google_api_key, lambda: "test-key"
def wait_plan(sid, until):
    for _ in range(100):
        v = post("/api/planner/get", {"id": sid})
        if until(v):
            return v
        _time.sleep(0.1)
    raise AssertionError(f"planner stuck: {v['status']} {v['messages'][-1]}")
sid = post("/api/planner/new", {})["id"]
post("/api/planner/message", {"id": sid, "text": "Reception in Bengaluru for 200 guests, budget 4 lakh, veg food"})
v = wait_plan(sid, lambda v: v["status"] == "PLANNING" and v["messages"][-1]["role"] == "assistant")
assert not v["ready"] and v["missing"] == ["date"] and v["messages"][-1]["text"] == "What date is the event?"
cat_item = next(i for i in v["items"] if i["category"] == "catering")
assert cat_item["estimate"]["source"] == "rate_card" and cat_item["estimate"]["low"] == 110000, cat_item["estimate"]  # saffron veg x200
dec_item = next(i for i in v["items"] if i["category"] == "decor")
assert dec_item["estimate"]["source"] == "ai_market_estimate" and dec_item["vendor"]["name"] == "Bloom Floral Decor"
assert v["totals"] == {"low": 170000, "high": 220000, "budget": 400000, "unestimated": 0, "within_budget": True, "budget_fit": "within"}
assert planner.totals({"event": {"budget": 1000000}, "items": [{"estimate": {"low": 440000, "high": 1435000}}]})["budget_fit"] == "may_exceed"
post("/api/planner/confirm", {"id": sid, "human_initiated": True}, expect=403)  # live dialing off -> refused
post("/api/planner/message", {"id": sid, "text": "It's on 6 March"})
v = wait_plan(sid, lambda v: v["status"] == "PLANNING" and v["messages"][-1]["role"] == "assistant")
assert v["ready"] and v["event"]["date"] == "2027-03-06" and estimates == ["decor"]  # unchanged items keep their estimate
class PlanCaller:
    def agent_call(self, number, event, live, vendor=None):
        b = vendor["booking"]
        assert (b["event_date"], b["guests"]) == ("2027-03-06", 200)
        if vendor["category"] == "decor":
            return {"outcome": "COMPLETED", "detail": None, "transcript": [], "answers": {"available": False}}
        assert b["target_price"] and b["ceiling_price"] == 130000 and b["target_price"] <= b["ceiling_price"]
        return {"outcome": "COMPLETED", "detail": None, "transcript": [], "answers": {
            "available": True, "initial_quote": 140000, "final_quote": 125000, "advance_percent": 20, "hold_days": 2,
            "concessions": ["free welcome drinks", "advance reduced to 20%"], "negotiation_notes": "Moved after market range",
            "booking_steps": ["Confirm menu", "Pay 20% advance"]}}
    order = []
server._caller = PlanCaller()
_real_agent_call = PlanCaller.agent_call
def _tracking(self, number, event, live, vendor=None):
    PlanCaller.order.append(vendor["category"])
    return _real_agent_call(self, number, event, live, vendor)
PlanCaller.agent_call = _tracking
os.environ.update({"LIVE_DIALING": "1", "VOICE_PROVIDER": "telegram", "TEST_NUMBERS_FILE": str(nums)})
post("/api/planner/confirm", {"id": sid, "human_initiated": False}, expect=403)  # a person must start the calls
post("/api/planner/confirm", {"id": sid, "human_initiated": True})
v = wait_plan(sid, lambda v: v["status"] == "DONE")
items = {i["category"]: i for i in v["items"]}
assert items["catering"]["status"] == "QUOTE_RECEIVED" and items["catering"]["quoted_total"] == 125000
assert items["decor"]["status"] == "NOT_AVAILABLE"
texts = [m["text"] for m in v["messages"]]
assert PlanCaller.order == ["decor", "catering"]  # unverified (AI-estimated) vendor called first
assert any("opened at ₹140,000, negotiated down to ₹125,000 (saved ₹15,000, 11%)" in x and "within the estimate" in x
           and "free welcome drinks" in x and "Pay 20% advance" in x for x in texts), texts
assert items["catering"]["initial_quote"] == 140000 and items["catering"]["concessions"][0] == "free welcome drinks"
assert "₹15,000 below the vendors' opening prices" in texts[-1], texts[-1]
with urllib.request.urlopen(BASE + "/api/bookings") as r:
    nb = next(x for x in json.load(r)["bookings"] if x["quoted_total"] == 125000)
assert nb["initial_quote"] == 140000 and nb["target_price"] and nb["negotiation_notes"] == "Moved after market range"
assert any("not available" in x for x in texts) and "All calls done" in texts[-1] and "₹125,000" in texts[-1]
p_ = __import__("voice_agent").system_prompt(eo.EVENT, {"name": "X", "category": "catering", "booking": {
    "event_date": "2027-03-06", "guests": 300, "target_price": 175000, "ceiling_price": 270000, "estimate_low": 135000, "estimate_high": 270000}})
assert "NEGOTIATE" in p_ and "Never invent competing quotes" in p_ and "can NOT confirm" in p_
post("/api/planner/booked", {"id": sid, "category": "catering"})
v = post("/api/planner/get", {"id": sid})
assert next(i for i in v["items"] if i["category"] == "catering")["status"] == "BOOKED_BY_ORGANIZER"
eo.google_api_key = real_key
for k in ("LIVE_DIALING", "VOICE_PROVIDER", "TEST_NUMBERS_FILE"):
    os.environ.pop(k)

# 11e. Rehearsal persona: consistent hidden prices with a floor; nothing dialed.
import importlib.util
if importlib.util.find_spec("audioop"):  # rehearsal needs audioop (Python <= 3.12)
    import rehearsal_call
    pv = rehearsal_call.persona({"place_id": "p1", "name": "MS Caterer", "category": "catering", "address": "Whitefield",
                                 "booking": {"event_date": "2027-03-06", "guests": 300, "target_price": 176000,
                                             "estimate_low": 135000, "estimate_high": 270000}})
    assert "Rs 229,000" in pv and "never below Rs 202,000" in pv and "free welcome drinks" in pv and "2027-03-06" in pv

# 12. Category profiles drive the script and the report (generic vendor types).
assert {"catering", "venue", "photography", "decor"} <= set(eo.CATEGORIES)
keys = [k for k, _ in eo.call_script(eo.EVENT, "venue")]
assert "max_capacity" in keys and "fssai_license" not in keys and keys[0] == "intro"
assert "fssai_license" in eo.vendor_fields({"category": "catering"}) and "drone" in eo.vendor_fields({"category": "photography"})
assert eo.compare_key("deliverables", ["Album", "video"]) == eo.compare_key("deliverables", ["video ", "album"])
chunk = {"uri": "https://maps.google.com/maps?cid=123", "title": "X - Google Maps",
         "text": "**Title:** X Studio\n* **Address:** 1 MG Rd\n* **Rating:** 4.4 (1,214 reviews)\n* **Phone:** +91 99999 99999\n* **Website:** https://x.example/"}
pl = eo.MapsGroundingPlacesAdapter.parse(chunk)
assert pl["place_id"] == "gmaps-cid:123" and pl["rating"] == 4.4 and pl["rating_count"] == 1214 and "phone" not in json.dumps(pl).lower()

# 13. Nothing raw or secret is stored.
saved = Path(os.environ["EVENTOPS_STATE"]).read_text()
assert "places.googleapis" not in saved and "X-Goog" not in saved
srv.shutdown()
print("ALL CHECKS PASSED")
