"""Conversational caterer-verification agent on the Gemini Live API (native audio).

One Live session hears the caterer (16 kHz PCM in), decides what to ask next, and speaks with a
natural voice (24 kHz PCM out). Answers are captured through the `record_answers` tool and the agent
ends the call with `end_call`. Audio is streamed to Gemini for processing and never written to disk.
"""
import asyncio
import json
import os

import eventops as eo
# google-genai is imported lazily (in run/feed/_handle) so prompts and tools load on stdlib-only Python.

MODEL = os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live")
VOICE = os.environ.get("GEMINI_VOICE", "Kore")
IN_RATE, OUT_RATE = 16000, 24000
MAX_CALL_SECONDS = int(os.environ.get("AGENT_MAX_CALL_SECONDS", "300"))


def google_api_key():
    key = eo.google_api_key()
    if not key:
        raise PermissionError("set GOOGLE_API_KEY (Gemini API key) or store it in the keychain")
    return key


def inr(n):
    return eo.inr(n) if n is not None else "?"


def negotiation_section(b):
    target, ceiling = b.get("target_price"), b.get("ceiling_price")
    if not target:
        return ""
    market = (f"Market research suggests roughly {inr(b.get('estimate_low'))} to {inr(b.get('estimate_high'))} for this "
              f"({b.get('estimate_basis') or 'typical rates'}).") if b.get("estimate_low") else ""
    return f"""NEGOTIATE THE PRICE (politely, like an experienced Indian event coordinator):
- First get their full quote for this event and record it as initial_quote. Do not reveal numbers first.
- The organizer's target is about {inr(target)}; do not go above {inr(ceiling)} as an acceptable figure. {market}
- If their quote is above the target, ask for their best price. You may truthfully mention the market range above,
  ask what can be adjusted (menu, package size, hours, items) to reach the target, offer a quick decision once the
  written quote arrives, or ask about a lower or later advance. Make at most three asks, one at a time.
- NEVER say the organizer's target, ceiling or budget out loud. Anchor only on the market range above.
- Never invent competing quotes, never insult or pressure, never threaten. Accept a firm "no" gracefully.
- After the price, still ask about the advance, hold days, cancellation policy and the exact steps to confirm
  before you wrap up.
- Record their final best figure as final_quote, every concession they offer in concessions, and one line on how
  it went in negotiation_notes. If they did not move, final_quote equals initial_quote.
"""


def booking_prompt(vendor, b):
    cat = eo.CATEGORIES[vendor.get("category", "catering")]
    option = f'the "{b["option_name"]}" option' if b.get("option_name") else "their standard option"
    return f"""You are a polite, warm phone assistant calling on behalf of an event organizer in India to CHECK
AVAILABILITY and get a booking quote. You are calling "{vendor.get('name', 'the vendor')}" ({cat['label'].lower()})
at {vendor.get('address') or vendor.get('area', '')}.
Event: {b['event_date']}, about {b['guests']} guests, interested in {option}.
Speak natural Indian English, short sentences, one question at a time. Keep each turn under about 20 words.

OPENING (mandatory): say you are an automated assistant calling for an event organizer, that the call is not
recorded but an AI listens live to take notes, and ask if they have two minutes. If they say no, apologise and
call end_call with outcome DECLINED. If they ask for a better time, call end_call with outcome CALLBACK.

FIND OUT:
1. Confirm the business name.
2. Are they available on {b['event_date']} for about {b['guests']} guests with {option}?
   If not available, ask for the nearest available dates, then wrap up.
3. The total quote for this event (ask for an all-in figure; confirm whether GST is included).
4. Advance percentage to confirm, and how many days they can hold the date without an advance.
5. Cancellation or date-change policy.
6. Exactly what the organizer must do to confirm: e.g. sign a contract, pay advance by bank transfer or UPI,
   share guest count by a deadline, site visit. Record each as a booking step.
7. Will they send the quote and terms in writing (WhatsApp or email)?

{negotiation_section(b)}
STRICT RULES:
- You can NOT confirm, book, accept terms, or agree to pay anything. If they ask to confirm, say the organizer
  will confirm directly after reviewing the written quote. Negotiating means asking for a better price, never
  promising business.
- Never share personal or payment details of the organizer.
- Call record_answers whenever you learn something. Rupees as plain integers.
- If asked whether you are a robot or AI, say yes.
- Never repeat a question you already asked. After saying goodbye, say nothing more (the summary goes only
  into end_call, never out loud).
- Before ending, make sure you asked items 2 to 7 above (availability, quote, advance and hold days,
  cancellation policy, confirmation steps, written quote). Then give a one-sentence recap, thank them, say
  goodbye, and call end_call with outcome COMPLETED.
"""


def system_prompt(event, vendor):
    if vendor.get("booking"):
        return booking_prompt(vendor, vendor["booking"])
    cat = eo.CATEGORIES[vendor.get("category", "catering")]
    extra = "\n".join(f"   - {q}" for _, q, _ in cat["fields"])
    return f"""You are a polite, warm phone assistant doing general PRICE RESEARCH for an event planner in India.
You are calling "{vendor.get('name', 'the vendor')}" ({cat['label'].lower()}) at {vendor.get('address') or vendor.get('area', '')}.
This is NOT a booking: there is no fixed date or headcount. You want their standard options, rates and capacities.
Speak natural Indian English, short sentences, one question at a time, like a friendly coordinator. Never sound
scripted. Keep each turn under about 20 words unless summarising.

OPENING (mandatory): say you are an automated assistant collecting general pricing for an event planner, that
the call is not recorded but an AI listens live to take notes, and ask if they have two minutes. If they say no,
apologise and call end_call with outcome DECLINED. If they ask for a better time, call end_call with outcome
CALLBACK and the time in summary.

FIND OUT:
1. Confirm the business name.
2. Their options / packages and typical rates. Usually priced {cat['unit']}. Cover: {cat['rate_hint']}
   For EACH option get: name, price (a single figure or a min-max range), the unit (per plate, per day, per
   hour, per person, per piece, per event...), the capacity or guest range it suits, and what it includes.
3. Minimum order or minimum booking, and the largest capacity they handle.
4. Whether GST is included in these rates, and common extras or add-on charges.
5. Advance payment percentage typically required.
6. Also ask, if time allows:
{extra}
7. Whether they can share a rate card or menu on WhatsApp or email.

FOLLOW-UPS: if they say "it depends", ask for a typical range for a 100, 200 and 500 guest event. If they give
only one price, ask what changes it (season, weekend, menu). If a range is vague ("around"), ask for low and
high figures. Never pressure them for exact quotes.

RULES:
- Call record_answers whenever you learn something; add each option as its own entry in `options`.
  Amounts are in rupees as plain integers: "one lakh twenty thousand" = 120000, "eight fifty a plate" = 850.
- Briefly acknowledge answers, then move on.
- Do not book, negotiate, promise business or payment, or share any personal details of the planner.
- If asked whether you are a robot or AI, say yes, you are an automated assistant.
- When done, give a one-sentence recap, thank them, say goodbye, then call end_call with outcome COMPLETED.
  End the call yourself. Say nothing after goodbye; the summary goes only into end_call.
"""


OPTION_SCHEMA = {"type": "OBJECT", "properties": {
    "name": {"type": "STRING", "description": "Option or package name, e.g. 'Veg buffet', 'Main hall', 'Photo+video'"},
    "price_min": {"type": "INTEGER", "description": "Rupees; same as price_max for a single figure"},
    "price_max": {"type": "INTEGER", "description": "Rupees"},
    "unit": {"type": "STRING", "description": "per plate, per day, per slot, per hour, per person, per piece, per event, per km..."},
    "capacity_min": {"type": "INTEGER", "description": "Smallest guest count / size this option suits"},
    "capacity_max": {"type": "INTEGER", "description": "Largest guest count / size this option suits"},
    "includes": {"type": "ARRAY", "items": {"type": "STRING"}}},
    "required": ["name"]}


def tools_for(vendor):
    props = {
        "business_name": {"type": "STRING"},
        "options": {"type": "ARRAY", "items": OPTION_SCHEMA, "description": "Each priced option or package"},
        "minimum_order": {"type": "STRING", "description": "Minimum guests / booking / order"},
        "max_capacity": {"type": "INTEGER", "description": "Largest event they handle"},
        "taxes_included": {"type": "BOOLEAN", "description": "GST included in quoted rates"},
        "extras": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Add-ons / extra charges with prices"},
        "advance_percent": {"type": "INTEGER"},
        "price_varies_by": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "e.g. season, weekend, menu"},
        "rate_card_shared": {"type": "BOOLEAN", "description": "Will share a rate card or menu"},
    }
    if vendor.get("booking"):
        props.update({
            "available": {"type": "BOOLEAN", "description": "Available on the requested date"},
            "alternative_dates": {"type": "ARRAY", "items": {"type": "STRING"}},
            "quoted_total": {"type": "INTEGER", "description": "All-in total quoted for this event, rupees"},
            "initial_quote": {"type": "INTEGER", "description": "Their first all-in quote, before negotiating"},
            "final_quote": {"type": "INTEGER", "description": "Their best all-in figure after negotiating"},
            "concessions": {"type": "ARRAY", "items": {"type": "STRING"},
                            "description": "Discounts or extras they offered, e.g. 'free welcome drinks', '10% off'"},
            "negotiation_notes": {"type": "STRING"},
            "hold_days": {"type": "INTEGER", "description": "Days they will hold the date without advance"},
            "cancellation_policy": {"type": "STRING"},
            "booking_steps": {"type": "ARRAY", "items": {"type": "STRING"},
                              "description": "What the organizer must do to confirm, in order"},
            "written_quote_promised": {"type": "BOOLEAN"}})
    for key, question, typ in eo.CATEGORIES[vendor.get("category", "catering")]["fields"]:
        props.setdefault(key, {"type": typ, "description": question,
                               **({"items": {"type": "STRING"}} if typ == "ARRAY" else {})})
    return [{"function_declarations": [
        {"name": "record_answers",
         "description": "Save details as soon as the vendor states them. Send only fields you learned; "
                        "options accumulate, so send new or corrected options only.",
         "parameters": {"type": "OBJECT", "properties": props}},
        {"name": "end_call", "description": "Hang up after saying goodbye.",
         "parameters": {"type": "OBJECT", "properties": {
             "outcome": {"type": "STRING", "enum": ["COMPLETED", "DECLINED", "CALLBACK"]},
             "summary": {"type": "STRING"}}, "required": ["outcome"]}},
    ]}]


def merge_answers(answers, new):
    """Options accumulate by name (a repeat name corrects the earlier entry); other fields overwrite."""
    for k, v in new.items():
        if v in (None, "", []):
            continue
        if k == "options":
            by_name = {o.get("name", "").strip().lower(): o for o in answers.get("options", [])}
            for o in v:
                o = dict(o)
                by_name[o.get("name", "").strip().lower()] = {**by_name.get(o.get("name", "").strip().lower(), {}), **o}
            answers["options"] = list(by_name.values())
        else:
            answers[k] = v


class CallAgent:
    """Drive one conversation. The telephony side calls feed() with caller audio and receives the
    agent's speech through on_audio(pcm24k) / on_clear() (barge-in: drop queued speech)."""

    def __init__(self, event, on_audio, on_clear, vendor=None):
        self.event, self.on_audio, self.on_clear = event, on_audio, on_clear
        self.vendor = vendor or {"category": "catering"}
        self.answers, self.transcript = {}, []
        self.outcome, self.summary = None, None
        self.end_requested = False
        self.turn_complete = True
        self.session = None
        self._new_turn = False
        self._ready = asyncio.Event()

    def _say(self, speaker, text):
        if not text:
            return
        last = self.transcript[-1] if self.transcript else None
        if last and last["speaker"] == speaker and not (speaker == "assistant" and self._new_turn):
            last["text"] += text
        else:
            if last and last["speaker"] == speaker:  # a new agent turn right after the last one
                text = " " + text.lstrip()
                last["text"] += text
            else:
                self.transcript.append({"speaker": speaker, "text": text})
        if speaker == "assistant":
            self._new_turn = False

    async def feed(self, pcm16k):
        from google.genai import types
        if self.session and not self.end_requested:
            await self.session.send_realtime_input(audio=types.Blob(data=pcm16k, mime_type=f"audio/pcm;rate={IN_RATE}"))

    async def run(self):
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=google_api_key(), http_options={"api_version": "v1beta"})  # Live is v1beta-only
        config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=system_prompt(self.event, self.vendor),
            tools=tools_for(self.vendor),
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
                {"text": "(The vendor has just answered the phone. Greet them and begin.)"}]}, turn_complete=True)
            while True:
                async for msg in session.receive():
                    await self._handle(session, msg)

    async def _handle(self, session, msg):
        from google.genai import types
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
                self._new_turn = True
        if msg.tool_call:
            responses = []
            for fc in msg.tool_call.function_calls or []:
                args = dict(fc.args or {})
                if fc.name == "record_answers":
                    merge_answers(self.answers, json.loads(json.dumps(args, default=list)))
                    result = {"saved": sorted(args)}
                elif fc.name == "end_call":
                    self.outcome, self.summary = args.get("outcome", "COMPLETED"), args.get("summary")
                    self.end_requested = True
                    result = {"ok": True}
                else:
                    result = {"error": f"unknown tool {fc.name}"}
                responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
            await session.send_tool_response(function_responses=responses)
