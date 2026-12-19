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
            import telegram_call  # optional dependency, only imported for live calls
            _caller = telegram_call.TelegramCaller()
        return _caller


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

        live_routes = {"/api/call/status": self.live_status, "/api/call/hangup": self.live_hangup}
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
        if eo.LiveVoiceAdapter().provider != "telegram":
            raise PermissionError("only VOICE_PROVIDER=telegram is wired in this build")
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
        rec = eo.record_call(state, place_id, "telegram", res["outcome"], claim_answers, res["transcript"], True,
                             res["detail"])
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
                "quoted_total", "hold_days", "cancellation_policy", "booking_steps", "alternative_dates"}
    for key in ({f for c in eo.CATEGORIES.values() for f, _, _ in c["fields"]} | research) - set(out):
        v = a.get(key)
        ordered = key in ("booking_steps", "alternative_dates")  # order matters: keep as said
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
