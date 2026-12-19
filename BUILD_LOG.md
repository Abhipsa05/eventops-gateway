# BUILD_LOG

## 2026-12-19: pivot to vendor data collection and verification

**Starting point.** The existing EventOps Gateway repo was not on this machine or on the Abhipsa05 GitHub account, so its stack could not be reused. The project was started fresh with the Python 3 standard library and a single HTML page, which needs no installs and no keys.

### What actually worked (verified)

All checks below ran on Python 3.14.4 with no API keys set.

- **`python3 test_demo.py` printed `ALL CHECKS PASSED`.** It starts the real HTTP server on a temporary state file and runs these checks:
  - **Clean reset with no keys:** discovery uses fixtures, evidence uses fixtures, live dialing is off and recording is off.
  - **Discover:** Bengaluru / catering returns 4 businesses. The duplicate place ID in the fixture is removed. A second discover run adds nothing. Only listing fields are kept (no phone or email).
  - **Acceptance case (Saffron Spoon):**
    - The call says ₹1,35,000 all-in. The quote says ₹1,60,000 all-in for the same date, headcount and inclusions.
    - Both amounts are kept, with source type, reference, timestamp and status.
    - The price status is `CONFLICT`, the flag is `PRICE_CONFLICT` and the case is `Needs review`.
    - The public profile corroborates `business_identity`. Its price claim (from the offers page) is rejected, and no public claim ever touches price or availability.
    - The next follow-up names both amounts.
  - **No answer (Green Leaf):** the call outcome is `NOT_REACHED` with no answers stored, and the case is `Follow-up needed`. "Schedule human follow-up" records a follow-up.
  - **Missing quote (Royal Feast):** the price is `VERBAL_ONLY`, the case is `Follow-up needed`, and the next step is "Request a written quote".
  - **Agreeing sources (Annapurna):** call and quote agree, so the price is `CORROBORATED` and the case is `Ready for decision`.
  - **Equivalent terms only:**
    - A per-plate verbal price against an all-in written price is not compared ("terms differ").
    - A different headcount is not flagged as a conflict.
    - Public evidence for availability raises an error.
  - **Live dialing guard:**
    - A live call through the API with default env returns 403.
    - With live mode enabled, the guard refuses three cases: a call not started by a person, a number without consent, and a number not in the list.
    - It allows only an approved, consenting number started by a person.
  - **Storage:** no raw Google response text is stored.
- **Browser (Chrome, against `python3 server.py --reset`):**
  - The real buttons were clicked in this order: Reset, Discover, call the three vendors, upload `saffron_spoon_quote.txt` from the sample menu, review the extracted fields, Confirm, check evidence.
  - The shortlist rendered both amounts, `PRICE_CONFLICT`, `Needs review`, `NOT_REACHED` with a follow-up button, and the missing quote for Royal Feast.
  - Screenshot: `docs/shortlist.jpg`.

### Not verified / not built

- **Google Places live adapter:** the code is written against Places API (New) Text Search with a listing-only field mask, but it was never run because there is no key. **Unverified.**
- **Live voice:** only the guard rails exist. No telephony provider is wired in, and `LiveVoiceAdapter.call` raises NotImplementedError after its checks pass.
- **Official-page evidence adapter (`EVIDENCE_LIVE=1`):** written but never run against a real site. **Unverified.**
- **Quote upload:** accepts `.txt` only. PDF and image quotes are not parsed.

### Open issues from the review pass (not yet fixed)

An automated code review after the build found these:

1. **Wrong-date or wrong-headcount quotes can show "Ready for decision".** Claims on different terms are skipped rather than flagged, and nothing checks the quote against the event's date and headcount. The acceptance case is unaffected, because there the terms match.
2. **Malformed POST bodies drop the connection** instead of returning JSON 400. This covers non-object JSON, a bad Content-Length, invalid UTF-8, and non-string fields.
3. **No Origin or Host check.** Another web page could POST to the local server, so `human_initiated` is only a client flag.
4. **Quote extraction picks the wrong branch on some lines:**
   - `Total for 200 guests: ...` is read as a guest count, so the total is lost.
   - `Inclusions: buffet menu, ...` is read as dietary coverage, so inclusions are lost.
5. **Organizer-edited totals with decimals are mangled** (`1,60,000.50` becomes 16000050).
6. **Business-name variants can raise a false identity CONFLICT,** for example "Catering" against "Caterers", or a generic first line such as "QUOTATION".
7. **The official-page adapter has three problems:** it follows redirects without re-checking the blocklist, robots.txt is fetched with no timeout, and HTTP errors are not caught.
8. **A corrupt test-numbers file breaks `/api/state`.**
9. **Display only:** some underscores show in labels.

## 2026-12-19: live Telegram test calls

**What was built.**
- `telegram_call.py`: a separate Telegram caller account (a Telethon session) rings ONE approved, consenting test number using py-tgcalls.
  - The caterer verification script is spoken with macOS `say` (voice Rishi, en_IN) and streamed as raw 48 kHz PCM, so no ffmpeg is needed.
  - The organizer types the answers in the UI.
  - Nothing is recorded.
  - A call that is unanswered, declined, busy or dropped becomes `NOT_REACHED`.
- **New script questions:** the business name, the FSSAI license number, whether Jain food is prepared separately, GST and service charges, and how long the written quote stays valid.
- **Fixed for live calls:** review issues #2 (malformed bodies), #3 (Origin, Host and JSON checks against CSRF), #8 (a corrupt test-numbers file now approves nothing) and #9 (labels).

### Verified
- **`test_demo.py` passes on Python 3.14 (stdlib) and 3.11 (`.venv-telegram`).** New checks:
  - A cross-origin or `text/plain` POST is refused with 403. Non-object JSON and invalid UTF-8 return 400.
  - The number `+91 0000000001` matches `+910000000001` after normalization.
  - The live routes run end to end over HTTP with a fake caller:
    - dial, then speak, then save answers and hang up
    - a no-answer call becomes `NOT_REACHED`
    - a second dial to a number already in a call is refused
    - a finish with a bad outcome returns 400 and keeps the call
- **Live-mode server:** with the real number file, the guards refuse a call not started by a person (403) and a number not on the list (403).
  - The approved number passes the guards and then stops at the missing caller credentials. That is where setup is still needed.
- **Speech:** `say` produces 48 kHz mono 16-bit audio, and a 4-second question clip was generated.
- **Browser:** the live-call panel renders with a Speak button for each question and the answer fields.
- **Second review pass:** pytgcalls API use was checked against the installed source. The review found four bugs, all fixed:
  - Speak after a hang-up would have rung the number again.
  - Typed answers were lost on a validation error.
  - A double click could dial the same number twice.
  - A failed start left the session file locked.

### NOT verified
- **No real Telegram call has been placed.** That needs a separate caller account, its `api_id` and `api_hash`, and a one-time login where you type the code yourself. Untested until then:
  - audio quality
  - ringing and answer detection
  - whether `play()` cleanly swaps clips mid-call
- The approved test number is stored only in `data/test_numbers.json`, which is gitignored and not in the repo.

Review issues #1, #4, #5, #6 and #7 from the first pass are still open.

## 2026-12-19: autonomous Gemini Live agent on Telegram calls

**What changed.**
- `voice_agent.py`: one Gemini Live session (`gemini-3.8-live`, voice "Kore") hears the caterer, picks the next question, asks follow-ups, and speaks with a natural voice.
  - It stores answers through a `record_answers` tool and hangs up through `end_call`.
  - Caterer audio is streamed to Google for live processing and never written to disk.
  - The opening line says the call isn't recorded and that an AI listens live to take notes.
- `telegram_call.py`:
  - Incoming call audio (48 kHz) is resampled to 16 kHz and sent to the agent.
  - The agent's 24 kHz speech is resampled to 48 kHz and pushed into the call as 10 ms frames, with silence when it's quiet.
  - When the caterer interrupts, queued speech is dropped.
  - The call ends on `end_call`, a caterer hang-up, the organizer's Hang up button, or a 5-minute limit.
- The manual Speak buttons are gone. The UI now shows a live transcript and the answers captured so far.
- The Google API key is read from the macOS keychain (`eventops-google-api-key`) or `GOOGLE_API_KEY`.

### Verified
- **Offline test against real Gemini Live, no phone:** synthesized caterer replies went in, and the agent:
  - gave the automated-assistant disclosure
  - captured the business name, FSSAI number, availability, headcount and dietary coverage through the tool
  - asked "Is the Jain food prepared separately?"
  - followed "around one and a half lakh" with a request for the exact all-in price and whether GST is included
- **Two gotchas found:**
  - google-genai 3.12 defaults to API `v1`, and Live returns 404 there, so the code pins `v1beta`.
  - The `gemini-2.5-flash-native-audio-latest` alias rejects audio input.
- **`test_demo.py` passes on both Pythons,** using a fake caller for the live routes.

### NOT verified yet
- A real Telegram call with the agent: frame pacing, audio quality, and latency on a phone line.
- Synthetic-voice transcription sometimes misheard the first short reply. Hints for Indian English (`en-IN`) and a custom vocabulary were added.

## 2026-12-19: live discovery for any area and vendor type, generic agent, insights database

**What changed.**
- **Live discovery** uses Gemini's Grounding with Google Maps on the existing Gemini key. The key's project doesn't have the Places API enabled; it returns `PERMISSION_DENIED`.
  - Three searches run in parallel, about 15 seconds total.
  - Each result is a real Maps listing. Duplicates are removed by Maps `cid`.
  - The Phone line is dropped, so no vendor phone numbers are ever kept.
- **JustDial: not used.** Its terms forbid scraping, and the spec rules out restricted sources.
- **Ten event-planning vendor types:** catering, decor, venue, photography, DJ/sound, makeup, tent house, florist, invitations, transport.
  - Each has its own verification questions and fields.
  - The agent prompt, the agent's answer tool, the simulated script and the shortlist are all built from these.
- **Every live call dials the one approved test number** (`data/test_numbers.json`), with the selected vendor's details passed to the agent. "Call all vendors in list" runs the calls one at a time; a person still has to start them.
- **`insights.py` stores everything in SQLite at `data/eventops.db`:** vendors, calls, facts and action items.
  - After a live call, Gemini (structured JSON) extracts facts with a verbatim evidence quote and a confidence level, plus a summary, action items and red flags.
  - Simulated calls store their answers directly.
  - The UI shows this in the Insights database panel, read from `GET /api/insights`.
- **HTTPS fix:** python.org's Python 3.11 ships with no CA bundle, so HTTPS now uses the `certifi` bundle. Verification stays on.

### Verified
- **Live discovery:**
  - catering in Koramangala and photography in Indiranagar (9 photographers)
  - 12 venues in Whitefield in 14.9 s
  - 10 decorators in HSR Layout through the UI
  - no phone fields in any result
- **Gemini extraction on a sample transcript:**
  - `base_price` = 1,42,000, quoting "one lakh forty two thousand plus GST"
  - `gst_included` = false
  - transport extra ₹2,000
  - Jain food prepared separately
  - FSSAI number to follow on WhatsApp
  - quote valid 15 days
  - two sensible action items
- **`test_demo.py` passes on both Pythons.** New checks cover database rows, category scripts and fields, parsing of Maps results, no phone numbers, and refusal of unknown categories.
- **Browser, from a clean reset:** live discovery for decor, a shortlist with decor fields, and the call stored in the insights database.

### NOT verified
- A real Telegram call with the agent for a category other than catering. Only the prompt and tools were generated and inspected.
- Gemini extraction on a real phone-call transcript (only on a typed sample).

## 2026-12-19: rate-card research instead of booking checks

**What changed.**
- **The phone agent now does general price research.** There's no event date or headcount. It identifies itself as an automated assistant collecting general pricing for an event planner and asks for:
  - each option or package, with its price range, unit, capacity range and what it includes
  - minimum order and the largest event they handle
  - GST and extras, and the usual advance
  - what makes the price vary
  - the questions specific to that vendor type
  - whether they'll share a rate card

  When an answer is vague, it asks for typical ranges at 100, 200 and 500 guests. Each vendor type has a typical unit and a rate hint (`eventops.CATEGORIES[...]["unit"/"rate_hint"]`).
- **Options build up during the call, matched by name.** A repeated name corrects the earlier entry.
- **New `rate_cards` table** in `data/eventops.db`, one row per option.
- **`insights.market()`** gives the low, typical and high rate and the capacity range for each vendor type and unit, using each vendor's latest call only (latest by insertion order).
- **UI:** the Insights panel shows a Market rates table and each vendor's rate card.
- **Written quotes:** the written-quote and `PRICE_CONFLICT` workflow is unchanged.
- **Stdlib import:** `voice_agent` now loads Google's SDK only when a call starts, so prompts and tools load on stdlib-only Python.

### Verified
- **Offline Gemini Live test, venue vendor type, synthetic owner voice.** The agent captured structured options: main hall ₹1.5 lakh per day weekday and ₹2 lakh weekend for up to 600; mini hall ₹40,000 per slot for up to 150; veg plate ₹750 and non-veg ₹900; GST extra; 30% advance; in-house catering only; parking for 80 cars; music until 10:30; rate card to follow. It ended the call itself as COMPLETED.
- **`test_demo.py` passes on both Pythons.** New checks cover rate-card rows, the market summary (per plate ₹550–₹950 across two vendors, per event ₹12,000), option merging, a prompt with no booking date, and passing options through.

### NOT verified
- A real Telegram rate-card call over a phone line.

## 2026-12-19: Plan & Book page

**What changed.**
- **New page at `/book`, linked from the console header.** You enter an area, vendor type, event date, guests and an optional budget, and it shows live listings.
- **Ranking:** vendors with a rate card come first, then options that fit the guest count, then options within budget, then the cheapest estimate, then the highest rating. Each listing shows:
  - rating and links (website, Google Maps)
  - its option table, with an estimated cost for your guest count (per-plate and per-person rates are multiplied by guests; per-day and per-event rates are not) and badges for guest fit and budget
  - a seven-step "how to book" guide
- **Headline price:** the "From ₹X" figure uses the vendor type's main unit, so a caterer's per-event add-on can't be the headline. The test caught this bug.
- **Booking requests** live in a new `booking_requests` table with these statuses: DRAFT, CHECKING_AVAILABILITY, AVAILABLE, NOT_AVAILABLE, QUOTE_RECEIVED, BOOKED_BY_ORGANIZER, CANCELLED.
- **Availability check:** "Check availability (call)" runs the agent in booking mode. It asks about the date and guest count for the chosen option, the total quote, advance, hold days, cancellation terms, the vendor's own booking steps (kept in order), and a written quote. Answers update the booking request. The agent is told it may not confirm, negotiate or agree to pay.
- **No mixing:** booking-call answers don't create claims about the event date in the verification model.
- **Re-ranking after a call** uses `cached: true`, so it doesn't run the live search again.
- **The app never confirms a booking or takes payment.** The organizer pays and signs directly with the vendor.

### Verified
- **`test_demo.py` passes on both Pythons.** New checks:
  - ranking and estimates (Saffron veg ₹1.1–1.3 lakh for 200, within budget, ranked first; a per-event add-on not multiplied by guests)
  - cached re-plan
  - guest-count validation
  - creating a booking and its estimate
  - refusal of an unknown status
  - a booking-mode call through a fake caller, which sets QUOTE_RECEIVED with the quote, advance, hold days, cancellation terms and ordered steps
  - no claims about the event date from booking calls, and a booking ID that doesn't match the vendor is refused
- **Browser:** a live search found 15 venues in Whitefield, the cards rendered with the guide and links, and "Create booking request" put a draft in the tracker. I deleted that test row afterwards. Screenshot: `docs/plan-and-book.jpg`.

### NOT verified
- A real availability call in booking mode over Telegram.

## 2026-12-19: chat planner replaces the options page

**What changed.**
- **`/book` is now a chat.** For each organizer message, Gemini (structured output, `planner.py`):
  - updates the event (type, area, date, guests, budget, preferences)
  - works out which vendor types are needed: what you asked for is marked "must", sensible extras are "nice"
  - asks only for missing essentials (area, date, guest count)
- **For every vendor type, in parallel:** live Google Maps search, a suggested vendor, and an estimate.
  - The estimate comes from the vendor's rate card when one is on file.
  - Otherwise it's a Gemini market estimate grounded in Google Search, with how it was worked out, labeled "AI market estimate, unverified".
- **Totals are compared with the budget three ways:** within, may exceed, or over.
- **"Confirm & start calls"** (a person has to tick that they start the calls) creates a booking request per item, then runs the availability-call agent for each vendor one at a time, all to the test number.
  - The chat shows each call starting, a live transcript in the plan panel, and a result line: available or not, the quote compared with the estimate, the advance, hold days and the vendor's booking steps.
  - A summary message comes at the end. "Stop calls" stops the run.
- **"I booked this"** marks an item BOOKED_BY_ORGANIZER. The app still never confirms with a vendor or takes payment.
- **Sessions** persist in the `planner_sessions` table.

### Verified
- **`test_demo.py` passes on both Pythons.** The new end-to-end planner test (fake Gemini, fake caller) covers:
  - asking for a missing date
  - a rate-card estimate for catering (₹1.1 lakh) and an AI estimate for decor
  - budget totals
  - confirming refused while live dialing is off, and refused when a person didn't start it
  - sequential calls producing QUOTE_RECEIVED with a "within the estimate" line, and NOT_AVAILABLE
  - the summary with the quoted total, and "I booked this"
- **Live, in the browser, against the real Gemini and Maps,** from one message: wedding reception, Whitefield, 6 March 2027, 300 guests, ₹10 lakh. In 37 s it produced:
  - six vendor types, 6 to 17 live vendors each
  - grounded estimates for each, such as "300 plates × ₹450–900"
  - an estimated total of ₹4.4–14.35 lakh, so I added the "may exceed budget" case
- Screenshot: `docs/plan-and-book.jpg`.

### NOT verified
- The confirm-and-call run over real Telegram calls (this needs someone to answer each call as the vendor).

## 2026-12-19: price negotiation on confirm-and-call

**What changed.**
- **Confirm & start calls** calls every vendor in the plan, all to the test number, with unverified (AI-estimated) vendors first.
- **Each call has a target and a ceiling.** The target sits 30% of the way into the estimate range, rounded to ₹1,000; the ceiling is the top of the range.
- **The agent negotiates politely:**
  - gets the opening quote without revealing numbers first
  - anchors only on the real market range from the estimate, never stating the organizer's target, ceiling or budget
  - asks for the best price or what could be adjusted, offers a quick decision once the written quote arrives, or asks for a lower advance
  - makes at most three asks, invents no competing quotes, and applies no pressure
  - still asks about the advance, hold period, cancellation terms and confirmation steps
  - still can't confirm, book or agree to pay
- **What's recorded:** `initial_quote`, `final_quote`, `concessions` (in order) and `negotiation_notes`.
- **Where it shows:**
  - the chat reports "opened at ₹X, negotiated down to ₹Y (saved ₹Z, N%), also offered: …"
  - the final summary gives the total saved against opening prices
  - the plan panel shows a crossed-out opening price, the final price and the saving
- **Database:** new `booking_requests` columns (`initial_quote`, `concessions`, `negotiation_notes`, `target_price`), added to existing databases by a migration.

### Verified
- **Offline Gemini Live negotiation,** synthetic caterer voice, 300 guests, opening ₹2,50,000.
  - **First run:** the vendor came down to ₹2,20,000 with free welcome drinks, but the agent revealed the "target" and ended before asking about cancellation and the confirmation steps.
  - **Prompt fixed.**
  - **Second run:** it anchored on the market range only (₹1.35–2.7 lakh), got ₹2,20,000 with free welcome drinks, and captured the 25% advance, 3-day hold, cancellation terms and confirmation steps in order (pay advance by UPI, sign agreement). It ended as COMPLETED.
- **`test_demo.py` passes on both Pythons.** New checks:
  - unverified vendors are called first
  - the target and ceiling are passed to the agent
  - the negotiation summary line and the total saved
  - the stored opening price, notes and target
  - the prompt contains no-fake-quotes and no-commitment rules

### NOT verified
- Negotiation over a real Telegram call.

## 2026-12-19: rehearsal mode and demo video

**What changed.**
- **`rehearsal_call.py` (`VOICE_PROVIDER=rehearsal`):** the real Gemini Live agent negotiates with a second Gemini Live voice ("Charon") playing the vendor. No phone is dialed.
  - The vendor is given a persona built from the plan: an opening price, a floor it won't go below, gradual concessions, an advance, a hold period, cancellation terms and confirmation steps.
  - Audio passes both ways in real time in 20 ms frames, with silence between turns.
  - The chat and plan panel label every call as a rehearsal.
- **Transcript fixes:** back-to-back agent turns are joined with a space, and the agent is told not to repeat questions or speak after saying goodbye.
- **`demo/record_demo.py`:**
  - starts a rehearsal server on a separate temporary state and database
  - drives `/book` in headless Chromium (Playwright, 1440×900) with step captions
  - cuts the recording with ffmpeg (imageio-ffmpeg): planning at 4×, calls at 6×, everything else at 1×
  - writes `docs/demo.mp4`

### Verified
- **One AI-vs-AI rehearsal call outside the browser (142 s):** the vendor opened at ₹2,29,000 and the agent negotiated it to ₹2,20,000. The advance, hold period, cancellation terms, ordered confirmation steps and written-quote promise were all captured. Outcome: COMPLETED.
- **Recorded demo, 2 min 22 s:**
  - **Plan from one message:** Whitefield wedding reception, 300 guests, ₹8 lakh budget, with three vendor types (catering, decor, DJ), each with a live vendor and a grounded estimate.
  - **Three rehearsal negotiations:**
    - MS Caterer: ₹1,72,000 → ₹1,68,000
    - Bloom Lane Events: ₹1,04,000 → ₹92,000, plus a free entrance flower arch
    - Event Wave: ₹36,000 → ₹34,000
  - **Summary:** ₹2,94,000 total against the ₹8 lakh budget, ₹18,000 below the opening prices.
  - I checked frames from the start, middle and end of the video.
- **Two recorder bugs fixed on the way:** the page-state check used `window.S`, and the caption overlay blocked a click.
- **`test_demo.py`** has a persona check: opening ₹2,29,000, floor ₹2,02,000.

### Known quirk
- For the caterer, the agent recorded the ₹4,000 price drop as a "concession" as well, so the saving appears twice in that line.
