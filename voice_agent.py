"""Conversational caterer-verification agent on the Gemini Live API (native audio).

One Live session hears the caterer (16 kHz PCM in), decides what to ask next, and speaks with a
natural voice (24 kHz PCM out). Answers are captured through the `record_answers` tool and the agent
ends the call with `end_call`. Audio is streamed to Gemini for processing and never written to disk.
"""
import asyncio
import os
import subprocess

from google import genai
from google.genai import types

MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live")
VOICE = os.environ.get("GEMINI_VOICE", "Kore")
IN_RATE, OUT_RATE = 16000, 24000
MAX_CALL_SECONDS = int(os.environ.get("AGENT_MAX_CALL_SECONDS", "300"))


def google_api_key():
    key = os.environ.get("GOOGLE_API_KEY")
    if not key:
        r = subprocess.run(["security", "find-generic-password", "-a", "eventops", "-s",
                            "eventops-google-api-key", "-w"], capture_output=True, text=True)
        key = r.stdout.strip() if r.returncode == 0 else None
    if not key:
        raise PermissionError("set GOOGLE_API_KEY (Gemini API key)")
    return key


def system_prompt(event):
    diet = ", ".join(event["dietary_needs"])
    return f"""You are a polite, warm phone assistant calling a catering business in India on behalf of an
event organizer. Speak natural Indian English, short sentences, one question at a time, like a friendly
coordinator. Never sound scripted. Keep each turn under about 20 words unless summarising.

EVENT: {event['name']} on {event['date']} in {event['city']}, {event['guest_count']} guests,
dietary needs: {diet}.

OPENING (mandatory): say you are an automated assistant calling for an event organizer, that the call is
not recorded but an AI listens live to take notes, and ask if they have two minutes. If they say no or ask
not to be called, apologise, and call end_call with outcome DECLINED. If they ask for a better time, note it
and call end_call with outcome CALLBACK and the time in summary.

VERIFY, in a natural order, asking follow-ups when an answer is vague or incomplete:
1. Business name (confirm you reached the right caterer).
2. FSSAI food licence and its number.
3. Availability on {event['date']}.
4. Can they serve {event['guest_count']} guests.
5. Dietary coverage for {diet}; for Jain food ask whether it is prepared separately.
6. The all-in price for {event['guest_count']} guests. If they quote per plate, ask for the total. If they
   say "around" or give a range, ask for their firm figure. Always confirm whether GST and service charges
   are included.
7. What the price includes (staff, crockery and cutlery, live counters, transport, setup and cleanup) and
   anything charged extra.
8. Whether they will send a written quote, and how long it stays valid.

RULES:
- Call record_answers every time you learn or correct something (partial updates are fine). Amounts are in
  rupees as plain integers: "one lakh thirty five thousand" = 135000.
- Briefly acknowledge answers ("Got it, one lakh forty thousand all-in."), then move on.
- Do not negotiate, book, confirm an order, promise payment, or share any personal details of the organizer.
  If asked, say the organizing team will follow up by email or phone.
- If asked whether you are a robot or AI, say yes, you are an automated assistant.
- When everything is covered, give a one-sentence recap, thank them, say goodbye, then call end_call with
  outcome COMPLETED. End the call yourself; do not wait for them to hang up.
"""


TOOLS = [{"function_declarations": [
    {"name": "record_answers",
     "description": "Save verified details as soon as the caterer states them. Send only fields you learned.",
     "parameters": {"type": "OBJECT", "properties": {
         "business_name": {"type": "STRING"},
         "fssai_license": {"type": "STRING", "description": "Licence number digits"},
         "available": {"type": "BOOLEAN", "description": "Available on the event date"},
         "guest_count": {"type": "INTEGER", "description": "Guest count they confirmed they can serve"},
         "dietary_coverage": {"type": "ARRAY", "items": {"type": "STRING"},
                              "description": "Subset of: veg, non-veg, jain, vegan"},
         "jain_prepared_separately": {"type": "BOOLEAN"},
         "price": {"type": "INTEGER", "description": "Total price in rupees"},
         "price_basis": {"type": "STRING", "enum": ["all_in", "per_plate", "unspecified"]},
         "taxes_included": {"type": "BOOLEAN", "description": "GST included in the price"},
         "inclusions": {"type": "ARRAY", "items": {"type": "STRING"}},
         "extras": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Items charged extra"},
         "written_quote_promised": {"type": "BOOLEAN"},
         "quote_validity": {"type": "STRING"}}}},
    {"name": "end_call",
     "description": "Hang up after saying goodbye.",
     "parameters": {"type": "OBJECT", "properties": {
         "outcome": {"type": "STRING", "enum": ["COMPLETED", "DECLINED", "CALLBACK"]},
         "summary": {"type": "STRING"}}, "required": ["outcome"]}},
]}]


class CallAgent:
    """Drive one conversation. The telephony side calls feed() with caller audio and receives the
    agent's speech through on_audio(pcm24k) / on_clear() (barge-in: drop queued speech)."""

    def __init__(self, event, on_audio, on_clear):
        self.event, self.on_audio, self.on_clear = event, on_audio, on_clear
        self.answers, self.transcript = {}, []
        self.outcome, self.summary = None, None
        self.end_requested = False
        self.turn_complete = True
        self.session = None
        self._ready = asyncio.Event()

    def _say(self, speaker, text):
        if not text:
            return
        if self.transcript and self.transcript[-1]["speaker"] == speaker:
            self.transcript[-1]["text"] += text
        else:
            self.transcript.append({"speaker": speaker, "text": text})

    async def feed(self, pcm16k):
        if self.session and not self.end_requested:
            await self.session.send_realtime_input(audio=types.Blob(data=pcm16k, mime_type=f"audio/pcm;rate={IN_RATE}"))

    async def run(self):
        client = genai.Client(api_key=google_api_key(), http_options={"api_version": "v1beta"})  # Live is v1beta-only
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=system_prompt(self.event),
            tools=TOOLS,
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=VOICE))),
            input_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=["en-IN"], custom_vocabulary=["FSSAI", "Jain", "lakh", "GST", "crockery"]),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )
        async with client.aio.live.connect(model=MODEL, config=config) as session:
            self.session = session
            self._ready.set()
            await session.send_client_content(turns={"role": "user", "parts": [
                {"text": "(The caterer has just answered the phone. Greet them and begin.)"}]}, turn_complete=True)
            while True:
                async for msg in session.receive():
                    await self._handle(session, msg)

    async def _handle(self, session, msg):
        sc = msg.server_content
        if sc:
            if sc.interrupted:
                self.on_clear()
            if sc.model_turn:
                self.turn_complete = False
                for part in sc.model_turn.parts or []:
                    if part.inline_data and part.inline_data.data:
                        self.on_audio(part.inline_data.data)
            if sc.input_transcription:
                self._say("vendor", sc.input_transcription.text)
            if sc.output_transcription:
                self._say("assistant", sc.output_transcription.text)
            if sc.turn_complete:
                self.turn_complete = True
        if msg.tool_call:
            responses = []
            for fc in msg.tool_call.function_calls or []:
                args = dict(fc.args or {})
                if fc.name == "record_answers":
                    self.answers.update({k: v for k, v in args.items() if v not in (None, "", [])})
                    result = {"saved": sorted(args)}
                elif fc.name == "end_call":
                    self.outcome, self.summary = args.get("outcome", "COMPLETED"), args.get("summary")
                    self.end_requested = True
                    result = {"ok": True}
                else:
                    result = {"error": f"unknown tool {fc.name}"}
                responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
            await session.send_tool_response(function_responses=responses)
