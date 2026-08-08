# Minimize

**What does this app actually do with your data — and does its own paperwork agree with itself?**

Minimize scrapes the Google Play Store for Indian Android apps and reports *specific, evidenced privacy concerns* about them. It pulls three things per app — listing metadata, declared Android permissions, and the Play Store's **Data Safety** disclosures — stores each scrape as an immutable snapshot, and runs a rule engine over the result.

The output is deliberately **not a privacy score**. "68/100" tells a user nothing actionable and can't be argued with. Instead every rule emits a **Concern**: a named, categorised, severity-ranked statement about one specific thing an app does, carrying the scraped rows that triggered it. Every line of output traces back to exactly one rule and the evidence that fired it.

---

## Why it finds things a single source can't

Permissions and Data Safety are two independent accounts of the same app, written by the same developer for different audiences. Minimize reads both and looks at where they disagree.

An app that requests `Contacts` access but discloses nothing under Contacts in its Data Safety section isn't proof of misuse — the permission may be unused, or the disclosure merely incomplete. But it's the one signal neither scraper produces alone, and it marks exactly where the two stories don't line up.

Three other design choices shape the rules:

- **Sharing outweighs collecting.** An app holding your phone number is ordinary; an app handing it to third parties is the part you can't undo. Every sharing rule outranks its collection counterpart.
- **Concerns compound.** "Shares your data" and "won't let you delete it" are each bad. Together they mean an *irreversible* disclosure — worse than the sum, and a few rules fire only on that combination.
- **Purpose separates a finding from a non-finding.** "Shares your precise location" and "shares your precise location *so it can be advertised against*" are different claims, and only the second is hard to defend as necessary. Each disclosure carries the purposes the developer declared for it, so a rule can require advertising to be named before it fires.

---

## Current state

Working end to end. The full 50-app seed corpus has been scraped and assessed, including per-disclosure purpose and optionality.

| | |
|---|---|
| Apps in corpus | 50 |
| Snapshots stored | 153 |
| Permission rows | 4,290 |
| Data-safety rows | 2,927 across all snapshots; 967 in the current one |
| — shared with third parties | 198 |
| — with purpose + optionality resolved | 967 / 967 |
| — with advertising named as a purpose | 335 |
| Rules implemented | 26, across 6 concern categories |
| Tests | 150, no network required |
| Triage model | ROC-AUC 0.79 ± 0.14 (see [The triage model](#the-triage-model)) |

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
python -m scraper.run_scraper --debug-screenshot     # save each Data Safety page as a PNG
```

A full 50-app run takes roughly 5–6 minutes at the default 2s delay.

### Assess

```bash
python -m engine.rules                       # ranked overview of the whole corpus
python -m engine.rules --top 10              # full detail for the worst 10 apps
python -m engine.rules --app com.tinder      # full detail for one app
python -m engine.rules --category "Third-party sharing"
python -m engine.rules --country in          # one store region, with its own peer baselines
python -m engine.rules --html report.html    # standalone HTML report
```

### Inspect the database

```bash
python -m scraper.storage                    # row counts + per-app snapshot summary
```

### Corpus statistics

```bash
python -m engine.aggregate                   # all sections
python -m engine.aggregate --top 15 --json   # machine-readable
```

Descriptive statistics over all 50 apps at once — what gets shared most, what advertising reaches, which data is never optional, and which rules fire so often they separate nothing.

### Export the dataset

```bash
python -m engine.export --json dataset.json
python -m engine.export --csv-dir dataset/   # apps.csv, disclosures.csv, concerns.csv
python -m engine.export --json - | jq '.apps[0]'
```

Three tables at three grains: one row per app, one per disclosure, one per concern. Flattening them into one would either duplicate every app row per disclosure or bury the disclosures in a JSON blob inside a CSV cell.

### Test

```bash
pip install pytest
python -m pytest                             # 150 tests, no network, ~55s
```

The parser fixtures are real text captured from live Play Store pages rather than invented, because the parsers exist to survive Google's actual formatting — a fixture written from memory only proves the parser agrees with its author.

### Migrate an existing database

If you have a `data/minimize.db` created before `is_optional` became tri-state:

```bash
python -m scripts.migrate_purpose_tristate --dry-run   # report
python -m scripts.migrate_purpose_tristate             # apply
```

Idempotent, and safe to skip entirely on a fresh database.

---

## Sample output

```
app                          crit high  med  low  rank pts
------------------------------------------------------------
Healthify: AI Diet & Fitnes     4    5    7    0        66
Myntra - Fashion Shopping A     2    5    8    0        52
Amazon India Shop, Pay, min     1    6    8    0        48
Rapido: Bike-Taxi, Auto & C     2    4    6    0        44
Swiggy: Food Instamart Dine     2    4    6    0        44
...
MX Player: Video Player & O     0    0    2    0         4
```

`rank pts` is a super-linear weight (critical 8, high 4, medium 2, low 1) used **only** to order apps against each other. It is not a score and not on a 0–100 scale — one critical concern should outrank a pile of minor ones, because "shares your precise location" isn't offset by good hygiene elsewhere.

Drilling into a single app gives the full picture:

```
python -m engine.rules --app com.healthifyme.basic
```

...which groups concerns by category (sharing → security → sensitive collection → undisclosed access → transparency → permission footprint), each with its severity, a one-sentence explanation a non-technical user can read, and the scraped rows that triggered it.

Purpose is what makes some of those concerns statable at all:

```
[CRITICAL] Shares sensitive data with third parties for advertising
           Discloses Approximate location, Precise location to other companies
           with advertising or marketing named as a purpose. This is not data
           the app needs to function -- it is the product being sold.
           evidence: Approximate location, Precise location
```

That row traces back to a single scraped value — `Advertising or marketing | Personalization` on Myntra's shared `Precise location` entry. Without purpose the same app is only "shares your precise location", which a shopping app can plausibly defend as delivery logistics.

`--html` renders the same assessments as a single self-contained file, with no CDN, no external CSS and no scripts, so it opens from disk and survives being emailed.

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
  report.py               Standalone HTML report
  aggregate.py            Corpus-wide statistics
  export.py               JSON / CSV dataset export

ml/
  features.py             Cheap-pass features (no sklearn import)
  model.py                Triage model — CV, training, prediction

scripts/
  migrate_purpose_tristate.py   One-off schema migration

tests/                    pytest suite — pure functions, no network
.github/workflows/ci.yml  tests on 3.12/3.13, ML job, CLI smoke tests

data/
  seed_apps.csv           50-app Indian seed corpus
  minimize.db             SQLite database (gitignored — rebuild by scraping)
```

`data/minimize.db` is deliberately **not** committed. Every scrape rewrites the file end to end, so versioning it stores a fresh ~850KB binary per commit and turns each change into an unreadable diff. Rebuild it with `python -m scraper.run_scraper`.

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

**Tri-state optionality, for the same reason.** `is_optional` is `Optional[bool]` too. `None` means the purpose panel was never resolved for that row; `False` means the developer marked the data as required. The column originally defaulted to `False`, which read back as "the developer declared this mandatory" for every row nobody had ever looked at — the exact failure the security fields were already shaped to prevent. Rules that depend on it fire only on an explicit `False`, so a gap in the scrape can never manufacture a finding.

**Purposes are joined by `|`, not by commas.** One of Google's seven purposes is literally `Fraud prevention, security, and compliance` — two commas and an "and" inside a single value. Comma-joining would make the stored string impossible to split back without inventing three purposes that don't exist.

**Fail closed.** An app is saved only if both scrapers succeed. A data-safety failure that still wrote a row would be recorded as "this app discloses no data collection" — indistinguishable from a genuinely clean app. Use `--allow-partial` to override deliberately.

Additionally, the Data Safety parser never anchors on CSS classes — Google's class names there are auto-generated build hashes that change on every frontend deploy. It anchors on the page's stable, human-readable text and structure, and raises loudly if the category labels stop matching (which would otherwise fail silently across every app at once). Purpose panels are located via `aria-controls` → element id, which is semantic ARIA rather than a build hash and so falls under the same reasoning.

### How purposes are read without clicking

Each category row on the Data Safety page has an `expand_more` accordion holding its per-data-type purposes. The obvious implementation clicks all ~17 of them per app; the actual implementation clicks none, because the panels turn out to be **fully populated in the DOM while still collapsed** (verified 17/17 on Amazon). That removes click timeouts, detached-node races and roughly a second per app.

A collapsed panel's text arrives with newlines stripped and an expanded one keeps them, so the parser strips newlines first and both forms take one code path. The resulting run of text is unpunctuated:

```
Data collected and for what purposeinfoPrecise location · OptionalApp functionality, Analytics
```

It can still be split reliably because Google's purpose vocabulary is a **closed set of seven**: the parser scans for known purpose names rather than splitting on delimiters, which is also what keeps `Fraud prevention, security, and compliance` intact.

---

## Concern categories

| Category | What it covers |
|---|---|
| Third-party sharing | Data disclosed to other companies — special-category data, precise location, messages, health, financial, contacts, photos, identity bundles, ad IDs, sharing breadth, and **sensitive data shared with advertising named as a purpose** |
| Security practices | No encryption in transit, no deletion path, and the compounding "shares your data *and* won't delete it" |
| Sensitive data collection | Held but not shared: special category, messages, precise location, contacts, browsing history, **data used for advertising**, and **sensitive data with no opt-out** |
| Undisclosed access | Holds a permission but discloses nothing in the matching Data Safety category |
| Transparency | Claims to collect no data while requesting sensitive permissions |
| Permission footprint | Peer-relative — compared against the median for the same store genre *and region*, so a maps app needing location isn't a finding |

Peer comparison requires at least 3 apps in a genre before it means anything. Baselines are keyed by `(country, genre)`: the same app ships different permission sets per region, so a pooled median would measure a US app against Indian peers and report the difference as a fact about the app. When a group is too thin the comparison widens — genre+region → region → whole corpus — and the output always names how far it had to go, so a reader can discount a finding that rests on a thin baseline.

---

## The triage model

Scraping an app has two halves with very different costs:

| | | |
|---|---|---|
| **cheap** | metadata + permissions | `google-play-scraper`, ~1s, no browser |
| **costly** | Data Safety disclosures | Playwright, ~6s, a Chromium process |

Only the costly half can raise a CRITICAL concern. So: **from the cheap half alone, can we predict whether the costly half will find anything?** If it can, a 5,000-app scrape stops being a nine-hour job and becomes a cheap pass plus a browser budget spent where it matters.

```bash
pip install -r requirements-ml.txt
python -m ml.model evaluate --importance   # cross-validated comparison
python -m ml.model train                   # evaluate, fit, save
python -m ml.model predict com.bigbasket.mobileapp
```

### Why it isn't circular

Features come exclusively from the store listing and the permission manifest. The label comes from the Data Safety page. They're the same two independent accounts the whole project is built on — so the model is doing cross-source prediction, not reading the answer off the question. `ml/features.py` may not touch `data_safety`, `declared_no_collection` or `security_practices`, and a test asserts it: two apps identical on the cheap pass but wildly different on the expensive one must produce byte-identical feature vectors.

### Results, including the one that doesn't work

50 apps is small enough that a single train/test split is close to meaningless — one 10-app fold moves accuracy in 10-point steps. Everything is `RepeatedStratifiedKFold` (5 folds × 10 repeats), reported with standard deviations against a majority-class baseline.

**Target `above_median`** — is the app's rank weight above the corpus median? (24/50 positive)

| model | ROC-AUC | F1 | accuracy |
|---|---|---|---|
| baseline (majority) | 0.50 ± 0.00 | 0.00 | 0.52 |
| logistic regression | 0.62 ± 0.14 | 0.58 | 0.62 |
| decision tree (depth 3) | 0.66 ± 0.15 | 0.54 | 0.61 |
| **random forest** | **0.79 ± 0.14** | **0.68** | **0.71** |

**Target `critical`** — does the app have ≥1 CRITICAL concern? (18/50 positive)

Best AUC **0.63 ± 0.17**, and *no model beat the 64% majority-class accuracy*. The error bar reaches 0.50, so this target is **not distinguishable from chance** at n=50. It's kept in the CLI and reported here rather than quietly dropped — a rare-event target on 50 samples failing is the expected outcome, not a surprise.

The default target is `above_median` for that reason, not because it scored better.

### What the model actually learned

```
genre_commerce               +0.119
genre_media                  +0.116
log_installs                 +0.068
distinct_permission_groups   +0.027
```

Mostly genre and reach. That's a real signal — the aggregate view independently shows Food & Drink and Shopping at a median of 11 shared data types against 0 for Communication — but it means the model is close to a well-calibrated prior over app categories rather than something that reads an individual listing deeply. Useful for **ordering a scrape queue**; not trustworthy for **skipping apps outright**.

The honest summary: the pipeline is ready and the methodology is sound. The corpus is the bottleneck. Ask again at 500 apps.

---

## Known gaps

- **The snapshot history is still unread.** `storage.py` stores every scrape as an immutable snapshot specifically so *"when did this app start collecting precise location?"* is answerable — and nothing asks it. `get_snapshots()` has no caller outside tests. 153 snapshots exist and only the latest 50 are ever used; 20 of the 50 apps already show changed disclosures across their history. This is the largest unclaimed feature in the project.
- **`undisclosed_audio_files` fires on 48/50 apps**, so it separates almost nothing. The Microphone → Audio files mapping in `PERMISSION_TO_CATEGORY` is probably too broad. Surfaced automatically by `engine.aggregate`'s uninformative-rule check.
- **No API or UI.** There is now an HTML report (`--html`), a JSON/CSV export and a statistics CLI, but no server, no endpoint and no interactive filtering.
- **Still one corpus.** Peer baselines are now computed per `(country, genre)` and the fallback is labelled, so a multi-region corpus is handled correctly — but the seed list is still 50 Indian apps, so in practice every baseline is an Indian one. Scraping a second region is a data task, not a code one.
- **Purpose coverage depends on a closed vocabulary.** The panel parser recognises Google's seven published purposes. If Google adds an eighth, affected rows keep `purpose=NULL` rather than guessing, and the scrape prints a per-app `purpose(s) unresolved` warning plus a run-level total — but nothing fails loudly the way a category-label rename does.
- **Snapshot timestamps assume a fine-grained clock.** `snapshots` carries `UNIQUE(package_id, scraped_at)` to reject a re-scrape at the identical instant, and `datetime.now()` only advances every ~15.6ms on Windows. Two saves of the same app inside that window raise `IntegrityError`. Harmless at the default 2s delay; worth knowing before adding parallelism.
- **CI has never run.** The workflow is committed but GitHub Actions won't have executed it until the first push after this change — treat the badge-worthy claim as unverified until it goes green.

---

## A note on scope

Minimize reports what apps **declare** — in their permission manifests and their own Data Safety submissions. It does not inspect network traffic or decompile APKs, so it cannot prove what an app actually does at runtime. What it can do is hold each app's two public accounts of itself side by side and show where they don't agree.