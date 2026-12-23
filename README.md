# Market Research Agent

A weekly research report: thesis-driven market research plus **research topics** — non-investment subjects you keep an eye on, each getting a terse weekly "what changed" update with sources. You write down what you think the market is mispricing; the agent gives each thesis a short for / against read and a **Names to watch** table of the indexes and stocks that would move if you're right (with live price and one-week change), and closes with a few **research suggestions** — developments in the world you aren't tracking yet, each with a ready-to-paste `theses.md` entry.

It runs weekly and tracks how your conviction in each thesis evolves.

It is a **research agent, not a trading agent** — it never sees your real positions, and it builds no portfolios, sizing, scenarios or trade triggers. Inputs are beliefs about the market; outputs are research notes. Do your own diligence.

## How it works

1. You maintain `theses.md`, a plain Markdown file with one `## Thesis: …` block per belief (and `## Topic: …` blocks for subjects you just want to follow).
2. For each thesis the script makes **one** Claude Code CLI (`claude -p`) call (WebSearch on). It returns a short **For** and **Against** (1–2 bullets each, ≤30 words), the indexes and stocks with upside/downside if the thesis plays out, and a one-line reason per ticker.
3. Tickers the model returns are deduplicated and priced via Alpaca (with yfinance fallback), including a one-week change. Last week's names are also priced *before* the call and given to the model, and a price in the text that disagrees with market data gets a **Price check** warning under the table. Foreign listings show their own currency.
4. A consolidated Markdown report (`# Weekly Research — {date}`) is saved to `reports/{date}_research.md`.

What each report section looks like:

- **At a glance** (first): what changed, what needs a decision, and catalysts due in the next 14 days. It is computed from the rest of the report, with no extra Claude call. A thesis is put up for a decision when its conviction has been 2 or lower for four reports in a row, or when it has no upcoming catalysts. Bumping its `version` restarts that count; theses on `watch` are left alone.
- **Research Updates** (if you follow topics).
- **`## Thesis: …`** per thesis: a one-line `**Conviction 4/5 ↑** — note` directly under the heading (arrow vs last week), then *Since last week* (when there is history), *For*, *Against*, a single **Names to watch** table (`Ticker | Side | Price | 1w | Why`, indexes first), and a closing `**Next catalyst:** YYYY-MM-DD — what`.
- **Research suggestions**: 2–3 developments adjacent to what you track, each labeled *Thesis* (has a market angle) or *Topic* (worth following, no trade), with "why you'd care", "why now" and a fenced, ready-to-paste `theses.md` entry. Past suggestions are fed back so it stops re-pitching ideas you passed on.
- **Catalyst Calendar**: every upcoming catalyst, nearest first.
- **Catalyst resolutions** (last, once any flagged catalyst has come due).

## Week-over-week tracking

Every report also writes a structured **history sidecar** next to it
(`reports/{date}_research.json`) capturing, per thesis: a conviction score (1–5) +
direction, the catalyst dates flagged, structured verdicts on catalysts that came
due, and lifecycle fields (version, inception). It also records the research
suggestions offered. Older sidecars that still carry mock-portfolio fields are read
without complaint; those fields are ignored.

- **Continuity.** When a prior sidecar exists for a thesis, last week's take is threaded
  into the analysis prompt, so the report opens with a **"Since last week"** section —
  what changed, whether the catalysts you flagged actually fired, and whether price
  action confirmed or contradicted the thesis — and the conviction line shows the move
  with an arrow.
- **Catalyst calendar.** Each report closes with a forward-looking timeline aggregating
  every thesis's flagged catalysts — what fires next, when, and for which thesis.
- **Catalyst resolutions.** When a flagged catalyst's date passes, the next analysis pass
  must return a structured verdict (`for | against | mixed | pending`) on what actually
  happened. Verdicts surface as a per-thesis scorecard line and accrue into a closing
  **Catalyst resolutions** table with a hit-rate ("how often do the catalysts I flag
  break my way").
- **Suggestion dedup.** Every research suggestion is recorded in the sidecar and fed
  back into the next suggestions prompt.

Theses are matched across weeks by their normalized title, so **substantially renaming a
thesis resets its history** (it's treated as new) unless you use `id`/`aliases` (below).
This adds no extra Claude calls — the continuity folds into the existing analysis pass.
Ad-hoc runs (`--test`, or `--thesis` filters) read prior history but don't overwrite the
sidecar.

## Setup

```bash
pip install -r requirements.txt
```

The script needs the Claude Code CLI on `PATH` (or installed in a standard Windows location — it auto-discovers).

Optional but recommended for ticker enrichment: copy `.env.example` to `.env` and fill in your Alpaca keys (free paper / read-only keys work):

```
ALPACA_API_KEY     # paper / read-only key
ALPACA_API_SECRET
ALPACA_FEED        # "iex" (default, ~15min delayed, free) or "sip"
```

The script loads `.env` itself, so scheduled Task Scheduler runs see the keys too (they don't inherit shell exports — plain user environment variables also work). Values exported in your shell override the file. Without Alpaca keys the script logs a notice and falls back to yfinance for everything — slower but works; transient yfinance failures are retried with backoff.

### Obsidian delivery (optional)

Set `OBSIDIAN_VAULT_DIR` in `.env` to your vault's absolute path and every saved report is also written to `<vault>/claude reports/market research agent/{date}_research.md` with minimal frontmatter (`date`, `tags: [market-research]`). It's a plain file write — Obsidian indexes disk changes itself, so it works unattended with no plugins or API. Delivery is best-effort: a missing vault (e.g. OneDrive offline) logs a warning and never fails the run; `reports/` remains the canonical copy.

## Writing theses

Copy `theses.example.md` to `theses.md` and edit. Format:

```markdown
# Investment Theses

## Strategy Context
(Optional preamble — your investment style, risk tolerance, what kinds of bets
you're looking for. This is threaded into every prompt as context, so the
suggested tickers stay aligned with how you actually invest.)

## Thesis: Short, declarative title here
Free-form body. State what the market believes, what you believe, and why
the gap exists. A few sentences is plenty.

## Thesis: Next thesis title
...
```

Only `## Thesis:` and `## Topic:` headings are structural. Anything before the first heading of either kind is treated as the strategy preamble.

### Thesis identity (optional)

A heading may be followed by a yaml control block. It is entirely optional —
without one, a thesis is identified by its title, exactly as before.

```yaml
id: iran-energy-shock     # stable identity; history is keyed on this, not the title
aliases: []               # keys this thesis was tracked under before a rename
status: active            # active | watch | retired
version: 1                # bump when you amend the framing
```

The point is to let you **rename or reframe a thesis without losing its track
record**. History (continuity, catalyst resolutions) resolves
through `id` plus `aliases` rather than the title slug, so when you rewrite a
thesis, move its old title slug into `aliases` and every past week folds into the
same timeline instead of starting over.

A trailing `### Amendments` list documents why the framing changed:

```markdown
### Amendments
- 2026-08-31 (v3): Narrowed from "shift to renewables" to the cost pass-through
  into refrigeration and industrial HVAC — renewables didn't respond, the
  adjacency did.
```

**Bumping `version` is what makes a reframe a first-class event.** When the
version is higher than the one in last week's history, the run treats the thesis
as amended and:

- tells the analyst its prior take was written under the old framing, to assess
  the thesis as it now stands rather than relitigating what you dropped, and to
  say what the reframe means for its prior take;
- prints an `⚑ Amended (v1 → v2)` banner under the conviction line, with your
  amendment text, so the change reads as part of the story;
- keeps the inception date running, but stamps `version_started` so the history
  can be read per-framing as well as since inception.

Records written before this schema existed have no version and read as v1, so an
untouched thesis never shows a phantom banner.

Both the control block and the amendments list are stripped from the body before
it reaches the model, so only your actual framing is analyzed.

### Lifecycle: `active`, `watch`, `retired`

`status` decides how much work a thesis gets — so keeping an eye on a played-out
idea, or closing one properly, stops being all-or-nothing.

| status | Claude calls | In the report |
|--------|--------------|---------------|
| `active` | 1 (analysis) | full section |
| `watch` | 1 (status check) | short section with a **Watch** badge |
| `retired` | 0 | not in the report |

**`watch`** is for a thesis whose main mispricing you think is played out but
whose story you still want followed. It gets a short "what changed / does this
still deserve watching" pass, suggests no new tickers, and is explicitly told
that recommending retirement is a useful answer.

**`retired`** costs nothing — no prompt, no prices, no new history. Add
`retired_on` and `retired_note` and the research-suggestions pass is told what
you retired and why, and may only re-propose it by saying what has changed since.
Its past catalyst verdicts stay in the record.

```yaml
id: saas-reacceleration
status: watch
mode: residual
spent: [SNOW, DDOG]       # names whose mispricing you consider closed
```

### Residual mode

`mode: residual` is for the other half of a played-out thesis: you still believe
the mechanism, but you think the obvious trade is done and what's left is
wherever the effect hasn't finished propagating.

It rewrites the analysis pass to hunt second-order and adjacent exposure —
suppliers, customers, input costs, competitors forced to respond, sectors that
inherit the effect late — and to explain, for each name, *why it hasn't moved
yet*. It's told that a short list of genuinely un-re-rated names beats a padded
one, and that "the residual is empty" is an acceptable answer. The rest of the
pass (for / against, tickers, conviction) is unchanged, and the section carries
a **Residual** badge.

`spent` lists names whose re-rating you consider finished. They're named in the
prompt as off-limits, but this stays guidance rather than a filter — the analyst
may have a real reason to raise one again. A reappearance is logged instead:

```
[21:27:47]   Note: SNOW suggested again despite being listed spent — see the Notes for the stated reason.
```

`mode` and `status` are independent. `active` + `residual` is the usual pairing:
still worth a full weekly work-up, just pointed at the residual rather than the
original trade. On a `watch` thesis the mode is moot, since it suggests no names
at all.

## Research topics

Besides investment theses, you can list subjects you simply want to keep an eye on.
They use the same file, with a `## Topic:` heading, and may sit anywhere after the
preamble (interleaved with theses is fine — each block ends at the next heading of
either kind):

````markdown
## Topic: Solid-state battery commercialization

```yaml
id: solid-state-batteries   # optional; stable identity, same semantics as theses
aliases: []
status: active              # active | retired
mode: standard              # standard | listings (see below)
```

What you care about in this subject, what counts as meaningful, sources you trust.
````

- `status: retired` skips the topic entirely (no call, not in the report). `watch`
  has no meaning for a topic and is treated as `active` with a warning.
- Topics are **not** investment-framed: the Strategy Context preamble is not sent,
  and there are no tickers or enrichment.
- **What the report shows.** A `## Research Updates` section at the very top, with
  one block per topic:

  ```
  ### <Topic title>
  #### What changed this week
  - one terse line, ≲25 words, ending in a [source link](https://...)
  #### Sources & detail
  expanded paragraph(s) per bullet, with title / outlet / date / URL
  ```

  If nothing meaningful happened, "What changed this week" is exactly `No real
  updates.` and "Sources & detail" is a single line.
- **How pickiness works.** The prompt searches the 7 days ending on the report date
  and sets a high bar: new peer-reviewed results or notable preprints, regulatory or
  legal decisions, official data releases, major announcements, materially new facts.
  Opinion, rehashes, minor follow-ups, speculation and older items are excluded, and
  zero or one item is the expected outcome. Every URL must come from the model's own
  search. Last week's items are fed back so a story isn't reported twice unless it
  has a genuinely new development.
- **History.** Each topic's items are stored under a separate `"topics"` key in the
  sidecar (`reports/{date}_research.json`), keyed by id; thesis history ignores them.
- **Cost.** One web-enabled Claude call per active topic per week. A failed call
  shows a short "research failed this week" note and (in batch mode) is retried
  like any other unit.
- **Listings mode.** Add `mode: listings` to a topic's yaml block when you are shopping
  rather than following news (e.g. an apartment search). Instead of "what was published
  this week", the call returns things you can follow up on now:
  - *Listings to follow up on*: units currently on the market that fit your criteria,
    however long they have been listed, with price, $/sq ft, monthly costs, a direct
    link, and what still needs asking. `Unverified` means the page couldn't be confirmed
    as live.
  - *New buildings to watch*: developments selling now, launching soon, or planned.

  The shortlist lives in the sidecar and is rechecked weekly, so entries are tagged new,
  price cut/raised, or off the list. A tracked unit that goes unchecked two weeks running
  is dropped. Put your must-haves and any sites worth searching in the topic body.
- `--skip-topics` omits topics; `--thesis "substr"` filters topics by title too.

## Usage

```bash
python thesis_research.py                          # all theses + topics + research suggestions
python thesis_research.py --theses path/to/x.md    # override input file
python thesis_research.py --skip-new-thesis-scan   # skip the closing research-suggestions pass
python thesis_research.py --skip-topics            # theses only, no research topics
python thesis_research.py --thesis "AI infra"      # filter theses and topics by title substring
python thesis_research.py --test                   # print, don't save
python thesis_research.py --no-web                 # disable WebSearch (faster, shallower)
```

A typical run takes 5–15 minutes depending on thesis count and web-search depth.

## Weekend-batch mode (recommended for quota-friendly runs)

Running everything at once does one Claude call per thesis back-to-back, which
spikes the Claude Code subscription's rolling 5-hour quota hard. Weekend-batch
mode spreads the work out: each scheduled run researches **one** thesis and saves
the result. The slot that finishes the **last** unit (the research-suggestions pass always
runs last) assembles the finished report on the spot — so a small book is done the
same evening rather than waiting for Monday. A Monday step remains as a fallback
for batches a weekend slot never managed to complete. Same model, same prompts,
same web research — only the *timing* changes.

```bash
python thesis_research.py --research-next   # research the next pending unit, then exit
python thesis_research.py --assemble        # stitch this week's batch into the report
```

How it works:

- `--research-next` creates a **batch manifest** (`reports/partial/batch_{Monday}.json`)
  on its first run of the weekend, snapshotting `theses.md` so mid-weekend edits
  can't corrupt an in-progress batch. Each subsequent run picks the next pending
  thesis (the research-suggestions pass runs last) and finishes it with one web research
  call. Research topics are units too (one web call each, run after the theses and before the suggestions). A failed call leaves
  the unit pending and a later run retries it from the top. **When that run
  finishes the last unit it assembles the report automatically** — no need to wait
  for Monday. Once the report exists, surplus weekend slots see it and no-op.
- `--assemble` (run automatically by the finishing slot, and again by the Monday
  fallback task) reads the manifest, enriches every ticker in one pass (so all
  prices share one snapshot), writes `reports/{Monday}_research.md`, and archives
  the manifest. Theses that never completed are flagged in the report rather than
  blocking it. If the report is already assembled it's a clean no-op. (A unit file
  written by an older version, with a leftover `portfolio_response`, still assembles; that
  field is ignored.)

### Scheduling it

Run `setup_schedule.ps1` once to register two Windows Task Scheduler tasks:

```powershell
powershell -ExecutionPolicy Bypass -File setup_schedule.ps1
```

| Task | When | Runs |
|------|------|------|
| `ThesisResearch-Weekend` | Every 3h on Sat **and** Sun, 00:00–21:00 (16 slots) | `run_research_next.bat` |
| `ThesisResearch-Assemble` | Mon 07:00 (fallback) | `run_assemble.bat` |

The report normally assembles itself the moment the last weekend slot finishes;
the Monday task only does work if no weekend slot completed the batch (e.g. the
machine was asleep for the finishing slot).

Sixteen weekend slots, 3 hours apart — a full day's worth on **each** of Saturday
and Sunday. Any rolling 5-hour quota window touches at most ~2 units; each makes
one Claude call, so budget ~2 calls per window.
Because the batch auto-assembles once the last unit finishes, every slot after
that no-ops — so the dense schedule costs nothing once the report is out. The
duplicated second day is deliberate: if the machine is off for all of Saturday,
Sunday alone still has 8 slots, enough to research every thesis plus the suggestions
pass. **If your book ever exceeds ~7 units** (theses plus active topics, with the suggestions pass as the 8th — the per-day
slot count), add more triggers to `setup_schedule.ps1` and re-run it (re-running
is safe — it replaces the tasks).

Logs land in `logs/weekend.log` and `logs/assemble.log`. Verify the tasks with
`Get-ScheduledTask -TaskName 'ThesisResearch-*'`.

## Tests

```bash
python -m pytest tests/ -q
```

Covers the parsing and rendering core (ticker extraction, the Names-to-watch table, conviction and next-catalyst lines, suggestion parsing, batch assembly, `.env` loading) with no network or Claude calls.

## Privacy: what's gitignored (and the tripwire)

`theses*.md` (except the example), `reports/`, `logs/`, and `.env*` (except the template) are gitignored — the example theses file is the only thesis content in the repo. Your real beliefs, generated research, and the history sidecars (`reports/*_research.json`) all stay local.

As a backstop against forced adds or renamed copies slipping through, `hooks/pre-commit` blocks any commit that stages those private paths. Enable it once per clone:

```bash
git config core.hooksPath hooks
```
