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

See `BUILD_LOG.md` for what was actually verified.
