"""EventOps Gateway HTTP server (stdlib). Run: python3 server.py [--reset] [--port 8000]"""
import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import eventops as eo

STATIC = eo.ROOT / "static"
MAX_BODY = 1_000_000
store = eo.Store()


def config():
    live = eo.LiveVoiceAdapter()
    return {"places_adapter": eo.places_adapter().name, "evidence_adapter": eo.evidence_adapter().name,
            "voice_live_enabled": live.enabled, "recording": False, "event": eo.EVENT,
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

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self.send(413, {"error": "body too large"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self.send(400, {"error": "invalid JSON"})
        route = {"/api/reset": self.reset, "/api/discover": self.discover, "/api/call": self.call,
                 "/api/followup": self.followup, "/api/quote": self.quote,
                 "/api/quote/confirm": self.confirm, "/api/evidence": self.evidence}.get(self.path)
        if not route:
            return self.send(404, {"error": "not found"})
        try:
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
        except (KeyError, ValueError, StopIteration, NotImplementedError) as e:
            self.send(400, {"error": f"{type(e).__name__}: {e}"})

    def reset(self, state, body):
        store.save(store.empty())
        return {"ok": True}

    def discover(self, state, body):
        city, category = str(body.get("city", "")).strip(), str(body.get("category", "")).strip()
        if not city or not category:
            raise ValueError("city and category are required")
        return eo.discover(state, city, category)

    def call(self, state, body):
        mode = body.get("mode", "simulated")
        adapter = eo.voice_adapter(mode)
        return eo.run_call(state, body["place_id"], adapter, human_initiated=body.get("human_initiated") is True,
                           number=body.get("test_number"))

    def followup(self, state, body):
        eo.add_followup(state, body["place_id"], str(body.get("note") or "Human follow-up call"))
        return {"ok": True}

    def quote(self, state, body):
        text = str(body.get("text", ""))
        if not text.strip():
            raise ValueError("quote text is empty (upload a .txt quote)")
        return eo.save_quote_draft(state, body["place_id"], str(body.get("filename", "upload.txt")), text)

    def confirm(self, state, body):
        return eo.confirm_quote(state, body["quote_id"], body.get("fields") or {})

    def evidence(self, state, body):
        return eo.gather_evidence(state, body["place_id"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--reset", action="store_true", help="wipe local state before starting")
    args = ap.parse_args()
    if args.reset or not store.path.exists():
        store.reset()
    print(f"EventOps Gateway on http://127.0.0.1:{args.port}  ({json.dumps(config()['places_adapter'])} discovery,"
          f" live dialing {'ON' if config()['voice_live_enabled'] else 'off'})")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
