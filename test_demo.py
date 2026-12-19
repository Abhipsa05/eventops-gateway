"""End-to-end check of the demo, from a clean state with no keys. Run: python3 test_demo.py"""
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

for k in ("GOOGLE_PLACES_API_KEY", "LIVE_DIALING", "VOICE_PROVIDER", "EVIDENCE_LIVE", "TEST_NUMBERS_FILE"):
    os.environ.pop(k, None)
tmp = tempfile.mkdtemp()
os.environ["EVENTOPS_STATE"] = str(Path(tmp) / "state.json")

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
d = post("/api/discover", {"city": "bengaluru", "category": "catering"})
ids = [p["place_id"] for p in d["results"]]
assert sorted(ids) == ["fx-annapurna", "fx-green-leaf", "fx-royal-feast", "fx-saffron-spoon"], ids
assert all(set(p) == {"place_id", "name", "address", "types", "rating", "website", "business_status", "source"}
           for p in d["results"])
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

# 8. Nothing raw or secret is stored.
saved = Path(os.environ["EVENTOPS_STATE"]).read_text()
assert "places.googleapis" not in saved and "X-Goog" not in saved
srv.shutdown()
print("ALL CHECKS PASSED")
