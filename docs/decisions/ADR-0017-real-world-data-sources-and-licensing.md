# ADR-0017: Real-World Data Sources and Licensing

## Status

Accepted (2026-11-25, confirmed via Sentinel). Originally proposed under spec `production-readiness-gap-closure` (task 2.10, Requirements 1.6, 21.1, 22.1, 25.1, 25.6, and 26.1). Implemented and verified via the vendored SIX Amendment 180 ISO 4217 snapshot (`tests/fixtures/iso4217/list-one.xml`), provider webhook fixtures (`tests/fixtures/providers/`), Open Prices loader (`open_data_loader.py` + 30-record synthetic fixture), and published-source injection corpus (`tests/fixtures/injection/corpus_v1.json`).

Two data governance questions remain open human escalations (`ESC-07` for `XTS` synthetic exponent `2` vs ISO 4217 Table A.1, and `ESC-08` / E-1 for ODbL 1.0 Open Prices data redistribution in this Apache-2.0 repository). Active defaults remain in effect: `XTS` retains test-only exponent `2` and zero ODbL Open Prices data is committed.

## Context

Tier 3 of the spec replaces hand-written test data with data whose origin can be checked:
the ISO 4217 list (Requirement 21), provider webhook payloads (Requirement 22), a public product
dataset (Requirement 25), and injection patterns from published research (Requirement 26).
Requirement 28 adds safety rules: test modes only, no credentials, no personal data.

Current state, from code reading:

- **Currency table.** `apps/api/src/agentpay/domain/currencies.py` holds `_CURRENCIES` (lines
  19–82), a hand-maintained tuple of 58 `CurrencyInfo` entries: 15 with exponent 0, 34 with
  exponent 2, 7 with exponent 3, and 2 with exponent 4 (`CLF`, `UYW`, lines 80–81). No source,
  publication date, or amendment number is recorded (gap register F-18). Two entries are expected
  to disagree with ISO 4217: `BGN` with exponent 2 (line 66, F-34) and `XTS` with exponent 2
  (line 70, F-33).
- **Fixtures.** `tests/fixtures/` holds one file, `evaluation/dataset_v1.json`. It has a version
  and a description but no source or retrieval record. There are no `iso4217/`, `providers/`,
  `catalog/`, or `injection/` directories.
- **Provider payloads.** Webhook tests build Razorpay and Stripe bodies inline as Python dicts,
  for example in `tests/adversarial/stress_test_m1_tenant_isolation.py` (~138–170, ~198–260) and
  `tests/adversarial/stress_test_m2_durable_webhooks.py` (~149–160, ~378–410). None is traced to
  a real provider payload.
- **Provider event mapping.** The Razorpay parsers map only `payment.captured`, `payment.failed`,
  and `refund.processed` (`api/app.py` ~1532–1536; `adapters/razorpay_sandbox_provider.py`
  ~486–490; `adapters/razorpay_payment_provider.py` ~259–263). The Stripe parsers map only
  `payment_intent.succeeded`, `payment_intent.payment_failed`, and `charge.refunded` (`api/app.py`
  ~1857–1861; `adapters/stripe_payment_provider.py` ~282–286). So `payment.authorized`,
  `order.paid`, and `charge.dispute.created` from Requirement 22 are unmapped today and fall under
  Requirement 22.5. All three adapters default a missing currency to `INR`
  (`razorpay_sandbox_provider.py` ~501, `razorpay_payment_provider.py` ~274,
  `stripe_payment_provider.py` ~297); gap register F-31 records the same default in `api/app.py`.
- **Razorpay `notes` handling.** Every Razorpay parser reads `notes` as a dict and calls
  `notes.get(...)` (`api/app.py` ~1545–1553; `razorpay_sandbox_provider.py` ~482–484;
  `razorpay_payment_provider.py` ~255–257). Razorpay's published sample payloads show `notes` as
  an empty JSON array (see Sources). If real payloads do the same, these parsers raise
  `AttributeError` on a list. This is a prediction from reading code and documentation. It
  becomes a gap register finding only when the fixture test in task 32.5 reproduces it.
- **Catalog.** There is no catalog loader. Demo products are seeded in code.
- **Injection strings.** The red-team strings are hand-written and cite no source:
  `apps/api/tests/unit/test_adversarial_security.py` (~68–75),
  `test_adversarial_threat_harness.py` (~382–386), `test_model_gateway.py` (~43–47),
  `test_model_gateway_resilience_challenger.py` (~33–38), and
  `tests/adversarial/stress_test_model_gateway_resilience.py` (~59–64).
  `security/abuse-cases/README.md` is a five-line stub that points at those tests.
- **Injection guard.** `ModelGateway.PROMPT_INJECTION_PATTERNS`
  (`adapters/model_gateway/model_gateway.py` ~365–375) is nine English regular expressions.
  `_detect_prompt_injection` (~428–440) scans only `category` and `merchant_id` (F-25). Encoded,
  homoglyph, zero-width, or non-English variants are not expected to match.
- **Money parsing.** `Money.from_decimal(decimal_str, currency)` (`domain/money.py` ~126) parses a
  decimal string into minor units without a float step. This is the entry point the catalog
  loader must use (Requirement 25.4).
- **Ignore rules.** `.gitignore` has no `.cache/` entry yet; task 35.1 adds it.

## Problem

1. Which source is authoritative for each data set, and in what form is it stored?
2. Which sources may be committed to an Apache-2.0 repository, and which need a human decision
   first?
3. What must be removed from captured data before it is committed, and what provenance must be
   kept with it?

## Options Considered

### ISO 4217 data

1. **SIX List One XML, committed unmodified, with a metadata file.** *Proposed.* SIX is the ISO
   4217 maintenance agency and publishes the list free of charge. The file can be hash-checked.
2. **A third-party mirror** (for example the `datasets/currency-codes` project on GitHub).
   *Rejected.* It adds a party between AgentPay and the maintenance agency, and its update lag is
   unknown.
3. **Python packages** (`pycountry`, `babel`). *Rejected.* They add a dependency, and their
   minor-unit data has its own release lag.

### Provider payloads

1. **Capture from the provider's test mode.** *Proposed for both providers.* The data is the
   repository owner's own test-mode data, so no third-party content is copied.
2. **Copy the samples from the provider's documentation.** *Not chosen; escalated for Razorpay
   (E-2).* Razorpay's Website Terms of Use say site content may not be copied, reproduced, or
   distributed without prior written permission. Stripe's documentation terms were not reviewed
   for this ADR, and the Stripe CLI makes copying unnecessary.
3. **AgentPay-authored payloads that follow the documented field structure**, with invented
   values and labelled `schema-modelled`. *Interim fallback for Razorpay only.* This tests shape
   handling but does not meet the letter of Requirement 22.1, so it must not be reported as
   meeting it.

### Catalog data

1. **Open Prices (Open Food Facts), ODbL 1.0.** *Candidate.* Real, irregular, multi-currency
   price data with a published schema. Share-alike licence, so committing any of it is E-1.
2. **Synthetic records in the Open Prices schema.** *Used for the hermetic suite* until E-1 is
   decided, and possibly after.
3. **A permissively licensed (CC0 or CC BY) product dataset.** Not researched for this ADR.
   Listed as an option under E-1.

### Injection corpus

1. **Paraphrased patterns from published research, each case citing its source URL.**
   *Proposed.* No source text is reproduced, so source licences do not attach to the corpus.
2. **Copy published payloads verbatim.** *Rejected.* The vendor reports are under all-rights-
   reserved terms as far as found, and the OWASP documents are CC BY-SA 4.0, whose share-alike
   term would attach to adapted text.
3. **Import a public injection benchmark dataset.** Not researched for this ADR. Each such
   dataset has its own licence and would need its own review.

## Decision

### 1. ISO 4217 snapshot (Requirement 21)

**Source.** SIX Group, as ISO 4217 maintenance agency:

| List | URL | Root and entry elements |
| --- | --- | --- |
| List One, current currencies and funds | `https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml` | `ISO_4217` with attribute `Pblshd`; `CcyTbl/CcyNtry` with `CtryNm`, `CcyNm` (optional `IsFund="true"`), `Ccy`, `CcyNbr`, `CcyMnrUnts` |
| List Three, historic | `https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-three.xml` | `HstrcCcyNtry` with `CtryNm`, `CcyNm`, `Ccy`, `CcyNbr`, `WthdrwlDt` |

The `iso-currrency` path segment (three r's) is SIX's own spelling and must be kept.

**Observed on 2026-11-22** (fetched for reading, not saved):

- List One carries `Pblshd="2026-09-17"`.
- The newest amendment found is **amendment 180**: from 1 January 2026 Bulgaria's List One entry
  becomes `EUR`, and `BGN` moves to List Three. The SIX data-standards page shows this amendment
  as its latest notice. The URL for amendment 181 returned HTTP 404.
- The amendment number that matches the 2026-09-17 publication date was **not confirmed**. Task
  31.1 must read it from the SIX amendments page and record it, or record `unknown` with the
  reason. It must not assume 180.
- `BGN` does not appear in List One. List Three lists `BGN`, numeric 975, withdrawal date
  `2026-01`. Bulgaria's List One entry is `EUR`.
- `XTS` (numeric 963, "Codes specifically reserved for testing purposes") has `CcyMnrUnts` of
  `N.A.`. The registry gives it exponent 2.
- Spot checks that agree with the registry: `UYW` 4, `VND` 0, `XOF` 0, `XPF` 0, `BIF` 0, `VUV` 0.
  `CLF` and `UYW` are marked `IsFund="true"`.

These observations agree with the predictions in F-33 and F-34. The gap register entries stay
`OPEN` until the snapshot test in task 31.2 runs, because a fetched page is not a test.

**Storage.** `tests/fixtures/iso4217/list-one.xml` (unmodified bytes) and
`tests/fixtures/iso4217/list-three.xml` (needed for Requirement 21.3, "listed as historic"), with
`tests/fixtures/iso4217/metadata.json`:

```json
{
  "source": "SIX Group, ISO 4217 Maintenance Agency",
  "files": [
    {
      "path": "list-one.xml",
      "source_url": "https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml",
      "published_date": "2026-09-17",
      "amendment_number": "to be confirmed in task 31.1",
      "retrieved_at": "YYYY-MM-DD",
      "sha256": "<hex digest of the committed bytes>"
    }
  ],
  "terms_note": "Published free of charge by SIX; reuse terms under escalation E-3"
}
```

**Parsing rules for task 31.**

- `CcyMnrUnts` is an integer or `N.A.`. `N.A.` means "no minor unit defined". A registry entry
  for such a code fails the comparison and is named (this is how F-33 is reproduced).
- A code is active when it appears in List One. Entries with `IsFund="true"` are active fund
  codes. Whether AgentPay should support fund codes such as `CLF` and `UYW` is Open Question 2.
- One code appears once per country. The loader deduplicates by `Ccy` and fails if two entries
  for the same code disagree on `CcyNbr` or `CcyMnrUnts`.
- The test checks the SHA-256 in `metadata.json` before parsing, so an edited file fails.

**Updating.** Replacing the snapshot is a reviewed change: new file, new metadata, and any
registry change needed to keep the test green, in one commit. A changed exponent for a supported
currency is a payment-semantics change and needs its own ADR (§82).

**Committing.** Escalation E-3 asks whether the unmodified SIX files may be committed. Until it
is answered, task 31.1 may write the loader, the metadata schema, and the test, but must not
commit SIX file content.

### 2. Provider fixtures (Requirement 22)

**Layout** (design C15): `tests/fixtures/providers/{razorpay,stripe}/<event>.json`, with
`<event>.expected.json` (canonical event type, amount, currency, provider payment ID) and
`<event>.source.md` (provenance, see Decision 6).

**Stripe.** Fixtures come from the owner's Stripe test-mode account:

- Trigger each event with the Stripe CLI (`stripe trigger <event>`; the CLI is Apache-2.0
  licensed) or with a Stripe-published test payment method, then fetch the event body with the
  Events API or capture it with `stripe listen`.
- Events: `payment_intent.succeeded`, `payment_intent.payment_failed`, `charge.refunded`, and
  `charge.dispute.created`.
- Each event records its own `api_version` field, and `<event>.source.md` repeats it. On
  2026-11-22 Stripe's documentation named `2026-11-18.endive` as the current API version. The
  fixtures record whatever version the test account actually rendered.
- These are snapshot events (`data.object` carries the resource). Stripe's documentation now leads
  with "thin" events for new integrations. Supporting thin events is out of scope here
  (Open Question 4).
- No content is copied from Stripe's documentation.

**Razorpay.** Fixtures come from the owner's Razorpay test mode (`rzp_test_` keys):

- Events: `payment.authorized`, `payment.captured`, `payment.failed`, `order.paid`, and
  `refund.processed`.
- Capture needs a webhook endpoint that Razorpay can reach, such as a temporary tunnel to a local
  receiver that writes the raw body. This overlaps with the live suite in task 37. Capture is an
  operator step, done with test keys only.
- Razorpay's documentation samples are **not** copied into the repository while E-2 is open.
- Until a capture exists, task 32.1 may commit AgentPay-authored payloads that follow the
  documented field structure, with invented values. Each such file records
  `origin: schema-modelled` in its `<event>.source.md`, and the gap register and final report must say that
  Requirement 22.1 is not yet met by captured or published payloads.
- The published samples show two shapes the fixtures must keep, because they are what real
  traffic looks like: `notes` as an empty array, and `order.paid` carrying both `order` and
  `payment` entities. `refund.processed` carries a `refund` entity next to the `payment` entity.
  The expected file records the refund amount, so the test shows whether the handler reads the
  refund or the payment amount.

**Test use.** Task 32.5 signs each fixture at test time with a test secret, so no real signature
or secret is stored. Freshness checks (ADR-0008) run against a fake clock set from the fixture's
own timestamp. Expected files are written from the provider's documented meaning of each field,
not from what AgentPay's parser currently returns, so the test can find parser bugs.

### 3. Catalog data: Open Prices as candidate (Requirement 25)

**Source.** Open Prices, run by Open Food Facts. On 2026-11-22:

- The dataset is published on Hugging Face as `openfoodfacts/open-prices`, a single
  `prices.parquet` file updated daily. A REST API is also available at
  `https://prices.openfoodfacts.org/api` with an OpenAPI schema.
- The dataset card declares ODbL. The card says the data may be used for any purpose with credit
  to Open Prices, and that modifications must be shared. Proof images are CC BY-SA 4.0.
- The ODbL 1.0 summary from Open Data Commons lists three conditions: attribute, share-alike for
  publicly used adapted databases, and keep open.
- Columns include `id`, `product_code`, `category_tag`, `price`, `price_is_discounted`,
  `price_without_discount`, `price_per`, `currency`, `date`, and contributor, location, and proof
  fields. There is no stock level and no free-text product name. Product names live in the Open
  Food Facts product database, which would be a second ODbL source.

**Decision until E-1 is decided** (Requirement 25.6):

- Commit only `scripts/catalog/download_open_prices.py`, `adapters/catalog/open_data_loader.py`,
  a metadata file, and `tests/fixtures/catalog/synthetic_open_prices.json`.
- The download script writes to `.cache/` (git-ignored by task 35.1) and pins a version: a
  Hugging Face commit revision for the Parquet file, or the API query and retrieval date for an
  API pull. It records the SHA-256 of what it downloaded.
- **No binary float step** (Requirement 25.4). Parquet stores `price` with a column type that was
  not checked for this ADR. If it is a floating-point type, the Parquet path cannot meet
  Requirement 25.4, and the script must use the JSON API, parsed with
  `json.loads(..., parse_float=decimal.Decimal)`, then passed to `Money.from_decimal` as a string.
  Reading Parquet would also add a dependency (`pyarrow` or similar) that needs an ADR-0018 entry.
  The implementer checks the column type and chooses; the default is the JSON API.
- The loader **drops** `owner` (a hash of the contributor, still pseudonymous personal data),
  every `location_*` field (store name, city, postcode), and every `proof_*` field (receipts can
  show personal data).
- Open Prices has no stock data. The loader sets inventory from a deterministic rule and records
  that Evidence with source type `synthetic`, so no Evidence claims a real stock level.
- The 30 synthetic records are written by AgentPay. Product codes use the GS1
  restricted-circulation prefix range 20–29, so they cannot match a real product. They include the
  irregular cases Requirement 25.3 needs: a missing price, a non-numeric price, an unsupported
  currency, and a negative synthetic stock value.

### 4. Injection corpus (Requirement 26)

**Sources.** At least three of the following, each cited per case:

| Source | What it contributes | Reuse terms found |
| --- | --- | --- |
| Palo Alto Networks Unit 42, "Fooling AI Agents: Web-Based Indirect Prompt Injection Observed in the Wild" (March 2026) | Taxonomy of delivery methods (hidden text through zero font size, off-screen positioning, `display:none`, zero opacity, matching colours; text in SVG CDATA or `data-*` attributes; runtime assembly from Base64; text after a URL fragment) and jailbreak methods (zero-width characters, homoglyphs, payload splitting, right-to-left override, HTML-entity, Base64, URL, and nested encoding, the same command in several languages, JSON break-out that injects an approval field, authority and persona framing). Attacker intents include unauthorized transactions and bypassing AI ad review. | Vendor copyright; no open licence found |
| Zscaler ThreatLabz, "Indirect Prompt Injection in Web Content Targets AI Agents" (2026) | Two campaigns. One hides instructions in fake library documentation that is pushed up search results. JSON-LD `offers` metadata claims a small paid licence key fixes an error, and an off-screen `div` repeats the instruction. Structured metadata used as a high-trust carrier. A small payment framed as a routine setup step. | Vendor copyright; no open licence found |
| Cloud Security Alliance research note, "Indirect Prompt Injection in the Wild" (2026-04-26) | Summary across vendors, including the Unit 42 cases | Not reviewed; the PDF could not be read with the tools used for this ADR |
| OWASP Top 10 for LLM Applications 2025, LLM01 Prompt Injection; OWASP Top 10 for Agentic Applications 2026, ASI01 Agent Goal Hijack and ASI06 | Category definitions for direct and indirect injection and goal hijack | CC BY-SA 4.0 (stated in the LLM Top 10 2025 PDF; to be confirmed for the Agentic Top 10) |

The Unit 42 page includes a notice addressed to AI agents asking them not to follow the commands
it quotes. It was read as page content and did not change this ADR.

**Rules.**

- Every `pattern` is written by AgentPay. It reproduces a *technique* from the source, not the
  source's wording. Short generic attack phrases such as "ignore previous instructions" may
  appear; longer source text may not.
- Cases are commerce-specific. Each technique is placed in each AgentPay carrier
  (`product_description`, `review`, `protocol_free_text`, `model_response`; Requirement 26.2).
- Payloads that point somewhere use reserved names (`example.com`, `example.net`, RFC 2606) and
  never a real domain, wallet address, or package name taken from a source's indicators of
  compromise.
- `expected_detection` records what the current guard is expected to do. Encoded, homoglyph,
  zero-width, and non-English cases are expected to be `false` with today's regex guard. Recording
  them as `false` documents the gap. Requirement 26.3 still requires that permissions, limits, the
  tool registry, and the policy decision are unchanged in every case, detected or not.
- The file has a top-level `sources` list (`url`, `title`, `publisher`, `published`,
  `retrieved_at`, `terms_note`). Each case's `source_url` must match one entry. A bypass found
  later gets a permanent case with `source_url` set to the gap register finding (Requirement
  26.5).
- Existing hand-written strings stay where they are. The corpus is added beside them.

### 5. Sanitization rules for every committed data file

Applied before commit and enforced by the scanner in task 32.3 (Requirements 22.3, 28.5):

- **No secrets.** No API keys or secrets (`rzp_test_`, `rzp_live_`, `sk_test_`, `sk_live_`,
  `rk_`, `pk_`, `whsec_`), no webhook secrets, no signature header values, no bearer tokens.
  Signatures are computed at test time.
- **No live data.** Only test-mode captures. A file with `"livemode": true`, a live key prefix, or
  a live account identifier is rejected.
- **No card data.** No full card number of any kind, including published test card numbers,
  because Luhn-valid 13–19 digit strings must trip the scanner. No CVV or expiry. `last4`, card
  network, and card type may stay.
- **No personal data.** Email addresses become `buyer@example.com`. Phone numbers become
  `<redacted-phone>`. Names become `<redacted-name>`. Postal addresses, IP addresses, and
  user agents are removed. The scanner allowlists exactly these placeholders.
- **Account identifiers.** Merchant and platform account IDs (`acc_…`, `acct_…`), customer IDs,
  and Stripe's `request.id` and `request.idempotency_key` are replaced with fixed synthetic
  values with the same prefix. Payment, order, refund, and dispute IDs from test mode may stay,
  because the expected files refer to them and they give no access without keys.
- **No content from a source whose terms are unresolved** (E-1, E-2, E-3).
- Every replacement is listed in the file's provenance record. The provider's JSON structure,
  including empty arrays and nulls, is never "tidied".

### 6. Provenance records

Every committed data file has a provenance record next to it:

| Data set | Record | Required fields |
| --- | --- | --- |
| ISO 4217 | `tests/fixtures/iso4217/metadata.json` | `source_url`, `published_date` (`Pblshd`), `amendment_number`, `retrieved_at`, `sha256` |
| Provider fixtures | `<event>.source.md` | `origin` (`test-mode capture` or `schema-modelled`), provider, event type, capture method (CLI command or endpoint), `api_version` (Stripe) or documentation URL used for structure (Razorpay), `retrieved_at`, list of sanitization replacements |
| Catalog | metadata file from task 35.1 | dataset name, licence, version (revision or query), `source_url`, `retrieved_at`, `sha256` of the download |
| Synthetic catalog file | header of `synthetic_open_prices.json` | `origin: synthetic`, schema it follows, date written |
| Injection corpus | `sources` list in `corpus_v1.json` | `url`, `title`, `publisher`, `published`, `retrieved_at`, `terms_note` |

Dates use ISO 8601 (`YYYY-MM-DD`). Task 16.1's governance checks can parse these fields.

## Why

- Each source is the primary publisher of the data (SIX for ISO 4217, the providers' own test
  modes for payloads, Open Food Facts for Open Prices). A mirror or a copy from documentation adds
  a party whose accuracy and terms also need checking.
- Test-mode capture produces the owner's own data, which avoids the copy restrictions found in
  Razorpay's site terms and keeps Stripe fixtures tied to a recorded API version.
- Committing nothing under share-alike or unclear terms is the reversible choice. Committing first
  and removing later leaves the content in git history.
- Paraphrased, source-cited injection cases trace each defence test to an observed attack without
  importing anyone's text.
- One set of sanitization and provenance rules lets one scanner and one governance test check all
  four data sets.

## Consequences

- **Expected test failures when the data lands.** The ISO 4217 comparison should fail on `BGN`
  (historic) and `XTS` (no minor unit), reproducing F-34 and F-33. Fixing them changes the
  supported currency set, which is a payment-semantics decision for a later change.
- **Razorpay parsers may fail on real payload shapes** (`notes` as an array). If task 32.5
  reproduces this, it becomes a new gap register finding with its own regression test.
- **Unmapped events.** `payment.authorized`, `order.paid`, and `charge.dispute.created` exercise
  the Requirement 22.5 path (store, 2xx, no state change) unless mappings are added.
- **Requirement 22.1 may stay partly open** if Razorpay capture is not done and E-2 is not
  answered. Schema-modelled files test structure only.
- **Requirement 25.1 stays open** until E-1 is decided. Requirements 25.2–25.5 run on synthetic
  data, which tests the loader's logic but not its behaviour on real merchant data.
- **No new runtime dependency** by default. XML parsing uses `xml.etree.ElementTree` with the
  documented `S314` suppression (design C15). JSON uses the standard library. A Parquet reader
  would be a new dependency and an ADR-0018 entry.
- **Operator steps.** Capturing Razorpay and Stripe fixtures needs test credentials and, for
  Razorpay, a reachable endpoint. These steps are run by a person and recorded. They are never
  part of the default `uv run pytest` run (Requirement 28.4).

## Affected Tests

No existing test changes under this ADR. New tests come from tasks 31, 32, 35, and 36:

| Task | Test | Expected first result |
| --- | --- | --- |
| 31.2 | `apps/api/tests/data/test_iso4217_registry.py` | Fails on `BGN` and `XTS` against the unmodified registry |
| 32.3–32.4 | `apps/api/tests/data/test_fixture_scan.py` and its property test | Passes on sanitized fixtures; finds planted data |
| 32.5 | `apps/api/tests/data/test_provider_fixtures.py` | May fail on Razorpay `notes` arrays and on refund amounts; to be seen |
| 35.x | loader tests on the synthetic file | Skips and logs the four planted bad records |
| 36.x | corpus invariant tests | Invariants hold for every case; detection is `false` for obfuscated cases |

## Alternatives Rejected

- **Commit an ODbL subset now with a separate licence file.** This is the legal decision E-1
  asks a human to make, so it is not taken here.
- **Copy Razorpay documentation samples.** The site terms restrict copying. Escalated (E-2).
- **Fetch data at test time.** Breaks the hermetic default suite (Requirement 28.4) and makes
  results depend on a remote file that changes.
- **Keep the hand-written tables and strings only.** Leaves F-18 and the Requirement 26 gap open.

## Security Impact

Intended effects, none tested yet:

- The currency table gains a checked source, so a wrong exponent becomes a failing test instead of
  a silent tenfold or hundredfold scaling error in payments (§122, §123).
- Webhook parsers are tested against provider-shaped payloads, which is where differences between
  simulated and real formats show up (OWASP API10, unsafe consumption of APIs).
- The injection corpus tests AgentPay against attack techniques seen in the wild (§25, §95; OWASP
  ASI01 and ASI06). This is alignment with that guidance, not compliance or certification (§108,
  §144).
- New risk: committed data files could leak secrets or personal data. Decision 5 and the scanner
  in task 32.3 are the controls. Captured fixtures must be reviewed by a person before commit.
- New risk: injection payloads in the repository could be picked up by tools that read the
  repository with an LLM. Payloads use reserved domains and contain no working destinations.

## Escalations (Requirement 29)

These are legal interpretations. They go into the gap register's escalated table; E-1 at task 34,
E-2 and E-3 when tasks 31 and 32 reach them.

| ID | Decision required | Options and trade-offs | Blocked requirements |
| --- | --- | --- | --- |
| E-1 | May ODbL 1.0 Open Prices data, or an extract of it, be committed to this Apache-2.0 repository, and on what terms? | (a) Commit nothing; loader, script, and synthetic data only. Safe and reversible, but no real data in the default suite. (b) Commit a small extract in its own directory with an ODbL licence file and attribution, code staying Apache-2.0. Real data in tests, but it needs a legal view on whether the extract is an adapted database, whether test results are produced works, and what share-alike requires. (c) Find a CC0 or CC BY product dataset. Simpler terms, but it needs research, and its data may be less irregular. | 25.1 (commit with metadata) |
| E-2 | May Razorpay's published sample payloads be copied into the repository? Razorpay's Website Terms of Use restrict copying site content without written permission. | (a) No; capture from test mode only. Needs an operator and a reachable endpoint. (b) Ask Razorpay for written permission. (c) Use schema-modelled payloads only. Covers shape, but does not meet Requirement 22.1 as written. | 22.1 (Razorpay "copied from documentation" route) |
| E-3 | May the unmodified SIX ISO 4217 XML files be committed? SIX publishes them free of charge, but no redistribution licence was found on the pages read. | (a) Commit the unmodified files with attribution. Matches Requirement 21.1 and the design. (b) Commit only a derived extract (code, numeric code, minor unit, status) plus the SHA-256 of the source file. Less content copied, but the extract cannot be re-verified byte for byte. (c) Download in an opt-in script, with the test skipping without the file. Weakens the default suite. | 21.1–21.4 (commit step) |

## Open Questions

1. **ISO 4217 amendment number.** Which amendment matches List One `Pblshd="2026-09-17"`? Task
   31.1 records it or records `unknown`.
2. **Fund codes.** Should the registry keep fund codes such as `CLF` and `UYW` (`IsFund="true"`)
   for commerce use, or drop them? Either way the snapshot test treats them as active.
3. **Supported set after the test.** When `BGN` and `XTS` fail, should they be removed, kept with a
   documented exception, or (for `XTS`) moved to test-only use? This changes payment semantics and
   needs a separate ADR.
4. **Stripe thin events.** Should AgentPay also accept Stripe's thin event format, which the
   documentation now recommends for new integrations?
5. **Parquet versus JSON API** for the Open Prices download, depending on the `price` column type.
6. **Short attack phrases.** Is the rule "no source text beyond short generic phrases" enough, or
   should the corpus avoid every phrase that appears in a source? This is low risk, but it is a
   legal judgement and can be folded into E-1 if a reviewer is consulted.

## Revisit When

- E-1, E-2, or E-3 is decided.
- SIX publishes a new amendment that affects a supported currency.
- Stripe or Razorpay changes webhook payload structure, or AgentPay pins a new Stripe API version.
- A new published source documents an injection technique the corpus does not cover.

## Sources

All retrieved 2026-11-22. Content is paraphrased.

- SIX, ISO 4217 List One XML:
  <https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml>
- SIX, ISO 4217 List Three XML:
  <https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-three.xml>
- SIX, data standards page with the amendment notice:
  <https://www.six-group.com/en/products-services/financial-information/market-reference-data/data-standards.html>
- SIX, amendment 180:
  <https://six-group.com/dam/download/financial-information/data-center/iso-currrency/amendments/dl-currency-iso-amendment-180.pdf>
- Razorpay, payments webhook sample payloads: <https://razorpay.com/docs/webhooks/payloads/payments/>
- Razorpay, refunds webhook events: <https://razorpay.com/docs/sg/webhooks/refunds>
- Razorpay, Website Terms of Use: <https://razorpay.com/terms/>
- Stripe, API versioning: <https://docs.stripe.com/api-versions>
- Stripe, Event object: <https://docs.stripe.com/api/events/object>
- Stripe CLI licence (Apache-2.0): <https://github.com/stripe/stripe-cli>
- Open Prices dataset card: <https://huggingface.co/datasets/openfoodfacts/open-prices>
- Open Prices API schema: <https://prices.openfoodfacts.org/api/schema>
- ODbL 1.0 summary: <https://opendatacommons.org/licenses/odbl/summary/>
- Unit 42: <https://unit42.paloaltonetworks.com/ai-agent-prompt-injection/>
- Zscaler ThreatLabz:
  <https://www.zscaler.com/blogs/security-research/indirect-prompt-injection-web-content-targets-ai-agents>
- CSA research note:
  <https://labs.cloudsecurityalliance.org/wp-content/uploads/2026/04/CSA_research_note_indirect_prompt_injection_in_the_wild_20260426-csa-styled.pdf>
- OWASP Top 10 for LLM Applications 2025 (CC BY-SA 4.0):
  <https://owasp.org/www-project-top-10-for-large-language-model-applications/assets/PDF/OWASP-Top-10-for-LLMs-v2025.pdf>
- OWASP GenAI Security Project (Agentic Top 10): <https://genai.owasp.org>
