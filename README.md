# EventOps Gateway: vendor data collection and verification

A hackathon demo of one end-to-end catering workflow for a 200-person event: find vendors, run a test call, check the written quote, and weigh public evidence. It shows a shortlist with each vendor's conflicts and the next follow-up. It does not book anything or take payments.

Stack: Python 3 standard library and a single HTML page. There is nothing to install, and no keys are needed.

```bash
python3 server.py --reset        # http://127.0.0.1:8000, clean state
python3 test_demo.py             # end-to-end checks, prints ALL CHECKS PASSED
```

![Shortlist](docs/shortlist.jpg)

## Demo script (no keys)

1. **Discover Vendors**: Bengaluru / catering returns 4 unique businesses. The fixture contains a duplicate place ID, which is removed.
2. **Run Test Call**: tick "I am starting this call myself", then call each vendor.
   - Saffron Spoon gives a verbal price of ₹1,35,000 all-in.
   - Green Leaf does not answer (NOT_REACHED). Use "Schedule human follow-up".
   - Royal Feast answers but never sends a quote.
3. **Upload Quote**: pick Saffron Spoon and load `saffron_spoon_quote.txt` (₹1,60,000 all-in). Review the extracted fields, then confirm.
4. **Review Evidence**: check Saffron Spoon's public profile. It corroborates the business identity. The price on its offers page is ignored, because public evidence cannot support price or availability.

Result: Saffron Spoon shows both amounts, **PRICE_CONFLICT** and **Needs review**.

## Live discovery, any vendor type

Pick an area (for example "HSR Layout, Bengaluru") and a vendor type:

- catering, decor, venue, photography, DJ/sound, makeup, tent house, florist, invitations or transport.

**Where results come from.** With a Gemini key (`GOOGLE_API_KEY`, or the keychain entry `eventops-google-api-key`), discovery uses Gemini's **Grounding with Google Maps** for real-time listings. Duplicates are removed by Maps ID, and only business info is kept (no phone numbers). If `GOOGLE_PLACES_API_KEY` is set, the Places API is used instead. With no key, fixtures are used.

**What each vendor type changes.** Every type has its own verification questions and fields in `eventops.CATEGORIES`. The phone agent asks those questions, and the shortlist shows those fields.

**JustDial is not used.** Its terms of service forbid scraping.

## Plan & Book chat (`/book`)

Describe your event in the chat, for example: "Wedding reception in Whitefield, Bengaluru on 6 March for 300 guests, budget 10 lakh, veg food, DJ, stage decor, photographer". Then:

1. **Gemini works out what to book.** Your requests are marked "must" and sensible extras "nice". It asks only for a missing area, date or guest count.
2. **The plan panel fills in.** For each vendor type you get live listings, a suggested vendor, and an estimated cost. The estimate comes from the vendor's rate card when one is on file, or is a Google-grounded AI market estimate labeled unverified. The total is compared with your budget.
3. **Confirm & start calls.** The agent calls every vendor in the plan one at a time, all to the test number, starting with unverified estimates. On each call it confirms availability and **negotiates the price**:
   - Its target sits 30% of the way into the estimate range, and it won't go past the top of the range.
   - It anchors only on the real market range and never reveals your target or budget.
   - It makes at most three polite asks and invents no competing quotes.

   Results appear in the chat: the opening price and the negotiated price with the saving, concessions, advance, hold days and the vendor's booking steps.
4. **You book directly with each vendor**, then press **I booked this**. The app never confirms bookings or takes payment.

![Plan and book chat](docs/plan-and-book.jpg)

## Rate-card research calls

Live agent calls are general price research, not booking requests. For the chosen vendor type, the agent asks for:

- each option or package, with its price range, unit (per plate, per day, per slot, per hour, per person, per piece or per event), the capacity it suits, and what it includes
- minimum order and maximum capacity
- whether GST is included, extras, and the usual advance
- what makes the price vary
- the questions specific to that vendor type
- whether they'll share a rate card

The answers become rate cards. The **Market rates** table shows the low, typical and high rate for each vendor type and unit.

## Insights database

Every finished call is stored in SQLite at `data/eventops.db`. The database is kept when you use Reset demo. It has four tables:

| Table | What it holds |
|---|---|
| `vendors` | Every business found in discovery, with its area, rating and website |
| `calls` | Each call's outcome, a summary, the sentiment, red flags and the transcript |
| `facts` | Facts the vendor stated, each with a verbatim evidence quote and a confidence level |
| `action_items` | Next steps for the organizer |
| `rate_cards` | One row per option, with price range, unit, capacity range, inclusions and whether GST is included |

For live calls, Gemini pulls the facts out of the transcript using structured output. The UI's **Insights database** panel shows the latest call per vendor. You can also query it directly:

```bash
sqlite3 data/eventops.db "SELECT v.name, f.key, f.value, f.evidence FROM facts f JOIN vendors v USING(place_id) WHERE v.category='venue'"
```

## How verification works

Every claim stores its value, source type (`LISTING`, `CALL`, `WRITTEN_QUOTE`, `PUBLIC_PROFILE`), source reference, timestamp and status:

| Status | Meaning |
|---|---|
| `UNKNOWN` | No claim yet, or only a listing or public page |
| `VERBAL_ONLY` | Said on a call only |
| `WRITTEN_QUOTE` | In a confirmed written quote |
| `CORROBORATED` | Two different source types agree on equivalent terms |
| `CONFLICT` | Equivalent terms with different values. Both values stay visible |

Price claims are compared only when the basis (all-in or per plate), date, headcount and inclusions all match. Otherwise the shortlist says "terms differ, values not compared". Public pages can support only `business_identity`.

## Adapters

| Area | Default (no keys) | Optional live adapter |
|---|---|---|
| Discovery | `fixtures/places.json` | Google Places (New) Text Search with `GOOGLE_PLACES_API_KEY`. The field mask requests listing fields only (no phone). Raw responses are never written to disk |
| Voice | Simulated from `fixtures/calls.json` | `LIVE_DIALING=1` + `VOICE_PROVIDER`. Requires a person to start the call and a test number marked approved and consenting. No provider is wired in yet |
| Public evidence | `fixtures/evidence.json` | `EVIDENCE_LIVE=1` reads the vendor's own website from its listing. It respects robots.txt and blocks social and aggregator domains |

Calls are never recorded. Quote upload accepts `.txt` files.

## Live Telegram agent calls

The assistant rings an approved, consenting test number on Telegram. A Gemini Live agent then holds the whole conversation in a natural voice: it asks the caterer verification questions, follows up on vague answers, and fills in the answers itself. The organizer watches a live transcript and can hang up at any time.

- **Privacy:** nothing is recorded. Caterer audio is streamed to Gemini for live processing only.
- **No answer:** a call that is unanswered, declined or busy is saved as `NOT_REACHED`.

Setup:

1. **Pick a caller account.** It must be a different Telegram account from the one that receives the calls.
2. **Get Telegram API keys.** Sign in at https://my.telegram.org with the caller account and copy its `api_id` and `api_hash`.
3. **Install the call packages** (Python 3.11):
   ```bash
   uv venv .venv-telegram -p /usr/local/bin/python3.11
   uv pip install -p .venv-telegram/bin/python -r requirements-telegram.txt
   ```
4. **Store the keys in the macOS keychain** so they never sit in files:
   ```bash
   security add-generic-password -a eventops -s eventops-telegram-api-id -w <api_id>
   security add-generic-password -a eventops -s eventops-telegram-api-hash -w <api_hash>
   security add-generic-password -a eventops -s eventops-google-api-key -w <gemini key>
   ```
5. **Log the caller in.** Type the code and the 2FA password yourself:
   ```bash
   .venv-telegram/bin/python telegram_call.py send-code +91...
   .venv-telegram/bin/python telegram_call.py sign-in <CODE>
   ```
6. **Approve the callee.** Put its number in `data/test_numbers.json` (gitignored) with `"approved": true, "consent": true`.
7. **Start the server in live mode:**
   ```bash
   LIVE_DIALING=1 VOICE_PROVIDER=telegram TELEGRAM_CALLER_PHONE=+91... .venv-telegram/bin/python server.py
   ```

To make a call, open Run Test Call and choose Live Telegram test call. Enter the approved number, tick "I am starting this call myself", then click Run test call.

Optional settings:

| Variable | Default | What it does |
|---|---|---|
| `GEMINI_LIVE_MODEL` | `gemini-3.8-live` | Gemini Live model |
| `GEMINI_VOICE` | `Kore` | Agent voice |
| `AGENT_MAX_CALL_SECONDS` | `300` | Time limit for a call |
| `TELEGRAM_RING_TIMEOUT` | `45` | Seconds to ring before `NOT_REACHED` |
