"""Rehearsal calls: the real Gemini Live agent talks to a second Gemini Live voice playing the vendor.

No phone is dialed. Used for demos and for testing the agent end to end (VOICE_PROVIDER=rehearsal).
Both sides exchange audio in real time (20 ms frames, silence between turns so each side's voice-activity
detection works as on a phone line). Returns the same result shape as telegram_call.TelegramCaller.
"""
import asyncio
import audioop  # ponytail: removed in Python 3.13; this venv is 3.11.
import hashlib
import threading
import time

import eventops as eo
import voice_agent

FRAME = voice_agent.IN_RATE // 50 * 2   # 20 ms of 16 kHz mono s16
VENDOR_VOICE = "Charon"


def persona(vendor):
    b = vendor.get("booking") or {}
    cat = eo.CATEGORIES[vendor.get("category", "catering")]
    lo, hi, target = b.get("estimate_low"), b.get("estimate_high"), b.get("target_price")
    if lo and hi:
        opening = int(round(min(hi * 1.05, max((target or lo) * 1.3, lo * 1.4)) / 1000) * 1000)
    else:
        opening = 150000
    floor = int(round(opening * 0.88 / 1000) * 1000)
    seed = int(hashlib.sha1(vendor.get("place_id", "x").encode()).hexdigest(), 16)
    advance, hold = (20, 25, 30, 50)[seed % 4], (2, 3, 5, 7)[seed // 4 % 4]
    extra = {"catering": "free welcome drinks", "decor": "free entrance flower arch", "venue": "free valet parking",
             "photography": "an extra 50 edited photos", "dj_sound": "one extra hour free", "makeup": "free hair styling for one guest"
             }.get(vendor.get("category"), "a small add-on for free")
    return f"""You are the owner of "{vendor.get('name')}", a {cat['label'].lower()} business at {vendor.get('address') or vendor.get('area', '')}
in India. Your phone just rang and you picked up. Speak casual, natural Indian English, short sentences, like a busy
but friendly small-business owner. Answer what you are asked; do not volunteer everything at once.

Your facts (keep them consistent):
- You are free on {b.get('event_date', 'the requested date')} and can handle {b.get('guests', 'the')} guests.
- Your first all-in quote for this event is Rs {opening:,} including GST. Only say it when asked for a price.
- You can come down, but never below Rs {floor:,}. Concede gradually: first a small drop, then add "{extra}",
  then at most one more small drop. If pushed past your floor, politely say that is final.
- Advance: {advance}% to confirm. You can hold the date for {hold} days without advance.
- Cancellation: advance refundable up to 15 days before the event, after that 50% is kept.
- To confirm: share final details, pay the advance by UPI or bank transfer, sign your agreement.
- You will send the quote on WhatsApp.
When the caller says goodbye, say a short goodbye too."""


class RehearsalCaller:
    """Same interface as TelegramCaller, without telephony."""

    def __init__(self):
        self.caller_phone = None
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def agent_call(self, number, event, live, vendor=None):
        return asyncio.run_coroutine_threadsafe(self._call(event, live, vendor or {}), self.loop).result(
            voice_agent.MAX_CALL_SECONDS + 120)

    async def _call(self, event, live, vendor):
        from google import genai
        from google.genai import types
        to_vendor, to_agent = bytearray(), bytearray()     # 16 kHz PCM queued for each side
        rs = {"a": None, "v": None}

        def agent_audio(pcm24k):
            pcm, rs["a"] = audioop.ratecv(pcm24k, 2, 1, voice_agent.OUT_RATE, voice_agent.IN_RATE, rs["a"])
            to_vendor.extend(pcm)

        agent = voice_agent.CallAgent(event, on_audio=agent_audio, on_clear=to_vendor.clear, vendor=vendor)
        live.update(status="RINGING", transcript=agent.transcript, answers=agent.answers, rehearsal=True)

        client = genai.Client(api_key=voice_agent.google_api_key(), http_options={"api_version": "v1beta"})
        cfg = types.LiveConnectConfig(
            response_modalities=["AUDIO"], system_instruction=persona(vendor),
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VENDOR_VOICE))))
        async with client.aio.live.connect(model=voice_agent.MODEL, config=cfg) as vsess:
            async def vendor_rx():
                while True:
                    async for msg in vsess.receive():
                        sc = msg.server_content
                        if sc and sc.interrupted:
                            to_agent.clear()
                        if sc and sc.model_turn:
                            for p in sc.model_turn.parts or []:
                                if p.inline_data and p.inline_data.data:
                                    pcm, rs["v"] = audioop.ratecv(p.inline_data.data, 2, 1, voice_agent.OUT_RATE,
                                                                  voice_agent.IN_RATE, rs["v"])
                                    to_agent.extend(pcm)

            async def pump(buf, send):
                silence, t = b"\0" * FRAME, time.monotonic()
                while True:
                    chunk = bytes(buf[:FRAME]) if len(buf) >= FRAME else silence
                    del buf[:FRAME]
                    await send(chunk)
                    t += 0.02
                    await asyncio.sleep(max(0.0, t - time.monotonic()))

            async def to_vendor_send(chunk):
                await vsess.send_realtime_input(audio=types.Blob(data=chunk, mime_type=f"audio/pcm;rate={voice_agent.IN_RATE}"))

            tasks = [asyncio.create_task(vendor_rx())]
            await vsess.send_client_content(turns={"role": "user", "parts": [
                {"text": "(Your phone rings and you pick up. Say a short hello with your business name.)"}]}, turn_complete=True)
            await asyncio.sleep(2.5)                       # let the vendor say hello first, like a real call
            agent_task = asyncio.create_task(agent.run())
            tasks += [agent_task, asyncio.create_task(pump(to_agent, agent.feed)),
                      asyncio.create_task(pump(to_vendor, to_vendor_send))]
            live["status"] = "IN_CALL"
            started, ended_at, detail = time.monotonic(), None, None
            try:
                while True:
                    await asyncio.sleep(0.2)
                    if agent_task.done():
                        exc = agent_task.exception()
                        detail = f"agent stopped: {type(exc).__name__}: {exc}" if exc else None
                        break
                    if live.get("hangup"):
                        detail = "organizer hung up"
                        break
                    if time.monotonic() - started > voice_agent.MAX_CALL_SECONDS:
                        detail = "call time limit reached"
                        break
                    if agent.end_requested and not to_vendor and agent.turn_complete:
                        ended_at = ended_at or time.monotonic()
                        if time.monotonic() - ended_at > 2.0:  # let the vendor say goodbye
                            break
            finally:
                for t in tasks:
                    t.cancel()
        outcome = {"COMPLETED": eo.COMPLETED, "DECLINED": eo.DECLINED}.get(agent.outcome, eo.NOT_REACHED)
        if agent.outcome is None and agent.answers:
            outcome = eo.COMPLETED
        return {"outcome": outcome, "detail": agent.summary or detail, "answers": dict(agent.answers),
                "transcript": list(agent.transcript)}
