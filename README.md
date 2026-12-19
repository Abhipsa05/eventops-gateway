# EventOps Gateway

An event-planning assistant that does the work of sourcing vendors in India. You describe the event in a chat. It works out which vendors you need, finds real local businesses, estimates each cost, and then phones each vendor with an AI voice agent. The agent checks availability, negotiates the price and records every quote as structured, sourced data. It stops short of booking and payment: those stay with a person.

![Plan and book chat](docs/plan-and-book.jpg)

**Demo videos**

- **End-to-end demo of `/book` (2:22):** [watch on Google Drive](https://drive.google.com/file/d/1YmRw6EW-WsaKSWBcgbdSyvCNkVRFO6bQ/view?usp=sharing). There's also a copy in the repo at [`docs/demo.mp4`](docs/demo.mp4).
- **Phone recording:** [watch on Google Drive](https://drive.google.com/file/d/19FqkJ7KWdYIczOhrh1prG2gy2lBQ6_rX/view?usp=drive_link).

The end-to-end demo was recorded with `demo/record_demo.py`. It goes from the chat to the plan, then confirm, then three negotiated calls, then the results. The calls are **rehearsals**: the real Gemini agent negotiates with a second Gemini voice playing each vendor, and no phone is dialed. Waiting is sped up.

## The problem

**Who does this work today.** Event planners and coordinators, or the host themselves for smaller events.

For a typical Indian event (a reception, a corporate offsite, a 300-guest wedding), someone has to:

- find a venue, caterer, decorator, photographer, DJ and makeup artist
- shortlist a few of each from Google Maps, JustDial, Instagram and word of mouth
- phone each one to ask whether they're free and what it costs
- haggle, then chase written quotes on WhatsApp

That is dozens of calls per event, with the answers spread across call logs and chat threads.

**Who pays for it.**

- **The planner pays in time:** days of calling per event. That's the bottleneck on how many events a small planning business can take on.
- **The client pays the rest:** through the planner's fee or markup.
- **When the work is done badly, it costs money too.** A price said on the phone often doesn't match the written quote. Terms such as "all-in", GST, per plate or per event are compared inconsistently. Nobody keeps a record of who said what.

## What it does now

### End to end, without a person

1. **Turns a chat message into a vendor plan** (`/book`). For example: "Wedding reception in Whitefield, Bengaluru on 6 March for 300 guests, budget 10 lakh, veg food, DJ, stage decor, photographer."
   - Gemini works out which vendor types are needed and asks only for a missing area, date or guest count.
   - Ten vendor types are supported: catering, venue, decor, photography, DJ/sound, makeup, tent house, florist, invitations and transport.
2. **Finds real, current local listings.** Gemini's Grounding with Google Maps returns them, with duplicates removed by Maps ID. Only business info is kept, never phone numbers.
3. **Estimates every cost.**
   - When a vendor's rate card is on file, it uses that.
   - Otherwise it uses a Gemini market estimate grounded in a live Google search, labeled "unverified" and showing how it was worked out.
   - The total is compared with the budget: within, may exceed, or over.
4. **Phones vendors with a natural-voice AI agent** (Gemini Live over Telegram voice calls). On every call it:
   - says it is automated, that the call isn't recorded, and asks for consent
   - follows up on vague answers ("around one and a half lakh" becomes "what's your exact all-in figure, and is GST included?")
   - hangs up by itself when it's done
5. **Negotiates the price** after you press Confirm & start calls.
   - Its target and ceiling come from the estimate. It anchors only on the real market range, never reveals your budget, makes at most three polite asks and invents no competing quotes.
   - It records the opening quote, the final quote and any concessions, plus the advance, the hold period, cancellation terms and the vendor's own steps to confirm.
   - Example from testing: ₹2,50,000 → ₹2,20,000 plus free welcome drinks.
6. **Researches rate cards** (in the research console). It asks a vendor for its options and price ranges with units (per plate, per day, per slot), capacities, minimums, GST, extras and the advance. Results become market rates for each vendor type.
7. **Checks written quotes against what was said on the phone.**
   - It pulls the date, headcount, dietary coverage, total, taxes, inclusions and expiry out of an uploaded quote.
   - It compares only like-for-like terms. If the call said ₹1,35,000 all-in and the written quote says ₹1,60,000 all-in for the same date, headcount and inclusions, both amounts stay visible, the vendor is flagged **PRICE_CONFLICT**, and the case is marked **Needs review**.
8. **Stores everything in SQLite** (`data/eventops.db`): vendors, calls with transcripts, facts with a verbatim quote of what the vendor said, rate cards, action items, booking requests and planner sessions.

### Where a person is still needed, deliberately

- **Starting calls.** Every call or batch of calls needs a person to tick "I start these calls myself". Calls only go to an approved, consenting test number (`data/test_numbers.json`).
- **Booking and payment.** The agent may not confirm a booking, accept terms or agree to pay. You review the written quote, pay the advance directly to the vendor, and press "I booked this".
- **Reviewing a quote.** The organizer checks and corrects the fields pulled from an uploaded quote before they count as evidence.
- **One-time setup.** The Telegram login code and the API keys are typed by you and kept in the macOS keychain.

## What it could do next, and why not now

| Next step | Why not now |
|---|---|
| **Call real vendor numbers** instead of one test number | Automated calls to businesses in India need DLT registration, DND scrubbing and recorded consent under TRAI rules, plus a proper telephony provider rather than a personal Telegram account. We kept to one consenting test number on purpose. |
| **Use the Crustdata data** in `~/crustdata-events` (1,905 Indian event companies with domain, headcount, revenue, LinkedIn and categories) to check business identity and gauge vendor size | It arrived late in the hackathon. The natural join is the vendor's website domain from the Maps listing against Crustdata's `domain`, feeding the existing `business_identity` corroboration. It's not wired in, so **this build makes no Crustdata calls**. |
| **Book and pay inside the app** | Taking payments on someone's behalf brings payment-aggregator regulation, refund liability and dispute handling. The value right now is reaching a trustworthy quote faster, not moving money. |
| **Take quotes from WhatsApp** and read PDF or image quotes | Needs WhatsApp Business API approval and a document parser. Today quotes are uploaded as `.txt`. |
| **Hindi, Kannada and Tamil calls** | Gemini Live can do it, but the verification and negotiation prompts need testing with native speakers first. |
| **Re-check quotes and availability on a schedule** | Needs a job runner and vendor consent to repeat calls. |
| **Rank vendors by review quality** | Needs a source of reviews that is allowed to be used. We don't scrape (JustDial's terms forbid it). |

## How to run it

**Demo with no keys** (fixtures and simulated calls, standard library only):

```bash
python3 server.py --reset        # http://127.0.0.1:8000 (research console); /book is the chat planner
python3 test_demo.py             # end-to-end checks, prints ALL CHECKS PASSED
```

In the console: Discover (Bengaluru / Caterers), then Run Test Call for each vendor, Upload Quote (`saffron_spoon_quote.txt`) and Review Evidence. Saffron Spoon shows both prices, PRICE_CONFLICT and Needs review. Green Leaf is NOT_REACHED with a human follow-up, and Royal Feast is missing its written quote.

**Live mode** (real listings, Gemini planning and estimates, AI phone agent):

1. **Install the call packages** (Python 3.11):
   ```bash
   uv venv .venv-telegram -p /usr/local/bin/python3.11
   uv pip install -p .venv-telegram/bin/python -r requirements-telegram.txt
   ```
2. **Store the keys in the macOS keychain** so they're never written to files. The Telegram keys come from https://my.telegram.org.
   ```bash
   security add-generic-password -a eventops -s eventops-google-api-key   -w <gemini key>
   security add-generic-password -a eventops -s eventops-telegram-api-id  -w <api_id>
   security add-generic-password -a eventops -s eventops-telegram-api-hash -w <api_hash>
   ```
3. **Log in the Telegram caller account.** Type the code and the 2FA password yourself:
   ```bash
   .venv-telegram/bin/python telegram_call.py send-code +91...
   .venv-telegram/bin/python telegram_call.py sign-in <CODE>
   ```
4. **Approve the callee.** List the test number in `data/test_numbers.json` (gitignored): `[{"number": "+91...", "approved": true, "consent": true}]`.
5. **Start the server:**
   ```bash
   LIVE_DIALING=1 VOICE_PROVIDER=telegram TELEGRAM_CALLER_PHONE=+91... .venv-telegram/bin/python server.py
   ```

**Rehearsal mode** (no phone, no Telegram login): set `VOICE_PROVIDER=rehearsal` instead of `telegram`. Each vendor is played by a second Gemini Live voice. It has a hidden opening price, a floor it won't go below, and gradual concessions. The chat labels every call as a rehearsal.

**Record the demo video:** `.venv-telegram/bin/python demo/record_demo.py`. It needs `playwright`, `imageio-ffmpeg` and `playwright install chromium`. It uses a separate temporary state and database, and writes `docs/demo.mp4`.

Optional settings: `GEMINI_LIVE_MODEL` (default `gemini-3.8-live`), `GEMINI_VOICE` (`Kore`), `GEMINI_TEXT_MODEL` (`gemini-3.5-flash`), `AGENT_MAX_CALL_SECONDS` (`300`), `TELEGRAM_RING_TIMEOUT` (`45`). Each is described in `.env.example`.

## How it's built

```
 Organizer ──chat──▶ /book (static/book.html)              Research console / (static/index.html)
                         │                                          │
                         ▼                                          ▼
                 server.py  (stdlib ThreadingHTTPServer; checks origin, JSON and the human-started flag)
     ┌───────────────┬───────────────┬───────────────────────────┬────────────────────────────┐
     ▼               ▼               ▼                           ▼                            ▼
 planner.py      eventops.py      insights.py               telegram_call.py ◀──────▶  voice_agent.py
 Gemini text     discovery,       SQLite: vendors, calls,   Telethon + py-tgcalls      Gemini Live
 (structured     claims, quote    facts, rate_cards,        caller account; 48 kHz      native audio:
 output): needs  extraction,      action_items, booking_    call audio <-> 16/24 kHz    listens, asks,
 + Google-       conflict rules,  requests, planner_        resampling; 10 ms frames    negotiates;
 grounded        category specs   sessions; Gemini          paced into the call         record_answers /
 estimates       (10 types)       extraction of facts                                    end_call tools
     │               │
     ▼               ▼
 Gemini API: Grounding with Google Maps (live listings) and Google Search (price estimates)
```

**Models**

- **`gemini-3.8-live`** (Live API, native audio) runs the phone conversations. It hears 16 kHz PCM, speaks 24 kHz PCM, and calls the tools `record_answers` and `end_call`.
- **`gemini-3.5-flash`** handles:
  - planning: free text to vendor plan, with structured JSON output
  - estimates, grounded in Google Search
  - discovery, through Grounding with Google Maps
  - pulling facts, rate cards and red flags out of transcripts, with structured output

**Tools and libraries**

- **Telegram voice calls:** Telethon and py-tgcalls/ntgcalls. Each call goes from a logged-in caller account to the approved test number.
- **Everything else** is the Python standard library: HTTP server, SQLite, `audioop` resampling, `urllib` with the `certifi` certificate bundle.
- **Front end:** two static HTML pages with no build step.

**Data and where state lives**

| State | Where |
|---|---|
| Working state of the research console (vendors, claims, calls, quotes, follow-ups) | `data/state.json` (wiped by Reset demo) |
| Durable knowledge: vendors, calls and transcripts, facts with evidence, rate cards, action items, booking requests, planner chat sessions | `data/eventops.db` (SQLite) |
| Calls in progress (status, live transcript) | Server memory (`server.LIVE`) |
| Telegram login | `data/telegram_caller.session` |
| API keys | macOS keychain (`eventops-*`) |
| Approved test numbers | `data/test_numbers.json` |
| Offline demo data | `fixtures/` (listings, scripted calls, sample quotes, public evidence) |

Everything under `data/` is gitignored. Raw API responses and call audio are never written to disk.

**Crustdata:** not called in this build. See "What it could do next".

**How a claim is verified**

Every claim stores its value, source type (`LISTING`, `CALL`, `WRITTEN_QUOTE`, `PUBLIC_PROFILE`), source reference, timestamp and status:

| Status | Meaning |
|---|---|
| `UNKNOWN` | No claim yet, or only a listing or public page |
| `VERBAL_ONLY` | Said on a call only |
| `WRITTEN_QUOTE` | In a confirmed written quote |
| `CORROBORATED` | Two different source types agree on equivalent terms |
| `CONFLICT` | Equivalent terms with different values. Both values stay visible |

Prices are compared only when the basis (all-in or per plate), date, headcount and inclusions match. Public or social pages can support business identity only, never date-specific availability or price.

## Approaches we tried

**What worked**

- **One Gemini Live session for the whole call.** Hearing, deciding and speaking in a single real-time stream gave a natural voice, quick replies and polite interruption handling. Tools for answers and hang-up kept the output structured.
- **Grounding with Google Maps for discovery.** It returns real, current listings with stable Maps IDs for removing duplicates, using the same Gemini key.
- **Comparing like with like.** Price claims carry their terms (basis, date, headcount, inclusions), so a per-plate figure is never flagged as conflicting with an all-in total.
- **Writing down what the agent must not do,** such as never revealing the budget, never inventing quotes and never committing, made its behavior predictable in testing.
- **One end-to-end test file** (`test_demo.py`) that drives the real HTTP server with fakes for the network. It caught real bugs:
  - a ₹12,000 add-on was being shown as a caterer's "From" price
  - an empty `fields` list blanked a confirmed quote
  - two calls with the same timestamp made the "latest call" ambiguous

**What didn't work, and what we did instead**

| Tried | Problem | Instead |
|---|---|---|
| Google Places API | `PERMISSION_DENIED` on the key's project | Gemini Grounding with Google Maps |
| Scraping JustDial | Their terms forbid it | Not done; Google listings only |
| macOS `say` speech plus a manual "Speak" button per question | Sounded robotic, and the organizer had to drive every turn | Gemini Live native-audio agent that runs the conversation itself |
| Organizer typing answers during the call | Slow and easy to get wrong | Agent records answers through tool calls; Gemini extraction after the call adds evidence quotes |
| Local Whisper and Kokoro (about 600 MB of downloads) | Not needed once Gemini Live handled listening and speaking | Skipped |
| `gemini-2.5-flash-native-audio-latest` | The alias rejected audio input | `gemini-3.8-live`. `gemini-4-live` also worked, but dropped the "automated assistant" disclosure, so we didn't use it |
| google-genai SDK defaults | It defaults to API `v1`, where Live returns 404 | Pinned `v1beta` |
| python.org Python 3.11 | No CA certificate bundle, so HTTPS failed | `certifi` bundle, with verification left on |
| Homebrew Python 3.14 | `ensurepip` and `uv` failed on this macOS | Python 3.11 virtual environment for the call packages |
| First negotiation prompt | The agent said the organizer's target out loud and hung up before asking about cancellation | Rules: never state the target, ceiling or budget; anchor on the market range; finish the checklist before ending |
| Booking checks tied to one fixed event | Didn't fit general price research | Two agent modes: rate-card research, and availability-plus-negotiation for a specific booking |
| An options page for booking | Too many decisions for the organizer | The chat planner works out the needs, then estimates, then calls once you confirm |
| The first live Telegram call | Rang out with no answer (NOT_REACHED) and errors weren't logged | Added full error logging. The next attempt connected |

## Safety and privacy rules

- **Disclosure and consent:** every call opens by saying it's automated, that it isn't recorded, and asking for consent. A refusal ends the call as DECLINED.
- **Who gets called:** only the approved, consenting test number, and only after a person starts it. Live dialing is off by default.
- **No vendor phone numbers or personal contact details** are collected from listings.
- **No booking, no payment,** and no commitments made by the agent.
- **Request checks:** the local server refuses requests from other origins and non-JSON requests (protection against CSRF and DNS rebinding).

## Contributors

- [@Abhipsa05](https://github.com/Abhipsa05)
- [@sancheti17](https://github.com/sancheti17)
- [@papasanimohansrinivas](https://github.com/papasanimohansrinivas)

## Repository map

| File | What it does |
|---|---|
| `server.py` | HTTP API, live-call orchestration, chat-planner routes |
| `eventops.py` | Discovery adapters, vendor types, claims and conflict rules, quote extraction, evidence |
| `planner.py` | Chat planning and cost estimates (Gemini) |
| `voice_agent.py` | Gemini Live phone agent (research, and availability plus negotiation) |
| `telegram_call.py` | Telegram caller, audio streaming, login commands |
| `rehearsal_call.py` | AI-played vendor for rehearsals and demos (no phone) |
| `demo/record_demo.py` | Records the end-to-end demo video |
| `insights.py` | SQLite knowledge base, market rates, planning ranks, booking requests |
| `static/book.html` | Chat planner |
| `static/index.html` | Research console |
| `fixtures/` | Offline demo data |
| `test_demo.py` | End-to-end checks |
| `BUILD_LOG.md` | Dated record of what was built and what was verified |
