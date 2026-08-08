# Minimize

**What does this app actually do with your data — and does its own paperwork agree with itself?**

Minimize scrapes the Google Play Store for Indian Android apps and reports *specific, evidenced privacy concerns* about them. It pulls three things per app — listing metadata, declared Android permissions, and the Play Store's **Data Safety** disclosures — stores each scrape as an immutable snapshot, and runs a rule engine over the result.

The output is deliberately **not a privacy score**. "68/100" tells a user nothing actionable and can't be argued with. Instead every rule emits a **Concern**: a named, categorised, severity-ranked statement about one specific thing an app does, carrying the scraped rows that triggered it. Every line of output traces back to exactly one rule and the evidence that fired it.

---

## Why it finds things a single source can't

Permissions and Data Safety are two independent accounts of the same app, written by the same developer for different audiences. Minimize reads both and looks at where they disagree.

An app that requests `Contacts` access but discloses nothing under Contacts in its Data Safety section isn't proof of misuse — the permission may be unused, or the disclosure merely incomplete. But it's the one signal neither scraper produces alone, and it marks exactly where the two stories don't line up.

Two other design choices shape the rules:

- **Sharing outweighs collecting.** An app holding your phone number is ordinary; an app handing it to third parties is the part you can't undo. Every sharing rule outranks its collection counterpart.
- **Concerns compound.** "Shares your data" and "won't let you delete it" are each bad. Together they mean an *irreversible* disclosure — worse than the sum, and a few rules fire only on that combination.

---

## Current state

Working end to end. The full 50-app seed corpus has been scraped and assessed.

| | |
|---|---|
| Apps in corpus | 50 |
| Snapshots stored | 103 |
| Permission rows | 2,895 |
| Data-safety rows | 1,960 (398 shared with third parties) |
| Rules implemented | ~22, across 6 concern categories |

The corpus is the top ~50 apps in the Indian market — messaging, UPI/fintech, quick-commerce, ride-hailing, ed-tech, health, gaming, and government apps (`data/seed_apps.csv`).

---

## Install

Requires Python 3.12+.

```bash
python -m venv venv
venv\Scripts\activate          # Windows
# source venv/bin/activate     # macOS / Linux

pip install -r requirements.txt
playwright install chromium    # required for the Data Safety scraper
```

`playwright install chromium` downloads a browser binary and is a separate step from `pip install` — the Data Safety scraper will not run without it.

---

## Usage

### Scrape

```bash
python -m scraper.run_scraper                        # scrape the full seed corpus
python -m scraper.run_scraper --packages com.tinder  # one or more specific apps
python -m scraper.run_scraper --limit 10 --delay 3   # partial run, politer pacing
python -m scraper.run_scraper --skip-recent 7        # resume: skip apps done in last 7 days
python -m scraper.run_scraper --no-data-safety       # fast metadata-only pass (no browser)
python -m scraper.run_scraper --no-headless          # watch the browser, for debugging
```

A full 50-app run takes roughly 5–6 minutes at the default 2s delay.

### Assess

```bash
python -m engine.rules                       # ranked overview of the whole corpus
python -m engine.rules --top 10              # full detail for the worst 10 apps
python -m engine.rules --app com.tinder      # full detail for one app
python -m engine.rules --category "Third-party sharing"
```

### Inspect the database

```bash
python -m scraper.storage                    # row counts + per-app snapshot summary
```

---

## Sample output

```
app                          crit high  med  low  rank pts
------------------------------------------------------------
Healthify: AI Diet & Fitnes     3    4    6    0        52
Amazon India Shop, Pay, min     1    5    6    0        40
Swiggy: Food Instamart Dine     2    3    5    0        38
Zepto: Groceries in minutes     1    5    5    0        38
...
Netflix                         0    0    2    0         4
```

`rank pts` is a super-linear weight (critical 8, high 4, medium 2, low 1) used **only** to order apps against each other. It is not a score and not on a 0–100 scale — one critical concern should outrank a pile of minor ones, because "shares your precise location" isn't offset by good hygiene elsewhere.

Drilling into a single app gives the full picture:

```
python -m engine.rules --app com.healthifyme.basic
```

...which groups concerns by category (sharing → security → sensitive collection → undisclosed access → transparency → permission footprint), each with its severity, a one-sentence explanation a non-technical user can read, and the scraped rows that triggered it.

---

## Architecture

```
scraper/
  models.py               Pydantic schemas — the contract every other module depends on
  metadata_scraper.py     Listing metadata + permissions (google-play-scraper, retried)
  data_safety_scraper.py  Data Safety page (Playwright + text-anchored parser)
  storage.py              SQLAlchemy persistence — immutable snapshots
  run_scraper.py          Batch orchestrator / CLI

engine/
  concerns.py             Severity, ConcernCategory, Concern, AppAssessment
  rules.py                The rules themselves + assessment CLI

data/
  seed_apps.csv           50-app Indian seed corpus
  minimize.db             SQLite database (default backend)
```

### Storage

Every scrape is an immutable **snapshot**, never an overwrite. That's what makes questions like *"when did this app start collecting precise location?"* answerable, rather than only *"what does it collect right now?"*

```
apps                    one row per package_id — stable identity
  └── snapshots         one row per scrape (title/rating/installs drift, so they're versioned here)
        ├── permissions
        └── data_safety_entries
```

The schema is normalized rather than JSON blobs, so rules and any future feature extraction can filter in SQL. Backend is chosen by the `DATABASE_URL` environment variable and defaults to SQLite at `data/minimize.db`. Postgres is a one-variable change — no code edits:

```bash
set DATABASE_URL=postgresql+psycopg2://user:pass@localhost/minimize
```

### Data quality decisions

Three choices in the pipeline exist specifically to stop bad data entering the dataset silently:

**Empty is not a result.** A Data Safety page that declares "No data collected" and a page that failed to render both produce an empty list — indistinguishable, and quietly poisoning. The parser resolves the collection question explicitly (`declared_no_collection` / `declared_no_sharing` are recorded as facts about what the page *said*) and raises `DataSafetyPageError` when it can't.

**Tri-state security fields.** `encrypted_in_transit` and `can_request_deletion` are `Optional[bool]`. `None` means the developer said nothing, which is *not* the same as declaring "no". Collapsing them into a plain bool would invent reassurance the page never gave.

**Fail closed.** An app is saved only if both scrapers succeed. A data-safety failure that still wrote a row would be recorded as "this app discloses no data collection" — indistinguishable from a genuinely clean app. Use `--allow-partial` to override deliberately.

Additionally, the Data Safety parser never anchors on CSS classes — Google's class names there are auto-generated build hashes that change on every frontend deploy. It anchors on the page's stable, human-readable text and structure, and raises loudly if the category labels stop matching (which would otherwise fail silently across every app at once).

---

## Concern categories

| Category | What it covers |
|---|---|
| Third-party sharing | Data disclosed to other companies — special-category data, precise location, messages, health, financial, contacts, photos, identity bundles, ad IDs, sharing breadth |
| Security practices | No encryption in transit, no deletion path, and the compounding "shares your data *and* won't delete it" |
| Sensitive data collection | Held but not shared: special category, messages, precise location, contacts, browsing history |
| Undisclosed access | Holds a permission but discloses nothing in the matching Data Safety category |
| Transparency | Claims to collect no data while requesting sensitive permissions |
| Permission footprint | Peer-relative — compared against the median for the same store genre, so a maps app needing location isn't a finding |

Peer comparison requires at least 3 apps in a genre before it means anything; below that it falls back to the corpus-wide median and says so in the output.

---

## Known gaps

- **Purpose and optionality aren't captured yet.** `DataSafetyEntry.purpose` (e.g. "App functionality", "Analytics") and `is_optional` exist through the whole stack — schema, database column, rules — but are currently `None` for all 1,960 rows. Those values live behind each row's `expand_more` accordion, which requires clicking every row open. This is the next scrape increment.
- **No presentation layer.** Everything terminates at CLI text output. No report, API, or UI yet.
- **No test suite.** `test.py` at the root is an ad-hoc scratch script for the Data Safety scraper, not a test. The parser's list-splitting logic and the rule functions are pure and trivially testable.
- **`data_safety_debug.png`** is written on every page fetch and overwritten each time — useful when debugging the parser, noise otherwise.
- **Single region.** Everything defaults to the `in` store. Other regions work via `--country`, but the corpus and the peer baselines are Indian.

---

## A note on scope

Minimize reports what apps **declare** — in their permission manifests and their own Data Safety submissions. It does not inspect network traffic or decompile APKs, so it cannot prove what an app actually does at runtime. What it can do is hold each app's two public accounts of itself side by side and show where they don't agree.

just checking to see how the flow works for now!