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

## Live Telegram test calls

The assistant rings an approved, consenting test number on Telegram and speaks the caterer verification script. The organizer answers the call and plays the caterer, then types the answers into the screen. Nothing is recorded, and only the assistant's speech is streamed. A call that is unanswered, declined or busy for 45 seconds is saved as `NOT_REACHED`.

Telegram can't call an account from itself, so the assistant needs its own **separate caller account**.

One-time setup:

1. **Pick the caller account.** It must be a different Telegram account from the one that receives the calls. Set `TELEGRAM_CALLER_PHONE` to its number so the server refuses to run as any other account. Sign in with it at https://my.telegram.org → API development tools, and copy its `api_id` and `api_hash`.
2. **Install the call packages** (Python 3.11; Homebrew's 3.14 has a broken `ensurepip`):
   ```bash
   uv venv .venv-telegram -p /usr/local/bin/python3.11
   uv pip install -p .venv-telegram/bin/python -r requirements-telegram.txt
   ```
3. **Log the caller account in.** Optionally store the keys in the macOS keychain (`security add-generic-password -a eventops -s eventops-telegram-api-id -w <id>`, and the same with `eventops-telegram-api-hash`). Then either run `telegram_call.py send-code +91...` followed by `telegram_call.py sign-in <CODE>`, or use the interactive login below. Either way, type the code and 2FA password yourself:
   ```bash
   TELEGRAM_API_ID=... TELEGRAM_API_HASH=... .venv-telegram/bin/python telegram_call.py login
   ```
   The session is saved to `data/telegram_caller.session`, which is gitignored.
4. **Approve the test number.** List it in `data/test_numbers.json` (gitignored) with `"approved": true, "consent": true`.
5. **Start the server in live mode:**
   ```bash
   LIVE_DIALING=1 VOICE_PROVIDER=telegram TELEGRAM_API_ID=... TELEGRAM_API_HASH=... \
     .venv-telegram/bin/python server.py --port 8000
   ```

To make a call, open **Run Test Call** and choose **Live Telegram test call**. Enter the approved number, tick "I am starting this call myself", then click **Run test call**.

- Answer the call on your phone.
- Click **Speak** beside each question, type what the "caterer" says, then click **Save answers & hang up**.
- If the call goes wrong, use **Vendor declined** or **Dropped / no answer** instead.

The caterer verification script covers:

- an automated-assistant introduction, a note that the call is not recorded, and a consent check
- the business name and FSSAI license number
- availability on the event date and the guest count
- dietary coverage, including whether Jain food is prepared separately
- the all-in price, and whether it includes GST and service charges
- what the price includes
- a request for a written quote and how long it stays valid

See `BUILD_LOG.md` for what was actually verified.
