"""EventOps Gateway HTTP server (stdlib). Run: python3 server.py [--reset] [--port 8000]"""
import argparse
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import eventops as eo

STATIC = eo.ROOT / "static"
MAX_BODY = 1_000_000
store = eo.Store()

# Live (Telegram) calls in progress: key -> {place_id, user_id, number, transcript}
# ponytail: in-memory only; a call never finished from the UI stays here until restart.
LIVE, DIALING, LIVE_LOCK = {}, set(), threading.Lock()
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
            "script": [{"key": k, "text": t} for k, t in eo.call_script(eo.EVENT)],
            "sample_quotes": sorted(p.name for p in (eo.FIXTURES / "quotes").glob("*.txt"))}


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

        live_routes = {"/api/call/say": self.live_say, "/api/call/finish": self.live_finish}
        route = {"/api/reset": self.reset, "/api/discover": self.discover, "/api/call": self.call,
                 "/api/followup": self.followup, "/api/quote": self.quote,
                 "/api/quote/confirm": self.confirm, "/api/evidence": self.evidence}.get(self.path)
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
            self.send(403, {"error": str(e)})
        except ConnectionError as e:
            self.send(409, {"error": str(e)})
        except (KeyError, ValueError, TypeError, AttributeError, LookupError, StopIteration) as e:
            self.send(400, {"error": f"{type(e).__name__}: {e}"})
        except Exception as e:  # telephony/network failures: report, don't drop the connection
            self.send(502, {"error": f"{type(e).__name__}: {e}"})

    # ---- local routes (run under store.lock)
    def reset(self, state, body):
        store.save(store.empty())
        return {"ok": True}

    def discover(self, state, body):
        city, category = str(body.get("city", "")).strip(), str(body.get("category", "")).strip()
        if not city or not category:
            raise ValueError("city and category are required")
        return eo.discover(state, city, category)

    def call(self, state, body):
        return eo.run_call(state, body["place_id"], eo.SimulatedVoiceAdapter(),
                           human_initiated=body.get("human_initiated") is True)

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

    # ---- live Telegram calls
    def live_dial(self, body):
        with store.lock:
            state = store.load()
        place_id = body.get("place_id")
        if place_id not in state["vendors"]:
            raise KeyError("unknown vendor")
        number = eo.LiveVoiceAdapter().check(body.get("test_number"), body.get("human_initiated") is True)
        if eo.LiveVoiceAdapter().provider != "telegram":
            raise PermissionError("only VOICE_PROVIDER=telegram is wired in this build")
        intro = eo.call_script(state["event"])[0][1]
        with LIVE_LOCK:
            if any(c["number"] == number for c in LIVE.values()) or number in DIALING:
                raise PermissionError("a live call to that number is already in progress")
            DIALING.add(number)
        try:
            user_id, status, detail = caller().dial(number, intro)
        finally:
            with LIVE_LOCK:
                DIALING.discard(number)
        transcript = [{"speaker": "assistant", "text": intro}]
        if status != "IN_PROGRESS":
            transcript = [{"speaker": "system", "text": detail}]
            with store.lock:
                state = store.load()
                rec = eo.record_call(state, place_id, "telegram", status, {}, transcript, True, detail)
                store.save(state)
            return {"status": status, "detail": detail, "call": rec}
        key = uuid.uuid4().hex
        with LIVE_LOCK:
            LIVE[key] = {"place_id": place_id, "user_id": user_id, "number": number,
                         "event": state["event"], "transcript": transcript}
        return {"status": "IN_PROGRESS", "live_id": key}

    def live_say(self, body):
        with LIVE_LOCK:
            call = LIVE[body["live_id"]]
        text = dict(eo.call_script(call["event"]))[body["key"]]
        caller().say(call["user_id"], text)
        with LIVE_LOCK:
            call["transcript"].append({"speaker": "assistant", "text": text})
        return {"ok": True, "said": text}

    def live_finish(self, body):
        answers = body.get("answers", {})
        if not isinstance(answers, dict):
            raise ValueError("answers must be an object")
        outcome = body.get("outcome", eo.COMPLETED)
        if outcome not in (eo.COMPLETED, eo.DECLINED, eo.NOT_REACHED):
            raise ValueError(f"unknown outcome {outcome!r}")
        answers = clean_answers(answers)  # validate before the call is dropped, so typed answers survive
        with LIVE_LOCK:
            call = LIVE.pop(body["live_id"])
        caller().hang_up(call["user_id"])
        call["transcript"].append({"speaker": "organizer", "text": "Answers typed by organizer during the call"
                                   if outcome == eo.COMPLETED else f"Organizer marked {outcome}"})
        with store.lock:
            state = store.load()
            rec = eo.record_call(state, call["place_id"], "telegram", outcome, answers,
                                 call["transcript"], True, body.get("note"))
            store.save(state)
        return rec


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
           "price": num(a.get("price")), "price_basis": a.get("price_basis") or "unspecified",
           "taxes_included": yes(a.get("taxes_included")),
           "inclusions": eo.norm_list(a.get("inclusions") or []),
           "written_quote_promised": yes(a.get("written_quote_promised"))}
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--reset", action="store_true", help="wipe local state before starting")
    args = ap.parse_args()
    if args.reset or not store.path.exists():
        store.reset()
    c = config()
    print(f"EventOps Gateway on http://127.0.0.1:{args.port}  ({c['places_adapter']} discovery, live dialing "
          f"{'ON via ' + c['voice_provider'] if c['voice_live_enabled'] else 'off'})")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
