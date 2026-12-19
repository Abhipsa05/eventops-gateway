"""Record an end-to-end demo video of /book (chat -> plan -> confirm -> negotiated calls -> results).

Runs the server in REHEARSAL mode (the real Gemini agent negotiates with a second Gemini voice playing each
vendor; no phone is dialed) on a separate demo state/database, drives headless Chromium with Playwright, then
cuts the recording into an MP4 where waiting is sped up.

  .venv-telegram/bin/python demo/record_demo.py            # -> docs/demo.mp4
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import imageio_ffmpeg
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("DEMO_PORT", "8010"))
BASE = f"http://127.0.0.1:{PORT}"
OUT = ROOT / "docs" / "demo.mp4"
REQUEST = ("Planning a wedding reception in Whitefield, Bengaluru on 6 March 2027 for 300 guests. "
           "Budget around 8 lakh. We only need veg catering, stage decor and a DJ - no venue, makeup or photographer.")

CAPTION_JS = """(text) => {
  let c = document.getElementById('demoCaption');
  if (!c) { c = document.createElement('div'); c.id = 'demoCaption';
    c.style.cssText = 'position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:9999;background:#1b1f24;' +
      'color:#fff;padding:10px 18px;border-radius:6px;font:600 17px system-ui;max-width:80%;text-align:center;pointer-events:none';
    document.body.appendChild(c); }
  c.textContent = text; c.style.display = text ? 'block' : 'none';
}"""


def wait_http(url, secs=30):
    for _ in range(secs * 10):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"server did not start at {url}")


def main():
    work = Path(tempfile.mkdtemp(prefix="eventops-demo-"))
    env = {**os.environ, "LIVE_DIALING": "1", "VOICE_PROVIDER": "rehearsal", "PYTHONUNBUFFERED": "1",
           "EVENTOPS_STATE": str(work / "state.json"), "EVENTOPS_DB": str(work / "eventops.db"),
           "TEST_NUMBERS_FILE": str(ROOT / "data" / "test_numbers.json")}
    server = subprocess.Popen([sys.executable, "-W", "ignore", "server.py", "--reset", "--port", str(PORT),
                               "--log", str(work / "server.log")], cwd=ROOT, env=env)
    marks = {}
    try:
        wait_http(BASE + "/api/state")
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, record_video_dir=str(work),
                                      record_video_size={"width": 1440, "height": 900})
            page = ctx.new_page()
            t0 = time.monotonic()
            mark = lambda k: marks.__setitem__(k, round(time.monotonic() - t0, 2))
            cap = lambda text: page.evaluate(CAPTION_JS, text)
            state = lambda: page.evaluate("S && {status: S.status, items: S.items.length, ready: S.ready, "
                                          "estimated: S.items.filter(i => i.estimate).length, last: S.messages.at(-1).text}")

            page.goto(BASE + "/book")
            page.wait_for_function("typeof S !== 'undefined' && S && S.messages.length >= 1")
            cap("EventOps Gateway: plan an event in a chat, then let an AI agent call vendors and negotiate")
            page.wait_for_timeout(3500)
            cap("1 · Describe the event in plain words")
            page.click("#input")
            page.keyboard.type(REQUEST, delay=22)
            page.wait_for_timeout(800)
            page.click("#sendBtn")
            mark("plan_start")
            cap("2 · Gemini works out what to book, finds live Google Maps vendors and estimates each cost")
            page.wait_for_function("S && S.status === 'PLANNING' && S.messages.length >= 3 && S.messages.at(-1).role === 'assistant'",
                                   timeout=180_000)
            mark("plan_done")
            st = state()
            print("plan:", json.dumps(st))
            cap("The plan: one suggested vendor per need, with an estimate and how it was worked out")
            page.wait_for_timeout(6000)
            cap("3 · The owner confirms, and the agent calls each vendor to check the date and negotiate")
            page.wait_for_timeout(2500)
            page.check("#humanStart")
            page.wait_for_timeout(600)
            page.click("#confirmBtn")
            mark("calls_start")
            cap("REHEARSAL: each vendor is played by a second AI voice, so no phone is dialed. The agent is the real one.")
            page.wait_for_function("S && S.status === 'CALLING'", timeout=30_000)
            last_vendor = None
            while True:
                st = page.evaluate("S && {status: S.status, live: S.live && S.live.vendor}")
                if st["live"] and st["live"] != last_vendor:
                    last_vendor = st["live"]
                    cap(f"Negotiating with {last_vendor} (rehearsal; vendor played by AI)")
                if st["status"] == "DONE":
                    break
                if time.monotonic() - t0 > 1500:
                    raise RuntimeError("calls did not finish in time")
                page.wait_for_timeout(1000)
            mark("calls_done")
            cap("4 · Results: availability, opening price → negotiated price, savings and the vendor's booking steps")
            page.evaluate("document.getElementById('msgs').scrollTop = 1e9")
            page.wait_for_timeout(9000)
            page.evaluate("document.getElementById('plan').scrollTop = 0")
            cap("The plan panel shows each vendor's crossed-out opening price, the final price and the saving")
            page.wait_for_timeout(7000)
            try:  # closing steps are cosmetic; never lose the recording over them
                booked = page.locator("button", has_text="I booked this").first
                if booked.count():
                    cap("5 · The app never books or pays. You pay the vendor directly, then mark the item as booked")
                    page.wait_for_timeout(2500)
                    booked.click(timeout=5000)
                    page.wait_for_timeout(3000)
                page.click("#bkDetails summary", timeout=5000)
                page.evaluate("document.getElementById('bkDetails').scrollIntoView()")
                cap("Every booking request is tracked: quote, negotiation notes, advance and next steps")
                page.wait_for_timeout(6500)
            except Exception as e:
                print("closing step skipped:", type(e).__name__)
            cap("EventOps Gateway: chat → plan → negotiated quotes, with a person making the final booking")
            page.wait_for_timeout(4000)
            mark("end")
            video = page.video.path()
            ctx.close()
            browser.close()
        edit(Path(video), marks)
        print("marks:", json.dumps(marks))
        print("server log tail:")
        print("\n".join((work / "server.log").read_text().splitlines()[-5:]))
    finally:
        server.terminate()
    print(f"wrote {OUT} ({OUT.stat().st_size / 1e6:.1f} MB)")
    shutil.rmtree(work, ignore_errors=True)


def edit(webm, m):
    """Keep typing and results at normal speed; speed up waiting for the plan (4x) and the calls (6x)."""
    segs = [(0, m["plan_start"], 1), (m["plan_start"], m["plan_done"], 4), (m["plan_done"], m["calls_start"] + 6, 1),
            (m["calls_start"] + 6, m["calls_done"], 6), (m["calls_done"], m["end"] + 1, 1)]
    parts, labels = [], []
    for i, (a, b, speed) in enumerate(s for s in segs if s[1] > s[0]):
        parts.append(f"[0:v]trim=start={a}:end={b},setpts=(PTS-STARTPTS)/{speed}[v{i}]")
        labels.append(f"[v{i}]")
    graph = ";".join(parts) + f";{''.join(labels)}concat=n={len(labels)}:v=1:a=0[out]"
    OUT.parent.mkdir(exist_ok=True)
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(webm),
                    "-filter_complex", graph, "-map", "[out]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-crf", "23", "-movflags", "+faststart", str(OUT)], check=True)


if __name__ == "__main__":
    main()
