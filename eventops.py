"""EventOps Gateway core: discover vendors, run test calls, check quotes, weigh evidence.

Stdlib only. Every adapter has a no-key mode (fixtures/simulation) that is the default.
"""
import json
import os
import re
import threading
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import date, datetime, timezone
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).parent
FIXTURES = ROOT / "fixtures"
DATA = ROOT / "data"

EVENT = {
    "name": "Company annual dinner",
    "city": "Bengaluru",
    "category": "catering",
    "date": "2027-02-14",
    "guest_count": 200,
    "dietary_needs": ["veg", "non-veg", "jain"],
}

UNKNOWN, VERBAL_ONLY, WRITTEN_QUOTE, CORROBORATED, CONFLICT = (
    "UNKNOWN", "VERBAL_ONLY", "WRITTEN_QUOTE", "CORROBORATED", "CONFLICT")
NOT_REACHED, COMPLETED, DECLINED = "NOT_REACHED", "COMPLETED", "DECLINED"

# Source types a claim can come from.
LISTING, CALL, QUOTE, PUBLIC = "LISTING", "CALL", "WRITTEN_QUOTE", "PUBLIC_PROFILE"
VERBAL_SOURCES = {CALL}

# Public pages may corroborate who the business is, never date-specific availability or price.
PUBLIC_ALLOWED_FIELDS = {"business_identity"}

FIELDS = ["business_identity", "fssai_license", "availability", "guest_count", "dietary_coverage",
          "price", "taxes", "inclusions", "quote_expiry", "written_quote_promised"]

# How two values of a field are compared once their terms match.
COMPARE = {
    "business_identity": lambda v: re.sub(r"[^a-z0-9]", "", v["name"].lower()),
    "fssai_license": lambda v: re.sub(r"\D", "", str(v)),
    "availability": lambda v: bool(v["available"]),
    "guest_count": int,
    "dietary_coverage": lambda v: tuple(sorted(v)),
    "price": lambda v: int(v["amount"]),
    "taxes": lambda v: bool(v["included"]),
    "inclusions": lambda v: tuple(sorted(v)),
    "quote_expiry": str,
    "written_quote_promised": bool,
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- state store

class Store:
    """JSON file store. Holds only normalized data, never raw API responses."""

    def __init__(self, path=None):
        self.path = Path(path or os.environ.get("EVENTOPS_STATE", DATA / "state.json"))
        self.lock = threading.Lock()

    def empty(self):
        return {"event": EVENT, "vendors": {}, "claims": [], "calls": [], "quotes": [], "followups": []}

    def load(self):
        if not self.path.exists():
            return self.empty()
        return json.loads(self.path.read_text())

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
        tmp.replace(self.path)

    def reset(self):
        with self.lock:
            self.save(self.empty())


def add_claim(state, place_id, field, value, source_type, source_ref, terms=None):
    if source_type == PUBLIC and field not in PUBLIC_ALLOWED_FIELDS:
        raise ValueError(f"public evidence cannot support '{field}'")
    claim = {"place_id": place_id, "field": field, "value": value, "terms": terms or {},
             "source_type": source_type, "source_ref": source_ref, "timestamp": now(),
             "status": UNKNOWN}
    state["claims"].append(claim)
    return claim


def drop_claims(state, place_id, source_type):
    # ponytail: a new call/quote/evidence fetch supersedes the previous one from the same
    # source type; a history of repeated calls would need claim versioning instead.
    state["claims"] = [c for c in state["claims"]
                       if not (c["place_id"] == place_id and c["source_type"] == source_type)]


# ---------------------------------------------------------------- 1. discover

def normalize_place(place_id, name, address, types, rating, website, business_status, source):
    # Business listing fields only: no phone numbers, emails or people's names are kept.
    return {"place_id": place_id, "name": name, "address": address, "types": types or [],
            "rating": rating, "website": website, "business_status": business_status,
            "source": source}


class FixturePlacesAdapter:
    name = "fixture"

    def search(self, city, category):
        rows = json.loads((FIXTURES / "places.json").read_text())
        return [normalize_place(r["id"], r["name"], r["address"], r["types"], r.get("rating"),
                                r.get("website"), r.get("business_status"), "fixture")
                for r in rows
                if r["city"].lower() == city.strip().lower()
                and category.strip().lower() in r["category"]]


class GooglePlacesAdapter:
    """Places API (New) Text Search. Only listing fields are requested via the field mask."""
    name = "google_places"
    URL = "https://places.googleapis.com/v1/places:searchText"
    FIELD_MASK = ("places.id,places.displayName,places.formattedAddress,places.types,"
                  "places.rating,places.websiteUri,places.businessStatus,nextPageToken")

    def __init__(self, api_key, max_pages=2):
        self.api_key, self.max_pages = api_key, max_pages

    def search(self, city, category):
        out, token = [], None
        for _ in range(self.max_pages):
            body = {"textQuery": f"{category} in {city}", "pageSize": 20}
            if token:
                body["pageToken"] = token
            req = urllib.request.Request(self.URL, data=json.dumps(body).encode(), method="POST", headers={
                "Content-Type": "application/json", "X-Goog-Api-Key": self.api_key,
                "X-Goog-FieldMask": self.FIELD_MASK})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = json.load(resp)  # used in memory only, never written to disk
            for p in raw.get("places", []):
                out.append(normalize_place(p["id"], p.get("displayName", {}).get("text", ""),
                                           p.get("formattedAddress", ""), p.get("types"),
                                           p.get("rating"), p.get("websiteUri"),
                                           p.get("businessStatus"), "google_places"))
            token = raw.get("nextPageToken")
            if not token:
                break
        return out


def places_adapter():
    key = os.environ.get("GOOGLE_PLACES_API_KEY")
    return GooglePlacesAdapter(key) if key else FixturePlacesAdapter()


def dedupe(places):
    seen, out = set(), []
    for p in places:
        if p["place_id"] not in seen:
            seen.add(p["place_id"])
            out.append(p)
    return out


def discover(state, city, category, adapter=None):
    adapter = adapter or places_adapter()
    results = dedupe(adapter.search(city, category))
    for p in results:
        if p["place_id"] not in state["vendors"]:
            state["vendors"][p["place_id"]] = p
            add_claim(state, p["place_id"], "business_identity", {"name": p["name"], "address": p["address"]},
                      LISTING, f"{p['source']}:{p['place_id']}")
    return {"adapter": adapter.name, "results": results}


# ---------------------------------------------------------------- 2. call

def call_script(event):
    """Caterer data-verification script. Keys map to the answer fields the organizer records."""
    diet = ", ".join(event["dietary_needs"])
    return [
        ("intro", "Hello, I am an automated assistant calling on behalf of an event organizer. "
                  "This call is not being recorded. I would like to verify a few catering details, "
                  "it takes about two minutes. Is that okay? You can say no at any time."),
        ("business_identity", "Could you please confirm the name of your catering business?"),
        ("fssai_license", "Do you have an F S S A I food license? If so, could you share the license number?"),
        ("availability", f"Are you available to cater on {event['date']}?"),
        ("guest_count", f"Can you serve {event['guest_count']} guests on that day?"),
        ("dietary_coverage", f"Can you cover these dietary needs: {diet}? "
                             "For Jain food, is it prepared separately?"),
        ("price", f"What is your all-in price for {event['guest_count']} guests? "
                  "Does that include G S T and service charges?"),
        ("inclusions", "What exactly does that price include? For example service staff, crockery, "
                       "live counters, transport, setup and cleanup."),
        ("written_quote", "Could you send these details to us as a written quote, and how long will "
                          "the quote stay valid?"),
        ("close", "Thank you for your time. A person from the organizing team may follow up. Goodbye."),
    ]


class SimulatedVoiceAdapter:
    """Plays scripted vendor answers from fixtures/calls.json. Needs no keys, dials nothing."""
    name = "simulated"
    live = False

    def call(self, vendor, event, human_initiated=False):
        scenarios = json.loads((FIXTURES / "calls.json").read_text())
        s = scenarios.get(vendor["place_id"], {"outcome": NOT_REACHED})
        transcript = []
        if s["outcome"] == NOT_REACHED:
            transcript.append({"speaker": "system", "text": "No answer after 30 seconds."})
            return {"outcome": NOT_REACHED, "answers": {}, "transcript": transcript}
        for key, question in call_script(event):
            transcript.append({"speaker": "assistant", "text": question})
            reply = s.get("lines", {}).get(key)
            if reply:
                transcript.append({"speaker": "vendor", "text": reply})
            if key == "intro" and not s.get("consent", True):
                return {"outcome": DECLINED, "answers": {}, "transcript": transcript}
        return {"outcome": COMPLETED, "answers": s["answers"], "transcript": transcript}


def normalize_number(n):
    return re.sub(r"[^\d+]", "", str(n or ""))


class LiveVoiceAdapter:
    """Guard rails for live calls. Off unless LIVE_DIALING=1 and VOICE_PROVIDER is set.

    Only numbers in the test-numbers file marked approved and consenting may be called, and only
    when a person started the call from the UI. The provider (telegram_call.py) dials after check().
    """
    name = "live"
    live = True

    def __init__(self, env=None):
        env = env if env is not None else os.environ
        self.provider = env.get("VOICE_PROVIDER")
        self.enabled = env.get("LIVE_DIALING") == "1" and bool(self.provider)
        path = Path(env.get("TEST_NUMBERS_FILE", DATA / "test_numbers.json"))
        try:
            rows = json.loads(path.read_text()) if path.exists() else []
            self.approved = {normalize_number(r["number"]) for r in rows
                             if r.get("consent") is True and r.get("approved") is True}
        except (ValueError, KeyError, TypeError):
            self.approved = set()  # a broken file approves nothing

    def check(self, number, human_initiated):
        if not self.enabled:
            raise PermissionError("live dialing is off (set LIVE_DIALING=1 and VOICE_PROVIDER)")
        if not human_initiated:
            raise PermissionError("live calls must be started by a person")
        if normalize_number(number) not in self.approved:
            raise PermissionError("number is not an approved, consenting test number")
        return normalize_number(number)


def run_call(state, place_id, adapter=None, human_initiated=False, number=None):
    vendor = state["vendors"][place_id]
    adapter = adapter or SimulatedVoiceAdapter()
    result = adapter.call(vendor, state["event"], human_initiated=human_initiated)
    return record_call(state, place_id, adapter.name, result["outcome"], result["answers"],
                       result["transcript"], human_initiated)


def record_call(state, place_id, adapter_name, outcome, answers, transcript, human_initiated, detail=None):
    if outcome not in (COMPLETED, NOT_REACHED, DECLINED):
        raise ValueError(f"unknown call outcome {outcome!r}")
    call_id = f"call-{len(state['calls']) + 1}"
    answers = answers if outcome == COMPLETED else {}
    record = {"id": call_id, "place_id": place_id, "adapter": adapter_name, "outcome": outcome,
              "answers": answers, "transcript": transcript, "recorded": False, "detail": detail,
              "timestamp": now(), "human_initiated": human_initiated}
    state["calls"].append(record)
    drop_claims(state, place_id, CALL)
    if outcome == COMPLETED:
        add_answer_claims(state, place_id, answers, call_id)
    return record


def add_answer_claims(state, place_id, a, ref):
    ev = state["event"]
    if a.get("business_name"):
        add_claim(state, place_id, "business_identity", {"name": a["business_name"]}, CALL, ref)
    if a.get("fssai_license"):
        add_claim(state, place_id, "fssai_license", str(a["fssai_license"]), CALL, ref)
    if "available" in a:
        add_claim(state, place_id, "availability", {"date": ev["date"], "available": a["available"]},
                  CALL, ref, {"date": ev["date"]})
    if "guest_count" in a:
        add_claim(state, place_id, "guest_count", a["guest_count"], CALL, ref)
    if "dietary_coverage" in a:
        add_claim(state, place_id, "dietary_coverage", sorted(a["dietary_coverage"]), CALL, ref)
    if "inclusions" in a:
        add_claim(state, place_id, "inclusions", norm_list(a["inclusions"]), CALL, ref)
    if "taxes_included" in a:
        add_claim(state, place_id, "taxes", {"included": a["taxes_included"], "amount": None}, CALL, ref)
    if "price" in a:
        add_claim(state, place_id, "price", {"amount": a["price"], "basis": a.get("price_basis", "unspecified")},
                  CALL, ref, price_terms(a.get("price_basis", "unspecified"), ev["date"],
                                         a.get("guest_count"), a.get("inclusions")))
    if "written_quote_promised" in a:
        add_claim(state, place_id, "written_quote_promised", a["written_quote_promised"], CALL, ref)


def price_terms(basis, event_date, guest_count, inclusions):
    return {"basis": basis, "date": event_date, "guest_count": guest_count,
            "inclusions": norm_list(inclusions or [])}


def norm_list(items):
    if isinstance(items, str):
        items = re.split(r"[,;\n]", items)
    return sorted({i.strip().lower() for i in items if i and i.strip()})


def add_followup(state, place_id, note):
    state["followups"].append({"place_id": place_id, "note": note.strip()[:500], "timestamp": now(),
                               "owner": "human"})


# ---------------------------------------------------------------- 3. check: quotes

AMOUNT = re.compile(r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d+)?)", re.I)
DATE = re.compile(r"(\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9},?\s+\d{4})")
DIETS = [("non-veg", r"non[\s-]?veg"), ("vegan", r"\bvegan\b"), ("jain", r"\bjain\b"), ("veg", r"\bveg(etarian)?\b")]


def parse_date(s):
    s = s.replace(",", "").strip()
    for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def parse_amount(s):
    m = AMOUNT.search(s)
    return int(float(m.group(1).replace(",", ""))) if m else None


def extract_quote(text):
    """Pull reviewable fields from a plain-text quote. Missing fields come back as None."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    f = {"business_name": lines[0].title() if lines else None, "event_date": None, "guest_count": None,
         "dietary_coverage": [], "total": None, "price_basis": "unspecified", "taxes_included": None,
         "tax_amount": None, "inclusions": [], "expiry": None}
    for line in lines:
        low = line.lower()
        if f["event_date"] is None and re.search(r"event date|date of event", low) and DATE.search(line):
            f["event_date"] = parse_date(DATE.search(line).group(1))
        elif f["expiry"] is None and re.search(r"valid|expir", low) and DATE.search(line):
            f["expiry"] = parse_date(DATE.search(line).group(1))
        elif f["guest_count"] is None and re.search(r"guest|pax|headcount|persons|covers", low):
            m = re.search(r"\d+", line)
            f["guest_count"] = int(m.group()) if m else None
        elif re.search(r"menu|dietary|coverage", low):
            rest = low
            for tag, pat in DIETS:
                if re.search(pat, rest):
                    f["dietary_coverage"].append(tag)
                    rest = re.sub(pat, "", rest)
        elif low.startswith("inclusions") or low.startswith("includes"):
            f["inclusions"] = norm_list(line.split(":", 1)[-1])
        elif re.search(r"\b(gst|tax)", low) and "total" not in low:
            f["taxes_included"] = "includ" in low and "exclud" not in low
            f["tax_amount"] = parse_amount(line)
        elif "total" in low and f["total"] is None:
            f["total"] = parse_amount(line)
            if re.search(r"all[\s-]?in|all[\s-]?inclusive", low):
                f["price_basis"] = "all_in"
            elif "per plate" in low:
                f["price_basis"] = "per_plate"
    f["dietary_coverage"] = sorted(f["dietary_coverage"])
    return f


def clean_quote_fields(f):
    """Normalize organizer-reviewed fields (form values may arrive as strings)."""
    def to_int(v):
        if v in (None, ""):
            return None
        return int(re.sub(r"[^\d]", "", str(v)) or 0) or None

    def to_bool(v):
        return v if isinstance(v, bool) or v is None else str(v).lower() in ("true", "yes", "1")

    return {"business_name": (f.get("business_name") or "").strip() or None,
            "event_date": parse_date(f["event_date"]) if f.get("event_date") else None,
            "guest_count": to_int(f.get("guest_count")),
            "dietary_coverage": norm_list(f.get("dietary_coverage") or []),
            "total": to_int(f.get("total")),
            "price_basis": f.get("price_basis") or "unspecified",
            "taxes_included": to_bool(f.get("taxes_included")),
            "tax_amount": to_int(f.get("tax_amount")),
            "inclusions": norm_list(f.get("inclusions") or []),
            "expiry": parse_date(f["expiry"]) if f.get("expiry") else None}


def save_quote_draft(state, place_id, filename, text):
    if place_id not in state["vendors"]:
        raise KeyError(place_id)
    q = {"id": f"quote-{len(state['quotes']) + 1}", "place_id": place_id, "filename": filename[:200],
         "extracted": extract_quote(text), "confirmed": None, "timestamp": now()}
    state["quotes"].append(q)
    return q


def confirm_quote(state, quote_id, fields):
    q = next(q for q in state["quotes"] if q["id"] == quote_id)
    f = clean_quote_fields(fields)
    q["confirmed"], q["confirmed_at"] = f, now()
    pid, ref = q["place_id"], f"{q['id']}:{q['filename']}"
    drop_claims(state, pid, QUOTE)
    if f["business_name"]:
        add_claim(state, pid, "business_identity", {"name": f["business_name"]}, QUOTE, ref)
    if f["event_date"]:
        add_claim(state, pid, "availability", {"date": f["event_date"], "available": True}, QUOTE, ref,
                  {"date": f["event_date"]})
    if f["guest_count"]:
        add_claim(state, pid, "guest_count", f["guest_count"], QUOTE, ref)
    if f["dietary_coverage"]:
        add_claim(state, pid, "dietary_coverage", f["dietary_coverage"], QUOTE, ref)
    if f["inclusions"]:
        add_claim(state, pid, "inclusions", f["inclusions"], QUOTE, ref)
    if f["taxes_included"] is not None:
        add_claim(state, pid, "taxes", {"included": f["taxes_included"], "amount": f["tax_amount"]}, QUOTE, ref)
    if f["total"]:
        add_claim(state, pid, "price", {"amount": f["total"], "basis": f["price_basis"]}, QUOTE, ref,
                  price_terms(f["price_basis"], f["event_date"], f["guest_count"], f["inclusions"]))
    if f["expiry"]:
        add_claim(state, pid, "quote_expiry", f["expiry"], QUOTE, ref)
    return q


# ---------------------------------------------------------------- 3. check: public evidence

BLOCKED_DOMAINS = ("instagram.com", "facebook.com", "x.com", "twitter.com", "linkedin.com", "youtube.com",
                   "google.com", "goo.gl", "justdial.com", "zomato.com", "swiggy.com", "wedmegood.com",
                   "weddingwire.in", "sulekha.com")
USER_AGENT = "EventOpsGatewayBot/0.1 (hackathon demo)"


class FixtureEvidenceAdapter:
    name = "fixture"

    def fetch(self, vendor):
        rows = json.loads((FIXTURES / "evidence.json").read_text())
        return rows.get(vendor["place_id"], [])


class OfficialPageEvidenceAdapter:
    """Reads the vendor's own website (from its listing) if robots.txt allows; identity only."""
    name = "official_page"

    def fetch(self, vendor):
        url = vendor.get("website")
        if not url or not url.startswith(("http://", "https://")):
            return []
        host = urllib.parse.urlparse(url).hostname or ""
        if any(host == d or host.endswith("." + d) for d in BLOCKED_DOMAINS):
            return []  # social / aggregator / restricted sources are never fetched
        robots = urllib.robotparser.RobotFileParser(urllib.parse.urljoin(url, "/robots.txt"))
        try:
            robots.read()
        except OSError:
            return []
        if not robots.can_fetch(USER_AGENT, url):
            return []
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read(200_000).decode("utf-8", "replace")
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        if COMPARE["business_identity"]({"name": vendor["name"]}) not in COMPARE["business_identity"]({"name": title}):
            return []
        return [{"field": "business_identity", "value": {"name": vendor["name"]}, "source_ref": url,
                 "page_type": "official_site"}]


def evidence_adapter():
    return OfficialPageEvidenceAdapter() if os.environ.get("EVIDENCE_LIVE") == "1" else FixtureEvidenceAdapter()


def gather_evidence(state, place_id, adapter=None):
    adapter = adapter or evidence_adapter()
    rows = adapter.fetch(state["vendors"][place_id])
    drop_claims(state, place_id, PUBLIC)
    added, rejected = [], []
    for r in rows:
        try:
            added.append(add_claim(state, place_id, r["field"], r["value"], PUBLIC, r["source_ref"]))
        except ValueError as e:
            rejected.append({"field": r["field"], "source_ref": r["source_ref"], "reason": str(e)})
    return {"adapter": adapter.name, "added": len(added), "rejected": rejected}


# ---------------------------------------------------------------- 4. report

def terms_key(c):
    return json.dumps(c.get("terms") or {}, sort_keys=True)


def resolve_field(field, claims):
    """Return (status, note). Only claims on equivalent terms are compared."""
    claims = [c for c in claims if c["source_type"] != PUBLIC or field in PUBLIC_ALLOWED_FIELDS]
    if not claims:
        return UNKNOWN, None
    conflict, agreeing, compared = False, set(), False
    for a, b in combinations(claims, 2):
        if terms_key(a) != terms_key(b):
            continue
        compared = True
        if COMPARE[field](a["value"]) != COMPARE[field](b["value"]):
            conflict = True
        elif a["source_type"] != b["source_type"]:
            agreeing |= {a["source_type"], b["source_type"]}
    note = "terms differ, values not compared" if len(claims) > 1 and not compared else None
    types = {c["source_type"] for c in claims}
    if conflict:
        return CONFLICT, note
    if agreeing:
        return CORROBORATED, note
    if QUOTE in types:
        return WRITTEN_QUOTE, note
    if types & VERBAL_SOURCES:
        return VERBAL_ONLY, note
    return UNKNOWN, note  # listing or public page alone


def inr(n):
    s = str(int(n))
    if len(s) <= 3:
        return f"₹{s}"
    head, tail = s[:-3], s[-3:]
    head = re.sub(r"(\d)(?=(\d{2})+$)", r"\1,", head)
    return f"₹{head},{tail}"


def vendor_report(state, place_id):
    v = state["vendors"][place_id]
    claims = [c for c in state["claims"] if c["place_id"] == place_id]
    fields, flags = {}, []
    for field in FIELDS:
        fc = [c for c in claims if c["field"] == field]
        status, note = resolve_field(field, fc)
        for c in fc:
            c["status"] = status
        fields[field] = {"status": status, "note": note, "claims": fc}
        if status == CONFLICT:
            flags.append(("PRICE" if field == "price" else field.upper()) + "_CONFLICT")

    calls = [c for c in state["calls"] if c["place_id"] == place_id]
    last_call = calls[-1] if calls else None
    quotes = [q for q in state["quotes"] if q["place_id"] == place_id]
    confirmed = [q for q in quotes if q["confirmed"]]
    followups = [f for f in state["followups"] if f["place_id"] == place_id]

    nxt = []
    if fields["price"]["status"] == CONFLICT:
        amounts = " vs ".join(f"{inr(c['value']['amount'])} ({c['source_type'].lower().replace('_', ' ')})"
                              for c in fields["price"]["claims"])
        nxt.append(f"Ask the vendor which price applies ({amounts}) and get a revised written quote")
    for field, info in fields.items():
        if info["status"] == CONFLICT and field != "price":
            nxt.append(f"Resolve conflicting {field.replace('_', ' ')}")
    if last_call and last_call["outcome"] == NOT_REACHED:
        nxt.append("Human follow-up call: the assistant got no answer"
                   + (" (scheduled)" if followups else ""))
    elif last_call and last_call["outcome"] == DECLINED:
        nxt.append("Vendor declined the automated call: a person should reach out")
    elif not last_call:
        nxt.append("Run a test call")
    if quotes and not confirmed:
        nxt.append("Review and confirm the extracted quote fields")
    elif not quotes:
        nxt.append("Request a written quote")
    exp = fields["quote_expiry"]["claims"]
    if exp and exp[-1]["value"] < date.today().isoformat():
        nxt.append(f"Quote expired on {exp[-1]['value']}: request a fresh one")
    if fields["business_identity"]["status"] == UNKNOWN:
        nxt.append("Corroborate business identity from an official page")

    if flags:
        case = "Needs review"
    elif not last_call and not quotes:
        case = "Not started"
    elif (fields["price"]["status"] in (WRITTEN_QUOTE, CORROBORATED)
          and fields["availability"]["status"] in (WRITTEN_QUOTE, CORROBORATED)):
        case = "Ready for decision"
    else:
        case = "Follow-up needed"

    return {"vendor": v, "case_status": case, "flags": flags, "fields": fields, "last_call": last_call,
            "quotes": quotes, "followups": followups, "next_followups": nxt}


def report(state):
    order = {"Needs review": 0, "Follow-up needed": 1, "Ready for decision": 2, "Not started": 3}
    rows = [vendor_report(state, pid) for pid in state["vendors"]]
    return sorted(rows, key=lambda r: (order[r["case_status"]], r["vendor"]["name"]))
