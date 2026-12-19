"""EventOps Gateway HTTP server (stdlib). Run: python3 server.py [--reset] [--port 8000]"""
import argparse
import json
import logging
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import eventops as eo
import insights
import planner

STATIC = eo.ROOT / "static"
MAX_BODY = 1_000_000
store = eo.Store()

# Live (Telegram) calls in progress: key -> {place_id, user_id, number, transcript}
# ponytail: in-memory only (live status for polling); finished calls are persisted via record_call.
LIVE, LIVE_LOCK = {}, threading.Lock()
_caller = None


_caller_lock = threading.Lock()


def caller():
    global _caller
    with _caller_lock:  # separate from LIVE_LOCK so a slow login never blocks finishing a call
        if _caller is None:
            if eo.LiveVoiceAdapter().provider == "rehearsal":  # AI plays the vendor; nothing is dialed
                import rehearsal_call
                _caller = rehearsal_call.RehearsalCaller()
            else:
                import telegram_call  # optional dependency, only imported for live calls
                _caller = telegram_call.TelegramCaller()
        return _caller


PROVIDERS = ("telegram", "rehearsal")


def provider():
    return eo.LiveVoiceAdapter().provider


def config():
    live = eo.LiveVoiceAdapter()
    return {"places_adapter": eo.places_adapter().name, "evidence_adapter": eo.evidence_adapter().name,
            "voice_live_enabled": live.enabled, "voice_provider": live.provider if live.enabled else None,
            "approved_test_numbers": len(live.approved), "recording": False, "event": eo.EVENT,
            "sample_quotes": sorted(p.name for p in (eo.FIXTURES / "quotes").glob("*.txt")),
            "categories": {k: v["label"] for k, v in eo.CATEGORIES.items()},
            "default_test_number": next(iter(sorted(live.approved)), None)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self.send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if self.path in ("/book", "/book.html"):
            return self.send(200, (STATIC / "book.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/bookings":
            return self.send(200, {"bookings": insights.bookings(), "statuses": insights.BOOKING_STATUSES})
        if self.path == "/api/insights":
            return self.send(200, {"vendors": insights.overview(), "market": insights.market()})
        if self.path == "/api/state":
            with store.lock:
                state = store.load()
            return self.send(200, {"config": config(), "shortlist": eo.report(state), "calls": state["calls"]})
        m = re.fullmatch(r"/samples/([\w.-]+\.txt)", self.path)
        if m and (eo.FIXTURES / "quotes" / m.group(1)).is_file():
            return self.send(200, (eo.FIXTURES / "quotes" / m.group(1)).read_bytes(), "text/plain; charset=utf-8")
        self.send(404, {"error": "not found"})

    def same_origin(self):
        # Blocks other web pages (CSRF) and DNS rebinding from driving this local server.
        host = self.headers.get("Host", "")
        if not re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d+)?", host):
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://{host}",):
            return False
        return self.headers.get("Content-Type", "").split(";")[0].strip() == "application/json"

    def do_POST(self):
        if not self.same_origin():
            return self.send(403, {"error": "cross-origin or non-JSON request refused"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self.send(400, {"error": "bad Content-Length"})
        if length > MAX_BODY:
            return self.send(413, {"error": "body too large"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self.send(400, {"error": "invalid JSON"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "JSON body must be an object"})

        live_routes = {"/api/call/status": self.live_status, "/api/call/hangup": self.live_hangup,
                       "/api/planner/new": lambda b: planner.new_session(), "/api/planner/get": planner_view,
                       "/api/planner/message": planner_message, "/api/planner/confirm": planner_confirm,
                       "/api/planner/stop": planner_stop, "/api/planner/booked": planner_booked}
        route = {"/api/reset": self.reset, "/api/discover": self.discover, "/api/call": self.call,
                 "/api/followup": self.followup, "/api/quote": self.quote,
                 "/api/quote/confirm": self.confirm, "/api/evidence": self.evidence, "/api/plan": self.plan,
                 "/api/bookings": self.create_booking, "/api/bookings/status": self.booking_status}.get(self.path)
        try:
            if self.path == "/api/call" and body.get("mode") == "live":
                return self.send(200, self.live_dial(body))  # rings outside the state lock
            if self.path in live_routes:
                return self.send(200, live_routes[self.path](body))
            if not route:
                return self.send(404, {"error": "not found"})
            with store.lock:
                state = store.load()
                if self.path != "/api/reset" and body.get("place_id") not in (None, *state["vendors"]):
                    return self.send(404, {"error": "unknown vendor"})
                result = route(state, body)
                if self.path != "/api/reset":
                    store.save(state)
            self.send(200, result)
        except PermissionError as e:
            logging.warning("POST %s refused: %s", self.path, e)
            self.send(403, {"error": str(e)})
        except ConnectionError as e:
            self.send(409, {"error": str(e)})
        except (KeyError, ValueError, TypeError, AttributeError, LookupError, StopIteration) as e:
            self.send(400, {"error": f"{type(e).__name__}: {e}"})
        except Exception as e:  # telephony/network failures: report, don't drop the connection
            logging.exception("POST %s failed", self.path)
            self.send(502, {"error": f"{type(e).__name__}: {e}"})

    # ---- local routes (run under store.lock)
    def reset(self, state, body):
        store.save(store.empty())
        return {"ok": True}

    def discover(self, state, body):
        area = str(body.get("area") or body.get("city") or "").strip()[:120]
        category = str(body.get("category", "")).strip()
        if not area or not category:
            raise ValueError("area and category are required")
        result = eo.discover(state, area, category)
        insights.upsert_vendors(result["results"])
        return result

    def call(self, state, body):
        rec = eo.run_call(state, body["place_id"], eo.SimulatedVoiceAdapter(),
                          human_initiated=body.get("human_initiated") is True)
        insights.store_call(state["vendors"][body["place_id"]], state["event"], rec, use_llm=False)
        return rec

    def followup(self, state, body):
        eo.add_followup(state, body["place_id"], str(body.get("note") or "Human follow-up call"))
        return {"ok": True}

    def quote(self, state, body):
        text = str(body.get("text", ""))
        if not text.strip():
            raise ValueError("quote text is empty (upload a .txt quote)")
        return eo.save_quote_draft(state, body["place_id"], str(body.get("filename", "upload.txt")), text)

    def confirm(self, state, body):
        fields = body.get("fields", {})
        if not isinstance(fields, dict):
            raise ValueError("fields must be an object")
        return eo.confirm_quote(state, body["quote_id"], fields)

    def evidence(self, state, body):
        return eo.gather_evidence(state, body["place_id"])

    # ---- plan & book (no booking is confirmed and no payment is taken by this app)
    def plan(self, state, body):
        guests = int(body.get("guests") or 0)
        budget = int(body["budget"]) if str(body.get("budget") or "").strip() else None
        if not 0 < guests <= 100000:
            raise ValueError("guests must be between 1 and 100000")
        if body.get("cached"):  # re-rank vendors already found (e.g. after a call) without searching again
            area, cat = str(body.get("area", "")).strip(), body.get("category")
            found = {"adapter": "cached", "results": [v for v in state["vendors"].values()
                                                      if v.get("category") == cat and v.get("area") == area]}
        else:
            found = self.discover(state, body)
        return {"adapter": found["adapter"], "listings": insights.plan(found["results"], guests, budget)}

    def create_booking(self, state, body):
        pid = body["place_id"]
        v = state["vendors"][pid]
        guests = int(body["guests"])
        budget = int(body["budget"]) if str(body.get("budget") or "").strip() else None
        event_date = eo.parse_date(str(body["event_date"]))
        if not event_date:
            raise ValueError("event_date must be YYYY-MM-DD")
        listing = insights.plan([v], guests, budget)[0]
        opt = next((o for o in listing["options"] if o["option_name"] == body.get("option_name")), None)
        bid = insights.create_booking(pid, v.get("category"), body.get("option_name"), event_date, guests, budget,
                                      opt["estimate"] if opt else None)
        return insights.get_booking(bid)

    def booking_status(self, state, body):
        return insights.set_booking(int(body["id"]), status=body.get("status"), notes=body.get("notes"))

    # ---- live Telegram calls (Gemini agent holds the conversation)
    def live_dial(self, body):
        with store.lock:
            state = store.load()
        place_id = body.get("place_id")
        if place_id not in state["vendors"]:
            raise KeyError("unknown vendor")
        number = eo.LiveVoiceAdapter().check(body.get("test_number"), body.get("human_initiated") is True)
        if provider() not in PROVIDERS:
            raise PermissionError("VOICE_PROVIDER must be telegram or rehearsal")
        tg = caller()  # fail fast (403) if the caller account is not logged in
        key = uuid.uuid4().hex
        with LIVE_LOCK:
            if any(c["number"] == number and c["status"] not in ("DONE",) for c in LIVE.values()):
                raise PermissionError("a live call to that number is already in progress")
            LIVE[key] = {"place_id": place_id, "number": number, "status": "DIALING", "transcript": [],
                         "answers": {}, "result": None}
        vendor = dict(state["vendors"][place_id])
        if body.get("booking_id"):
            b = insights.get_booking(int(body["booking_id"]))
            if not b or b["place_id"] != place_id:
                raise KeyError("booking request not found for this vendor")
            vendor["booking"] = b
            insights.set_booking(b["id"], status="CHECKING_AVAILABILITY")
        threading.Thread(target=run_live_call, args=(tg, key, place_id, number, state["event"], vendor),
                         daemon=True).start()
        return {"status": "DIALING", "live_id": key}

    def live_status(self, body):
        with LIVE_LOCK:
            c = LIVE[body["live_id"]]
            return {"status": c["status"], "transcript": list(c["transcript"]), "answers": dict(c["answers"]),
                    "result": c["result"]}

    def live_hangup(self, body):
        with LIVE_LOCK:
            LIVE[body["live_id"]]["hangup"] = True
        return {"ok": True}


def run_live_call(tg, key, place_id, number, event, vendor):
    live = LIVE[key]
    try:
        res = tg.agent_call(number, event, live, vendor)
    except Exception as e:
        logging.exception("live call failed")
        res = {"outcome": eo.NOT_REACHED, "detail": f"{type(e).__name__}: {e}", "answers": {},
               "transcript": [{"speaker": "system", "text": f"call failed: {e}"}]}
    answers = clean_answers(res["answers"])
    booking = vendor.pop("booking", None)
    # A booking check is for its own date/headcount, so it must not become an event-date availability/price claim.
    claim_answers = {k: v for k, v in answers.items() if not booking or k not in ("available", "price", "guest_count")}
    with store.lock:
        state = store.load()
        rec = eo.record_call(state, place_id, provider() or "telegram", res["outcome"], claim_answers,
                             res["transcript"], True, res["detail"])
        store.save(state)
    rec = {**rec, "answers": answers}
    try:
        insights.store_call(vendor, event, rec, use_llm=True)
        if booking:
            insights.booking_from_call(booking["id"], answers, rec)
    except Exception:
        logging.exception("storing call insights failed")
    with LIVE_LOCK:
        live.update(status="DONE", result=rec)


# ---------------------------------------------------------------- chat planner
PLAN_LOCKS, PLAN_STOP = {}, set()


def plan_lock(sid):
    with LIVE_LOCK:
        return PLAN_LOCKS.setdefault(sid, threading.Lock())


def planner_view(body):
    s = planner.load(int(body["id"]))
    current = next((c for c in reversed(s.get("calls", [])) if c.get("live_id") in LIVE
                    and LIVE[c["live_id"]]["status"] != "DONE"), None)
    live = None
    if current:
        with LIVE_LOCK:
            c = LIVE[current["live_id"]]
            live = {"category": current["category"], "vendor": current["vendor"], "status": c["status"],
                    "transcript": list(c["transcript"]), "live_id": current["live_id"]}
    return {**s, "totals": planner.totals(s), "ready": planner.ready_to_confirm(s), "live": live,
            "live_enabled": eo.LiveVoiceAdapter().enabled, "rehearsal": provider() == "rehearsal"}


def planner_message(body):
    sid, text = int(body["id"]), str(body.get("text") or "").strip()
    if not text:
        raise ValueError("message is empty")
    with plan_lock(sid):
        s = planner.load(sid)
        if s["status"] not in ("PLANNING", "DONE"):
            raise ValueError("please wait: I'm still working on the last step")
        s["status"] = "THINKING"
        s["messages"].append({"role": "user", "text": text[:2000], "ts": eo.now(), "pending": True})
        planner.save(s)
    threading.Thread(target=_plan_turn, args=(sid, text), daemon=True).start()
    return {"ok": True}


def _plan_turn(sid, text):
    with plan_lock(sid):
        s = planner.load(sid)
        s["messages"] = [m for m in s["messages"] if not m.get("pending")]
        s["status"] = "PLANNING"
        try:
            with store.lock:
                state = store.load()
            planner.handle_message(s, text, state, eo.google_api_key())
            with store.lock:  # keep vendors found during planning for the console and calls
                cur = store.load()
                for pid, v in state["vendors"].items():
                    cur["vendors"].setdefault(pid, v)
                cur["claims"] += [c for c in state["claims"] if c["place_id"] not in {x["place_id"] for x in cur["claims"]}]
                store.save(cur)
        except Exception as e:
            logging.exception("planner turn failed")
            if not s["messages"] or s["messages"][-1]["role"] != "user":
                s["messages"].append({"role": "user", "text": text, "ts": eo.now()})
            planner.say(s, f"Sorry, something went wrong while planning ({type(e).__name__}: {e}). Please try again.", "error")
        planner.save(s)


def planner_confirm(body):
    sid = int(body["id"])
    live = eo.LiveVoiceAdapter()
    number = live.check(next(iter(sorted(live.approved)), None), body.get("human_initiated") is True)
    if live.provider not in PROVIDERS:
        raise PermissionError("VOICE_PROVIDER must be telegram or rehearsal")
    tg = caller()
    with plan_lock(sid):
        s = planner.load(sid)
        if not planner.ready_to_confirm(s):
            raise ValueError("the plan needs an area, date, guest count and a vendor for every item first")
        if s["status"] not in ("PLANNING", "DONE"):
            raise ValueError("calls are already running")
        cats = body.get("categories") or [i["category"] for i in s["items"]]
        s["status"] = "CALLING"
        s["messages"].append({"role": "user", "text": "Confirmed. Please call the vendors.", "ts": eo.now()})
        unverified = sum(1 for i in s["items"] if i["category"] in cats and (i.get("estimate") or {}).get("source") != "rate_card")
        how = ("REHEARSAL: each vendor is played by an AI voice and no phone is dialed."
               if provider() == "rehearsal" else "Each call goes to the test number.")
        planner.say(s, f"Calling {len(cats)} vendor(s) one at a time ({unverified} with unverified estimates first) to "
                       f"confirm availability and negotiate the price. {how} I will not book or pay anything.")
        planner.save(s)
    PLAN_STOP.discard(sid)
    threading.Thread(target=_plan_calls, args=(sid, tg, number, cats), daemon=True).start()
    return {"ok": True}


def _plan_calls(sid, tg, number, cats):
    s = planner.load(sid)
    event = s["event"]
    todo = [i for i in s["items"] if i["category"] in cats]
    todo.sort(key=lambda i: (i.get("estimate") or {}).get("source") == "rate_card")  # unverified estimates first
    for item in todo:
        if sid in PLAN_STOP:
            break
        v = item["vendor"]
        est = item.get("estimate") or {}
        bid = insights.create_booking(v["place_id"], item["category"], est.get("option_name"), event["date"],
                                      int(event["guests"]), event.get("budget") or None,
                                      (est["low"], est["high"]) if est.get("low") is not None else None)
        target = ceiling = None
        if est.get("low") is not None:  # aim a third of the way into the estimate range; never above its top
            target = int(round((est["low"] + 0.3 * (est["high"] - est["low"])) / 1000) * 1000) or est["low"]
            ceiling = est["high"]
        booking = insights.set_booking(bid, status="CHECKING_AVAILABILITY", target_price=target)
        with store.lock:
            vendor = dict(store.load()["vendors"].get(v["place_id"], v))
        vendor["booking"] = {**booking, "target_price": target, "ceiling_price": ceiling,
                             "estimate_basis": est.get("basis"), "estimate_source": est.get("source")}
        key = uuid.uuid4().hex
        with LIVE_LOCK:
            LIVE[key] = {"place_id": v["place_id"], "number": number, "status": "DIALING", "transcript": [],
                         "answers": {}, "result": None}
        with plan_lock(sid):
            s = planner.load(sid)
            s["calls"].append({"category": item["category"], "vendor": v["name"], "live_id": key, "booking_id": bid})
            next(i for i in s["items"] if i["category"] == item["category"])["status"] = "CALLING"
            planner.say(s, f"{'Rehearsal call' if provider() == 'rehearsal' else 'Calling'} {v['name']} "
                           f"({eo.CATEGORIES[item['category']]['label'].lower()}) to check {event['date']} for "
                           f"{event['guests']} guests…", "call")
            planner.save(s)
        run_live_call(tg, key, v["place_id"], number, event, vendor)
        b = insights.get_booking(bid)
        res = LIVE[key]["result"] or {}
        with plan_lock(sid):
            s = planner.load(sid)
            it = next(i for i in s["items"] if i["category"] == item["category"])
            it.update(status=b["status"], booking_id=bid, quoted_total=b["quoted_total"],
                      initial_quote=b["initial_quote"], target_price=b["target_price"],
                      concessions=json.loads(b["concessions"] or "[]"), negotiation_notes=b["negotiation_notes"],
                      advance_percent=b["advance_percent"])
            planner.say(s, summarize_call(v["name"], b, res, est), "result")
            planner.save(s)
    with plan_lock(sid):
        s = planner.load(sid)
        quoted = [i for i in s["items"] if i.get("quoted_total")]
        total = sum(i["quoted_total"] for i in quoted)
        saved = sum((i.get("initial_quote") or i["quoted_total"]) - i["quoted_total"] for i in quoted)
        budget = s["event"].get("budget")
        planner.say(s, ("Stopped. " if sid in PLAN_STOP else "All calls done. ")
                    + (f"Negotiated quotes add up to ₹{total:,}" + (f" against your ₹{budget:,} budget" if budget else "")
                       + (f", ₹{saved:,} below the vendors' opening prices" if saved > 0 else "") + ". " if quoted else "")
                    + "Next: ask each vendor for the quote in writing, pay advances directly to them, then mark each "
                      "item as booked here.", "summary")
        s["status"] = "DONE"
        planner.save(s)


def summarize_call(name, b, res, est):
    if res.get("outcome") != eo.COMPLETED:
        return f"{name}: call {str(res.get('outcome', 'failed')).lower().replace('_', ' ')}" + \
               (f" ({res['detail']})" if res.get("detail") else "") + ". You can retry later or pick another vendor."
    if b["status"] == "NOT_AVAILABLE":
        return f"{name} is not available on that date."
    parts = [f"{name}: available" if b["status"] in ("AVAILABLE", "QUOTE_RECEIVED") else f"{name}: answered"]
    if b.get("quoted_total"):
        q, first = b["quoted_total"], b.get("initial_quote") or b["quoted_total"]
        if first > q:
            parts.append(f"opened at ₹{first:,}, negotiated down to ₹{q:,} (saved ₹{first - q:,}, {round(100 * (first - q) / first)}%)")
        else:
            parts.append(f"quoted ₹{q:,}" + (" (would not move)" if b.get("target_price") and q > b["target_price"] else ""))
        if est.get("low") is not None:
            parts.append("within the estimate" if q <= est["high"] else f"above the estimate of ₹{est['low']:,}–₹{est['high']:,}")
    if b.get("advance_percent"):
        parts.append(f"{b['advance_percent']}% advance")
    if b.get("hold_days"):
        parts.append(f"holds the date {b['hold_days']} days")
    conc = json.loads(b["concessions"]) if isinstance(b.get("concessions"), str) else b.get("concessions") or []
    if conc:
        parts.append("also offered: " + "; ".join(conc))
    steps = json.loads(b["booking_steps"]) if isinstance(b.get("booking_steps"), str) else b.get("booking_steps") or []
    return ", ".join(parts) + "." + (" To book: " + "; ".join(steps) + "." if steps else "")


def planner_stop(body):
    sid = int(body["id"])
    PLAN_STOP.add(sid)
    s = planner.load(sid)
    for c in s.get("calls", []):
        with LIVE_LOCK:
            if c["live_id"] in LIVE and LIVE[c["live_id"]]["status"] != "DONE":
                LIVE[c["live_id"]]["hangup"] = True
    return {"ok": True}


def planner_booked(body):
    sid = int(body["id"])
    with plan_lock(sid):
        s = planner.load(sid)
        it = next(i for i in s["items"] if i["category"] == body["category"])
        if not it.get("booking_id"):
            raise ValueError("call the vendor first")
        insights.set_booking(it["booking_id"], status="BOOKED_BY_ORGANIZER")
        it["status"] = "BOOKED_BY_ORGANIZER"
        planner.say(s, f"Marked {it['vendor']['name']} as booked by you.")
        planner.save(s)
    return {"ok": True}


def clean_answers(a):
    """Organizer-typed answers -> the same shape the simulated adapter produces."""
    def yes(v):
        return None if v in (None, "") else str(v).lower() in ("true", "yes", "1")

    def num(v):
        digits = re.sub(r"[^\d.]", "", str(v or "")).split(".")[0]
        return int(digits) if digits else None

    out = {"business_name": str(a.get("business_name") or "").strip() or None,
           "fssai_license": re.sub(r"\D", "", str(a.get("fssai_license") or "")) or None,
           "available": yes(a.get("available")), "guest_count": num(a.get("guest_count")),
           "dietary_coverage": eo.norm_list(a.get("dietary_coverage") or []),
           "price": num(a.get("price")), "price_basis": a.get("price_basis"),
           "taxes_included": yes(a.get("taxes_included")),
           "inclusions": eo.norm_list(a.get("inclusions") or []),
           "written_quote_promised": yes(a.get("written_quote_promised"))}
    if isinstance(a.get("options"), list):  # rate-card research: keep options as structured rows
        out["options"] = [{k: o.get(k) for k in ("name", "price_min", "price_max", "unit", "capacity_min",
                                                  "capacity_max", "includes") if o.get(k) not in (None, "", [])}
                          for o in a["options"] if isinstance(o, dict) and o.get("name")]
    research = {"minimum_order", "max_capacity", "extras", "advance_percent", "price_varies_by", "rate_card_shared",
                "quoted_total", "hold_days", "cancellation_policy", "booking_steps", "alternative_dates",
                "initial_quote", "final_quote", "concessions", "negotiation_notes"}
    for key in ({f for c in eo.CATEGORIES.values() for f, _, _ in c["fields"]} | research) - set(out):
        v = a.get(key)
        ordered = key in ("booking_steps", "alternative_dates", "concessions")  # order matters: keep as said
        out[key] = ([str(x).strip() for x in v if str(x).strip()] if ordered else eo.norm_list(v)) if isinstance(v, list) else v
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--reset", action="store_true", help="wipe local state before starting")
    ap.add_argument("--log", help="write a debug log (incl. Telegram call library) to this file")
    args = ap.parse_args()
    logging.basicConfig(filename=args.log, level=logging.DEBUG if args.log else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("telethon", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.INFO)
    if args.reset or not store.path.exists():
        store.reset()
    c = config()
    print(f"EventOps Gateway on http://127.0.0.1:{args.port}  ({c['places_adapter']} discovery, live dialing "
          f"{'ON via ' + c['voice_provider'] if c['voice_live_enabled'] else 'off'})")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
