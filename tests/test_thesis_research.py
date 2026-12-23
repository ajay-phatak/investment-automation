"""Unit tests for the pure / parsing core of thesis_research.py.

No network, no Claude calls: everything here exercises parsing, math, and
rendering with synthetic inputs. Run with:
    python -m pytest tests/ -q
"""

import json
import os

import pytest

import thesis_research as tr


# ── thesis_key ──────────────────────────────────────────────────────────────

def test_thesis_key_normalizes_case_punctuation_and_unicode():
    assert tr.thesis_key("SaaS Re-acceleration — Misplaced AI Fear!") == \
        "saas-re-acceleration-misplaced-ai-fear"
    assert tr.thesis_key("  Spaces   everywhere  ") == "spaces-everywhere"
    assert tr.thesis_key("") == ""
    assert tr.thesis_key(None) == ""


def test_thesis_key_stable_across_cosmetic_edits():
    a = tr.thesis_key("GLP-1 Market Size Is Massively Underpriced")
    b = tr.thesis_key("glp-1 market size is massively underpriced")
    assert a == b


# ── _load_dotenv ────────────────────────────────────────────────────────────

def test_load_dotenv_sets_strips_and_skips(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "NEW_KEY=hello\n"
        "QUOTED_KEY='quoted value'\n"
        "EXISTING_KEY=from-file\n"
        "EMPTY_KEY=\n"
        "not a kv line\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("NEW_KEY", raising=False)
    monkeypatch.delenv("QUOTED_KEY", raising=False)
    monkeypatch.delenv("EMPTY_KEY", raising=False)
    monkeypatch.setenv("EXISTING_KEY", "from-shell")

    tr._load_dotenv(env_file)

    assert os.environ["NEW_KEY"] == "hello"
    assert os.environ["QUOTED_KEY"] == "quoted value"
    assert os.environ["EXISTING_KEY"] == "from-shell"  # shell wins
    assert "EMPTY_KEY" not in os.environ              # empty values skipped


def test_load_dotenv_missing_file_is_noop(tmp_path):
    tr._load_dotenv(tmp_path / "does-not-exist.env")  # must not raise


# ── split_meta_block / normalize_meta ───────────────────────────────────────

ANALYSIS_WITH_META = """### Steel man
- point

### Stocks

```yaml
upside: [NVDA, SMH]
downside: [TLRY]
```

```yaml
conviction: 4
direction: up
conviction_note: "getting stronger"
catalysts:
  - {date: 2026-08-15, what: "earnings"}
```
"""


def test_split_meta_block_finds_and_strips_only_conviction_block():
    meta, cleaned = tr.split_meta_block(ANALYSIS_WITH_META)
    assert meta["conviction"] == 4
    assert "conviction" not in cleaned
    assert "upside: [NVDA, SMH]" in cleaned  # ticker block untouched


def test_split_meta_block_absent_returns_none_and_original():
    text = "no yaml here at all"
    meta, cleaned = tr.split_meta_block(text)
    assert meta is None
    assert cleaned == text


def test_normalize_meta_coerces_and_defaults():
    out = tr.normalize_meta({
        "conviction": "4",
        "direction": "UP",
        "catalysts": [{"date": "2026-08-15", "what": "earnings"}, "not-a-dict"],
    })
    assert out["conviction"] == 4
    assert out["direction"] == "up"
    assert out["catalysts"] == [{"date": "2026-08-15", "what": "earnings"}]


def test_normalize_meta_bad_conviction_and_none():
    assert tr.normalize_meta({"conviction": "high"})["conviction"] is None
    assert tr.normalize_meta(None)["conviction"] is None


# ── extract_tickers_from_response ───────────────────────────────────────────

def test_extract_tickers_handles_all_shapes_and_filters_junk():
    response = """
```yaml
upside: [NVDA, tlry.to]
downside: []
```

```yaml
tickers_to_research: [SMH, "BRK.B", TOOLONGTICKERNAME]
```

```yaml
this is: [not, valid, yaml: ]:
```
"""
    tickers = tr.extract_tickers_from_response(response)
    assert "NVDA" in tickers
    assert "TLRY.TO" in tickers       # uppercased, suffix kept
    assert "BRK.B" in tickers
    assert "TOOLONGTICKERNAME" not in tickers
    assert "NOT" not in tickers       # broken yaml block skipped entirely


# ── Alpaca batch-poisoning guard ────────────────────────────────────────────

def test_alpaca_invalid_symbol_extraction():
    symbols = ["LNG", "SAAB-B.ST", "TLT"]
    err = '{"message":"invalid symbol: SAAB-B.ST"}'
    assert tr._alpaca_invalid_symbol(err, symbols) == "SAAB-B.ST"
    # symbol not in our request -> no match (don't misparse unrelated errors)
    assert tr._alpaca_invalid_symbol('invalid symbol: OTHER', symbols) is None
    assert tr._alpaca_invalid_symbol("rate limit exceeded", symbols) is None


# ── _is_priced / _week_change ───────────────────────────────────────────────

def test_is_priced():
    assert tr._is_priced({"price": 10.0}) is True
    assert tr._is_priced({"price": float("nan")}) is False
    assert tr._is_priced({"error": "no data"}) is False
    assert tr._is_priced(None) is False
    assert tr._is_priced({}) is False


def test_week_change():
    assert tr._week_change(110.0, 100.0) == pytest.approx(0.10)
    assert tr._week_change(95.0, 100.0) == pytest.approx(-0.05)
    assert tr._week_change(100.0, None) is None       # not enough history
    assert tr._week_change(100.0, 0) is None          # zero base
    assert tr._week_change(float("nan"), 100.0) is None


# ── render_names_to_watch ───────────────────────────────────────────────────

ANALYSIS_NEW_FORMAT = """### For
- Capex guidance raised 30% at three hyperscalers in Q2.

### Against
- Training scaling may be hitting diminishing returns.

### Indexes

```yaml
upside: [SMH]
downside: []
```

### Stocks

```yaml
upside: [NVDA, GONE]
downside: [TLRY]
```

### Notes
**SMH**: broad semis exposure to the capex cycle.
**NVDA**: sells the accelerators every buyer needs.
- **TLRY**: loses if the rescheduling slips.
"""

WATCH_PX = {
    "SMH": {"price": 250.0, "low_52w": 150.0, "high_52w": 260.0, "chg_1w": 0.0312},
    "NVDA": {"price": 120.5, "low_52w": 80.0, "high_52w": 140.0, "chg_1w": -0.021},
    "GONE": {"error": "no data (delisted, OTC, or invalid?)"},
}


def test_names_to_watch_one_table_indexes_first_with_notes_as_why():
    out = tr.render_names_to_watch(ANALYSIS_NEW_FORMAT, WATCH_PX)
    # For/Against stay; the three machine sections collapse into one table
    assert out.startswith("### For") and "### Against" in out
    for gone in ("### Indexes", "### Stocks", "### Notes", "```yaml", "upside:"):
        assert gone not in out
    assert out.count("### Names to watch") == 1
    rows = [l for l in out.splitlines() if l.startswith("| ") and "Ticker" not in l]
    assert [r.split(" | ")[0] for r in rows] == ["| SMH", "| NVDA", "| GONE", "| TLRY"]
    assert "| Ticker | Side | Price | 1w | Why |" in out
    assert "| SMH | up | $250.00 | +3.1% | broad semis exposure to the capex cycle. |" in out
    assert "| NVDA | up | $120.50 | -2.1% | sells the accelerators every buyer needs. |" in out
    # the Notes prefix is stripped, including a bulleted note
    assert "**NVDA**" not in out and "| TLRY | down | — | — | loses if the rescheduling slips. |" in out


def test_names_to_watch_unpriced_ticker_and_missing_note_show_dashes():
    out = tr.render_names_to_watch(ANALYSIS_NEW_FORMAT, WATCH_PX)
    assert "| GONE | up | — | — | — |" in out          # errored enrichment, no note
    # priced but no 1w field (older enrichment) -> price shown, change dashed
    no_week = {"SMH": {"price": 250.0, "low_52w": 150.0, "high_52w": 260.0}}
    assert "| SMH | up | $250.00 | — |" in tr.render_names_to_watch(ANALYSIS_NEW_FORMAT, no_week)


def test_names_to_watch_leaves_text_without_ticker_blocks_alone():
    watch_text = "### Since last week\n- nothing\n\n### Does this still deserve watching?\n- no\n"
    assert tr.render_names_to_watch(watch_text, {}) == watch_text


def test_names_to_watch_reads_an_old_style_stored_response():
    old = ("### Steel man (best arguments FOR the thesis)\n- a\n\n"
           "### Devil's advocate (best arguments AGAINST the thesis)\n- b\n\n"
           "### Indexes\n\n```yaml\nupside: [SMH]\ndownside: []\n```\n\n"
           "### Notes\n**SMH**: semis.\n")
    out = tr.render_names_to_watch(old, WATCH_PX)
    assert "### Steel man (best arguments FOR the thesis)" in out   # left as-is
    assert "| SMH | up | $250.00 | +3.1% | semis. |" in out


# ── parse_theses / upcoming_monday ──────────────────────────────────────────

def test_parse_theses_preamble_and_bodies(tmp_path):
    f = tmp_path / "theses.md"
    f.write_text(
        "# My book\nStrategy preamble here.\n\n"
        "## Thesis: First idea\nBody one.\n\n"
        "## Thesis: Second idea\nBody two.\n",
        encoding="utf-8",
    )
    preamble, theses = tr.parse_theses(f)
    assert "Strategy preamble" in preamble
    assert [t["title"] for t in theses] == ["First idea", "Second idea"]
    assert theses[0]["body"] == "Body one."


def test_parse_theses_no_headings_raises(tmp_path):
    f = tmp_path / "empty.md"
    f.write_text("nothing structural here", encoding="utf-8")
    with pytest.raises(ValueError):
        tr.parse_theses(f)


def test_upcoming_monday():
    from datetime import date
    assert tr.upcoming_monday(date(2026, 6, 13)) == date(2026, 6, 15)  # Sat -> Mon
    assert tr.upcoming_monday(date(2026, 6, 15)) == date(2026, 6, 15)  # Mon -> same


# ── compute_and_render: conviction line, next catalyst, record shape ────────

META = {"conviction": 3, "direction": "up", "conviction_note": "", "catalysts": [],
        "catalyst_outcomes": []}


def _result(key="test-thesis", title="Test Thesis"):
    return {"key": key, "title": title, "meta": dict(META),
            "rendered_analysis": "(analysis)"}


def _write_sidecar(reports_dir, report_date, record):
    payload = {"report_date": report_date, "theses": [record]}
    (reports_dir / f"{report_date}_research.json").write_text(
        json.dumps(payload), encoding="utf-8")


def test_conviction_line_arrow_tracks_the_prior_week():
    meta = {"conviction": 4, "conviction_note": "the note"}
    assert tr.render_conviction_line(meta, 3) == "**Conviction 4/5 ↑** — the note"
    assert tr.render_conviction_line(meta, 5) == "**Conviction 4/5 ↓** — the note"
    assert tr.render_conviction_line(meta, 4) == "**Conviction 4/5 →** — the note"
    # no prior week -> no arrow; no note -> no dangling dash
    assert tr.render_conviction_line(meta, None) == "**Conviction 4/5** — the note"
    assert tr.render_conviction_line({"conviction": 2}, None) == "**Conviction 2/5**"
    assert tr.render_conviction_line({"conviction": None}, 3) == "**Conviction n/a**"


def test_next_catalyst_is_the_earliest_forward_one():
    cats = [{"date": "2026-09-01", "what": "later"},
            {"date": "2026-06-01", "what": "already past"},
            {"date": "garbage", "what": "bad date"},
            {"date": "2026-07-15", "what": "the next one"}]
    assert tr.render_next_catalyst(cats, "2026-06-15") == \
        "**Next catalyst:** 2026-07-15 — the next one"
    assert tr.render_next_catalyst(cats, "2026-06-01").endswith("2026-06-01 — already past")
    assert tr.render_next_catalyst([{"date": "2026-01-01", "what": "x"}], "2026-06-15") == ""
    assert tr.render_next_catalyst([], "2026-06-15") == ""


def test_section_puts_conviction_under_the_heading_and_next_catalyst_last(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    _write_sidecar(tmp_path, "2026-06-08", {
        "key": "test-thesis", "title": "Test Thesis", "inception_date": "2026-06-08",
        "conviction": 3})
    r = _result()
    r["meta"].update(conviction=4, conviction_note="getting stronger",
                     catalysts=[{"date": "2026-07-15", "what": "earnings"},
                                {"date": "2026-08-01", "what": "FDA"}])
    sections, records = tr.compute_and_render([r], "2026-06-15")
    lines = sections[0].split("\n\n")
    assert lines[0] == "## Thesis: Test Thesis"
    assert lines[1] == "**Conviction 4/5 ↑** — getting stronger"
    assert lines[-1] == "**Next catalyst:** 2026-07-15 — earnings"
    assert "(analysis)" in lines

    # a first tracked week has no arrow, and no catalysts means no catalyst line
    sections, _ = tr.compute_and_render([_result(key="other", title="Other")], "2026-06-15")
    assert "**Conviction 3/5**" in sections[0] and "Next catalyst" not in sections[0]


def test_record_has_lifecycle_and_conviction_but_no_portfolio_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    # a prior sidecar from before the portfolio machinery was removed still loads
    _write_sidecar(tmp_path, "2026-06-08", {
        "key": "test-thesis", "title": "Test Thesis", "inception_date": "2026-05-11",
        "conviction": 3, "equity_index": 118.0, "weekly_return": 0.02,
        "holdings": [{"ticker": "AAA", "entry_price": 100.0}],
        "benchmark_ticker": "SPY", "benchmark_price": 500.0, "benchmark_index": 105.0})
    _, records = tr.compute_and_render([_result()], "2026-06-15")
    rec = records[0]
    assert rec["inception_date"] == "2026-05-11" and rec["prior_report_date"] == "2026-06-08"
    assert rec["conviction"] == 3 and rec["status"] == "active" and rec["mode"] == "standard"
    for gone in ("holdings", "weekly_return", "equity_index", "benchmark_ticker",
                 "benchmark_price", "benchmark_index"):
        assert gone not in rec


# ── catalysts: past-due detection, verdict parsing, calendar ────────────────

def test_past_catalysts_filters_by_date():
    rec = {"catalysts": [
        {"date": "2026-06-01", "what": "already happened"},
        {"date": "2026-06-15", "what": "today counts as due"},
        {"date": "2026-07-01", "what": "still upcoming"},
        {"date": "", "what": "undated"},
    ]}
    due = tr.past_catalysts(rec, "2026-06-15")
    assert [c["what"] for c in due] == ["already happened", "today counts as due"]
    assert tr.past_catalysts({}, "2026-06-15") == []


def test_normalize_meta_parses_catalyst_outcomes():
    out = tr.normalize_meta({
        "conviction": 3,
        "catalyst_outcomes": [
            {"date": "2026-06-29", "what": "DEA hearing", "outcome": "FOR", "note": "confirmed"},
            {"date": "2026-06-15", "what": "Sherritt update", "outcome": "thesis-confirmed!"},
            "not-a-dict",
        ],
    })
    assert out["catalyst_outcomes"][0]["outcome"] == "for"
    assert out["catalyst_outcomes"][1]["outcome"] == "unscored"  # unknown verdict coerced
    assert len(out["catalyst_outcomes"]) == 2


def test_analysis_prompt_demands_verdicts_only_when_catalysts_due():
    thesis = {"title": "T", "body": "B"}
    with_due = tr.build_analysis_prompt(
        "", thesis, allow_web=False, prior_context="CONTINUITY — prior take",
        past_cats=[{"date": "2026-06-01", "what": "an event"}])
    without = tr.build_analysis_prompt("", thesis, allow_web=False,
                                       prior_context="CONTINUITY — prior take")
    assert "catalyst_outcomes" in with_due
    assert "2026-06-01 an event" in with_due
    assert "catalyst_outcomes" not in without


def test_render_catalyst_calendar_orders_and_filters():
    records = [
        {"title": "Thesis B", "catalysts": [
            {"date": "2026-07-01", "what": "later | with pipe"},
            {"date": "2026-06-01", "what": "already past — excluded"},
            {"date": "garbage", "what": "bad date — skipped"},
        ]},
        {"title": "Thesis A", "catalysts": [
            {"date": "2026-06-15", "what": "fires today"},
        ]},
    ]
    cal = tr.render_catalyst_calendar(records, "2026-06-15")
    assert cal.startswith("## Catalyst Calendar")
    lines = [l for l in cal.splitlines() if l.startswith("| 2026")]
    assert len(lines) == 2
    assert "fires today" in lines[0] and "| today |" in lines[0]
    assert "later / with pipe" in lines[1] and "| 16d |" in lines[1]
    assert "excluded" not in cal and "skipped" not in cal


def test_render_catalyst_calendar_empty_returns_none():
    assert tr.render_catalyst_calendar([], "2026-06-15") is None
    assert tr.render_catalyst_calendar(
        [{"title": "T", "catalysts": [{"date": "2026-01-01", "what": "all past"}]}],
        "2026-06-15") is None


def test_render_outcome_scorecard():
    line = tr.render_outcome_scorecard([
        {"date": "2026-06-29", "what": "DEA hearing", "outcome": "for", "note": "confirmed"},
        {"date": "2026-06-15", "what": "Sherritt", "outcome": "pending", "note": ""},
    ])
    assert line.startswith("**Catalyst verdicts:**")
    assert "✓ DEA hearing (2026-06-29) — **for**: _confirmed_" in line
    assert "⏳ Sherritt (2026-06-15) — **pending**" in line


def test_compute_and_render_carries_outcomes_into_record_and_section(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    result = _result()
    result["meta"]["catalyst_outcomes"] = [
        {"date": "2026-06-10", "what": "an event", "outcome": "against", "note": "it missed"}]
    result["meta"]["catalysts"] = []
    sections, records = tr.compute_and_render([result], "2026-06-15")
    assert records[0]["catalyst_outcomes"][0]["outcome"] == "against"
    assert "**Catalyst verdicts:**" in sections[0]
    assert "✗ an event" in sections[0]


def test_resolutions_dedup_keeps_latest_and_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    # Week 1 calls the verdict "pending"; week 2 re-reports the same event as "for".
    _write_sidecar(tmp_path, "2026-06-15", {
        "key": "test-thesis", "title": "Test Thesis", "conviction": 3,
        "catalyst_outcomes": [
            {"date": "2026-06-10", "what": "DEA hearing", "outcome": "pending", "note": ""}],
    })
    current = [{
        "key": "test-thesis", "title": "Test Thesis", "conviction": 3,
        "catalyst_outcomes": [
            {"date": "2026-06-10", "what": "DEA hearing", "outcome": "for", "note": "confirmed"},
            {"date": "2026-06-12", "what": "earnings", "outcome": "against", "note": "missed"},
        ],
    }]
    out = tr.render_catalyst_resolutions(current, "2026-06-22")
    assert out.startswith("## Catalyst resolutions")
    assert "2 verdict(s): 1 for · 1 against · 0 mixed · 0 pending" in out
    assert "**50%** broke the thesis's way" in out
    # The deduped row shows the latest verdict, not the stale "pending".
    assert out.count("DEA hearing") == 1


def test_resolutions_section_is_omitted_when_nothing_has_come_due(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    assert tr.render_catalyst_resolutions([], "2026-06-15") is None


# ── research suggestions ────────────────────────────────────────────────────

SCAN_RESPONSE = """## Research suggestions

### Thesis: Uranium supply deficit is underpriced

**Why you'd care:** You already track the AI power-demand story.

**Why now:** A major mine paused output this month.

````markdown
## Thesis: Uranium supply deficit is underpriced

```yaml
id: uranium-deficit
status: active
version: 1
```

Utilities are under-contracted and spot is lagging term prices.
````

### Topic: Fusion pilot plant milestones

**Why you'd care:** Pairs with the solid-state battery topic you follow.

**Why now:** A pilot plant reported first plasma.

```markdown
## Topic: Fusion pilot plant milestones

```yaml
id: fusion-pilots
status: active
```

Watch for peer-reviewed confinement results, not funding rounds.
```

### Thesis: Second idea
**Why now:** More.
"""


def test_parse_scan_suggestions_mixed_kinds_with_nested_paste_blocks():
    suggestions = tr.parse_scan_suggestions(SCAN_RESPONSE)
    assert suggestions == [
        {"title": "Uranium supply deficit is underpriced", "kind": "thesis"},
        {"title": "Fusion pilot plant milestones", "kind": "topic"},
        {"title": "Second idea", "kind": "thesis"},
    ]   # the nested `## Thesis:` / yaml entries are not mistaken for suggestions
    assert tr.parse_scan_suggestions("no suggestions here") == []


def test_build_suggestion_records_keep_kind_and_drop_prices():
    recs = tr.build_suggestion_records(
        [{"title": "Uranium supply deficit", "kind": "thesis"},
         {"title": "Fusion pilots", "kind": "topic"}], "2026-06-15")
    assert recs == [
        {"key": "uranium-supply-deficit", "title": "Uranium supply deficit",
         "kind": "thesis", "date": "2026-06-15"},
        {"key": "fusion-pilots", "title": "Fusion pilots", "kind": "topic",
         "date": "2026-06-15"}]


def test_render_suggestions_section_adds_a_missing_heading():
    assert tr.render_suggestions_section("### Thesis: X").startswith("## Research suggestions\n\n### Thesis: X")
    legacy = "## Suggested new theses\n\n### Thesis: X"
    assert tr.render_suggestions_section(legacy) == legacy


def test_load_scan_suggestions_dedups_and_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    (tmp_path / "2026-06-08_research.json").write_text(json.dumps({
        "theses": [], "scan_suggestions": [
            # an old record still carrying the retired basket fields
            {"key": "idea-a", "title": "Idea A", "date": "2026-06-08",
             "tickers": ["AAA"], "prices": {"AAA": 100.0}}]}), encoding="utf-8")
    (tmp_path / "2026-06-15_research.json").write_text(json.dumps({
        "theses": [], "scan_suggestions": [
            {"key": "idea-a", "title": "Idea A", "date": "2026-06-15"},   # re-suggested — ignored
            {"key": "idea-b", "title": "Idea B", "date": "2026-06-15", "kind": "topic"}]}),
        encoding="utf-8")

    suggestions = tr.load_scan_suggestions("2026-06-22")
    assert [s["key"] for s in suggestions] == ["idea-a", "idea-b"]
    assert suggestions[0]["date"] == "2026-06-08"    # the original suggestion wins
    # before_date excludes same-day and later sidecars
    assert [s["key"] for s in tr.load_scan_suggestions("2026-06-15")] == ["idea-a"]


THESES_IN = [{"title": "AI capex", "body": "Hyperscaler spending " + "x" * 400},
             {"title": "Cannabis", "body": "Rescheduling."}]
TOPICS_IN = [{"title": "Solid-state batteries", "body": "Follow pilot lines."}]


def test_suggestions_prompt_carries_theses_topics_and_the_new_format():
    prompt = tr.build_suggestions_prompt("pre", THESES_IN, TOPICS_IN, allow_web=True)
    assert "- AI capex — Hyperscaler spending" in prompt
    assert "x" * 400 not in prompt and "…" in prompt           # bodies trimmed to a snippet
    assert "- Solid-state batteries — Follow pilot lines." in prompt
    assert "## Research suggestions" in prompt
    assert "### Thesis: " in prompt and "### Topic: " in prompt
    assert "**Why you'd care:**" in prompt and "**Why now:**" in prompt
    assert "````markdown" in prompt and "version: 1" in prompt
    assert "science, policy, technology" in prompt and "local real estate" in prompt
    assert "tickers_to_research" not in prompt
    assert "WebSearch is disabled" in tr.build_suggestions_prompt("", [], [], allow_web=False)


def test_suggestions_prompt_feeds_back_prior_suggestions():
    prior = [{"date": "2026-06-08", "title": "Idea A"}]
    with_prior = tr.build_suggestions_prompt("", THESES_IN, TOPICS_IN, allow_web=False,
                                             prior_suggestions=prior)
    without = tr.build_suggestions_prompt("", THESES_IN, TOPICS_IN, allow_web=False)
    assert "2026-06-08: Idea A" in with_prior
    assert "PREVIOUS SUGGESTION PASSES" in with_prior
    assert "PREVIOUS SUGGESTION PASSES" not in without


def test_suggestions_prompt_lists_retired_theses_with_a_reopen_condition():
    retired = [{"title": "Old Idea", "retired_on": "2026-06-29", "retired_note": "Closed."}]
    prompt = tr.build_suggestions_prompt("p", THESES_IN, TOPICS_IN, allow_web=False,
                                         retired_theses=retired)
    assert "PREVIOUSLY HELD AND RETIRED" in prompt
    assert "Old Idea (retired 2026-06-29) — Closed." in prompt
    assert "unless something material has changed" in prompt
    # retired theses are not tracked theses — they must not land in the do-not-suggest list
    tracked = prompt.split("THESES THEY ARE ALREADY TRACKING")[1].split("PREVIOUSLY HELD")[0]
    assert "Old Idea" not in tracked

    assert "PREVIOUSLY HELD AND RETIRED" not in tr.build_suggestions_prompt(
        "p", THESES_IN, TOPICS_IN, allow_web=False)


# ── Obsidian delivery ───────────────────────────────────────────────────────

def test_deliver_to_obsidian_writes_with_frontmatter(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "OBSIDIAN_VAULT_DIR", str(tmp_path))
    tr.deliver_to_obsidian("2026-06-15", "# Market Research — 2026-06-15\n\nbody")
    dest = tmp_path / tr.OBSIDIAN_REPORTS_SUBDIR / "2026-06-15_research.md"
    assert dest.exists()
    text = dest.read_text(encoding="utf-8")
    assert text.startswith("---\ndate: 2026-06-15\ntags: [market-research]\n---\n")
    assert "# Market Research — 2026-06-15" in text


def test_deliver_to_obsidian_disabled_or_missing_vault(tmp_path, monkeypatch):
    # Unset -> silent no-op
    monkeypatch.setattr(tr, "OBSIDIAN_VAULT_DIR", None)
    tr.deliver_to_obsidian("2026-06-15", "body")  # must not raise
    # Set but vault folder doesn't exist -> warns, does NOT create the vault
    ghost = tmp_path / "no-such-vault"
    monkeypatch.setattr(tr, "OBSIDIAN_VAULT_DIR", str(ghost))
    tr.deliver_to_obsidian("2026-06-15", "body")  # must not raise
    assert not ghost.exists()


# ── thesis identity: control block, aliases, lifecycle fields ───────────────

def _thesis_file(tmp_path, body):
    f = tmp_path / "theses.md"
    f.write_text("Strategy preamble.\n\n" + body, encoding="utf-8")
    return f


def test_parse_theses_without_control_block_keeps_old_behaviour(tmp_path):
    f = _thesis_file(tmp_path, "## Thesis: Plain old thesis\nJust a body.\n")
    _, theses = tr.parse_theses(f)
    t = theses[0]
    assert t["title"] == "Plain old thesis"
    assert t["body"] == "Just a body."
    assert t["id"] == "plain-old-thesis"          # falls back to the title slug
    assert t["aliases"] == [] and t["amendments"] == []
    assert (t["status"], t["mode"], t["version"]) == ("active", "standard", 1)


def test_parse_thesis_control_strips_block_and_amendments(tmp_path):
    f = _thesis_file(tmp_path,
                     "## Thesis: Reframed idea\n\n"
                     "```yaml\nid: reframed\naliases: [old-slug, older-slug]\n"
                     "status: watch\nmode: residual\nversion: 3\n"
                     "spent: [snow, ddog]\n```\n\n"
                     "The actual framing.\n\n"
                     "### Amendments\n"
                     "- 2026-08-31 (v3): Narrowed onto adjacent\n  industries.\n"
                     "- 2026-06-15 (v2): Dropped the Europe angle.\n")
    _, theses = tr.parse_theses(f)
    t = theses[0]
    assert t["body"] == "The actual framing."        # block + amendments stripped
    assert "```yaml" not in t["body"] and "Amendments" not in t["body"]
    assert t["id"] == "reframed"
    assert t["aliases"] == ["old-slug", "older-slug"]
    assert (t["status"], t["mode"], t["version"]) == ("watch", "residual", 3)
    assert t["spent"] == ["SNOW", "DDOG"]           # normalized to ticker case
    assert [a["date"] for a in t["amendments"]] == ["2026-08-31", "2026-06-15"]
    assert t["amendments"][0]["version"] == 3
    # a wrapped bullet is folded back into one amendment
    assert t["amendments"][0]["text"] == "Narrowed onto adjacent industries."


def test_parse_thesis_control_coerces_bad_values(tmp_path, capsys):
    f = _thesis_file(tmp_path,
                     "## Thesis: Sloppy\n\n```yaml\nid: sloppy\nstatus: paused\n"
                     "mode: turbo\nversion: many\nnonsense: 1\n```\n\nBody.\n")
    _, theses = tr.parse_theses(f)
    t = theses[0]
    assert (t["status"], t["mode"], t["version"]) == ("active", "standard", 1)
    assert t["id"] == "sloppy" and t["body"] == "Body."
    warned = capsys.readouterr().out
    assert "unknown thesis status" in warned and "unknown thesis mode" in warned
    assert "non-integer thesis version" in warned and "nonsense" in warned


def test_parse_thesis_control_leaves_unrelated_yaml_in_body(tmp_path):
    f = _thesis_file(tmp_path,
                     "## Thesis: Not a control block\n\n"
                     "```yaml\nsome_data: 1\n```\n\nBody.\n")
    _, theses = tr.parse_theses(f)
    t = theses[0]
    assert "some_data" in t["body"]                  # left alone, not swallowed
    assert t["id"] == "not-a-control-block"


def test_parse_thesis_control_survives_malformed_yaml(tmp_path, capsys):
    f = _thesis_file(tmp_path,
                     "## Thesis: Broken\n\n```yaml\nid: [unclosed\n```\n\nBody.\n")
    _, theses = tr.parse_theses(f)
    assert theses[0]["id"] == "broken"               # defaults, no exception
    assert "unparseable thesis control block" in capsys.readouterr().out


def test_resolve_keys_orders_id_then_aliases():
    t = {"id": "new-id", "aliases": ["Old Title Slug", "new-id", ""],
         "title": "Ignored When Id Present"}
    assert tr.resolve_keys(t) == ["new-id", "old-title-slug"]   # deduped, normalized
    assert tr.resolve_keys({"title": "No Id Here"}) == ["no-id-here"]


def test_build_alias_map_points_every_key_at_the_canonical_id():
    theses = [{"id": "a", "aliases": ["a-old"]}, {"id": "b", "aliases": []}]
    assert tr.build_alias_map(theses) == {"a": "a", "a-old": "a", "b": "b"}


def test_load_prior_state_finds_history_under_an_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    _write_sidecar(tmp_path, "2026-06-08", {
        "key": "old-title-slug", "title": "Old Title",
        "conviction": 4, "inception_date": "2026-05-11"})
    thesis = {"id": "new-id", "aliases": ["old-title-slug"], "title": "New Title"}

    got = tr.load_prior_state(tr.resolve_keys(thesis), "2026-06-15")
    assert got is not None and got[0] == "2026-06-08"
    assert got[1]["conviction"] == 4 and got[1]["inception_date"] == "2026-05-11"
    # the new id on its own has no history yet — the alias is what carries it
    assert tr.load_prior_state(["new-id"], "2026-06-15") is None


def test_load_prior_state_prefers_id_over_alias_and_accepts_a_bare_string(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    (tmp_path / "2026-06-08_research.json").write_text(json.dumps({"theses": [
        {"key": "old-slug", "title": "Old", "conviction": 2},
        {"key": "new-id", "title": "New", "conviction": 5}]}), encoding="utf-8")

    assert tr.load_prior_state(["new-id", "old-slug"], "2026-06-15")[1]["conviction"] == 5
    assert tr.load_prior_state("old-slug", "2026-06-15")[1]["conviction"] == 2


def test_unit_thesis_falls_back_for_a_pre_schema_manifest():
    unit = {"id": "thesis-1", "kind": "thesis", "title": "Old Style Thesis",
            "body": "B", "status": "pending", "attempts": 0}
    t = tr.unit_thesis(unit)
    assert t["id"] == "old-style-thesis" and t["body"] == "B"
    assert t["status"] == "active"      # the thesis status, not the unit's "pending"
    assert t["aliases"] == [] and t["version"] == 1
    assert tr.resolve_keys(t) == ["old-style-thesis"]


def test_create_manifest_carries_thesis_identity(tmp_path):
    f = _thesis_file(tmp_path,
                     "## Thesis: Renamed idea\n\n```yaml\nid: stable-id\n"
                     "aliases: [older-slug]\nstatus: watch\nmode: residual\n"
                     "version: 2\nspent: [snow]\n```\n\nBody.\n")
    manifest = tr.create_manifest(f, tr.date(2026, 6, 15))
    unit = manifest["units"][0]
    assert unit["id"] == "thesis-1" and unit["status"] == "pending"   # unit fields intact

    t = tr.unit_thesis(unit)
    assert t["id"] == "stable-id" and t["aliases"] == ["older-slug"]
    assert (t["status"], t["mode"], t["version"]) == ("watch", "residual", 2)
    assert t["spent"] == ["SNOW"] and t["body"] == "Body."
    assert tr.resolve_keys(t) == ["stable-id", "older-slug"]


def test_compute_and_render_continues_history_through_a_rename(tmp_path, monkeypatch):
    """compute_and_render does its own prior-state lookup — if it ignored the alias
    keys, renaming a thesis would silently reset its inception and drop the
    conviction arrow, which is the whole thing aliases exist to stop."""
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    _write_sidecar(tmp_path, "2026-06-08", {
        "key": "old-slug", "title": "Old Framing", "inception_date": "2026-05-11",
        "conviction": 2})

    renamed = {**_result(key="new-id", title="New Framing"),
               "keys": ["new-id", "old-slug"]}
    sections, records = tr.compute_and_render([renamed], "2026-06-15")
    rec = records[0]
    assert rec["prior_report_date"] == "2026-06-08"
    assert rec["inception_date"] == "2026-05-11"            # carried, not restarted
    assert "**Conviction 3/5 ↑**" in sections[0]            # arrow read from the old key

    # the same result without alias keys is a fresh thesis — the bug this guards
    sections, plain = tr.compute_and_render([_result(key="new-id", title="New Framing")],
                                            "2026-06-15")
    assert plain[0]["inception_date"] == "2026-06-15"
    assert "↑" not in sections[0]


# ── amendments: detection, framing, versioned track record ─────────────────

AMENDED = {"id": "reframed", "version": 3, "amendments": [
    {"date": "2026-08-31", "version": 3, "text": "Rotated onto the adjacency."},
    {"date": "2026-06-15", "version": 2, "text": "Dropped the Europe angle."}]}


def test_detect_amendment_only_fires_on_a_version_bump():
    assert tr.detect_amendment(AMENDED, None) is None            # first tracked week
    assert tr.detect_amendment(AMENDED, {"version": 3}) is None  # unchanged
    assert tr.detect_amendment(AMENDED, {"version": 4}) is None  # never goes backwards

    got = tr.detect_amendment(AMENDED, {"version": 2})
    assert (got["from"], got["to"]) == (2, 3)
    assert [a["version"] for a in got["entries"]] == [3]          # only what's new


def test_detect_amendment_reads_a_pre_schema_sidecar_as_v1():
    """Records written before the schema carry no version. They must read as v1
    so an untouched thesis never shows a phantom amendment banner."""
    assert tr.detect_amendment({"version": 1, "amendments": []}, {"conviction": 3}) is None
    got = tr.detect_amendment(AMENDED, {"conviction": 3})
    assert (got["from"], got["to"]) == (1, 3)
    assert [a["version"] for a in got["entries"]] == [3, 2]       # both are unseen


def test_amendments_since_falls_back_when_the_log_is_untagged():
    untagged = {"amendments": [{"date": "2026-08-31", "version": None, "text": "Newest."},
                               {"date": "2026-06-15", "version": None, "text": "Older."}]}
    assert [a["text"] for a in tr.amendments_since(untagged, 1)] == ["Newest."]
    assert tr.amendments_since({"amendments": []}, 1) == []


def test_prior_context_reframes_the_prompt_when_amended():
    rec = {"conviction": 3, "conviction_note": "held", "catalysts": [],
           "holdings": [{"ticker": "AAA", "entry_price": 100.0}]}   # old sidecar field
    amendment = {"from": 1, "to": 2,
                 "entries": [{"date": "2026-08-31", "version": 2, "text": "Rotated."}]}

    plain = tr.build_prior_context("2026-08-24", rec, "2026-08-31")
    assert "AMENDED SINCE THAT TAKE" not in plain
    assert "holdings" not in plain and "AAA" not in plain       # no mock-portfolio line

    framed = tr.build_prior_context("2026-08-24", rec, "2026-08-31", amendment)
    assert "AMENDED SINCE THAT TAKE (v1 -> v2)" in framed
    assert "2026-08-31: Rotated." in framed
    assert "do not relitigate the framing the investor has already dropped" in framed


def test_render_amendment_banner():
    assert tr.render_amendment_banner(None) == ""
    banner = tr.render_amendment_banner(
        {"from": 2, "to": 3, "entries": [{"date": "2026-08-31", "text": "Rotated."}]})
    assert banner.startswith("> ") and "v2 → v3" in banner
    assert "> 2026-08-31: Rotated." in banner


def test_compute_and_render_stamps_a_new_chapter_on_reframe(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    _write_sidecar(tmp_path, "2026-06-08", {
        "key": "t", "title": "T", "inception_date": "2026-05-11", "conviction": 3,
        "version": 1, "version_started": "2026-05-11"})

    reframed = {**_result(key="t", title="T"), "version": 2,
                "amendments": [{"date": "2026-06-15", "version": 2, "text": "Rotated."}]}
    sections, records = tr.compute_and_render([reframed], "2026-06-15")
    rec = records[0]
    assert rec["version"] == 2
    assert rec["version_started"] == "2026-06-15"       # the new chapter starts now
    assert rec["inception_date"] == "2026-05-11"        # the record itself continues
    assert "⚑ Amended (v1 → v2)" in sections[0]
    assert "Rotated." in sections[0]
    # the conviction line stays directly under the heading, ahead of the banner
    assert sections[0].index("**Conviction") < sections[0].index("Amended")

    # an untouched thesis keeps its chapter stamp and shows no banner
    same = {**_result(key="t", title="T"), "version": 1}
    sections, records = tr.compute_and_render([same], "2026-06-15")
    assert records[0]["version_started"] == "2026-05-11"
    assert "Amended" not in sections[0]


def test_first_tracked_week_starts_a_chapter_without_a_banner(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    sections, records = tr.compute_and_render(
        [{**_result(), "version": 3, "status": "watch"}], "2026-06-08")
    assert records[0]["version"] == 3
    assert records[0]["version_started"] == "2026-06-08"
    assert records[0]["status"] == "watch"
    assert "Amended" not in sections[0]


def test_resolutions_relabel_to_the_current_title_after_a_rename(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    _write_sidecar(tmp_path, "2026-06-08", {
        "key": "old-slug", "title": "Old Framing", "conviction": 3,
        "catalyst_outcomes": [{"date": "2026-06-01", "what": "The event",
                               "outcome": "for", "note": "Resolved."}]})
    current = [{"key": "new-id", "title": "New Framing", "conviction": 3}]

    section = tr.render_catalyst_resolutions(
        current, "2026-06-15",
        alias_map=tr.build_alias_map([{"id": "new-id", "aliases": ["old-slug"]}]))
    row = [l for l in section.splitlines() if l.startswith("| 2026-06-01 |")][0]
    assert "New Framing" in row and "Old Framing" not in row


# ── lifecycle: watch and retire ─────────────────────────────────────────────

def test_watch_section_carries_a_badge(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    r = {**_result(key="t", title="T"), "status": "watch"}
    sections, _ = tr.compute_and_render([r], "2026-06-15")
    assert "◔ **Watch**" in sections[0]
    assert "portfolio" not in sections[0].lower() and "re-sized" not in sections[0]
    # an active thesis shows no badge
    plain, _ = tr.compute_and_render([_result(key="t", title="T")], "2026-06-15")
    assert "Watch" not in plain[0]


def test_create_manifest_skips_retired_and_marks_watch_units(tmp_path):
    f = _thesis_file(tmp_path,
                     "## Thesis: Live one\n\n```yaml\nid: live\n```\n\nA.\n\n"
                     "## Thesis: Watched one\n\n```yaml\nid: watched\n"
                     "status: watch\n```\n\nB.\n\n"
                     "## Thesis: Old one\n\n```yaml\nid: old\nstatus: retired\n"
                     "retired_on: 2026-06-29\nretired_note: Closed.\n```\n\nC.\n")
    m = tr.create_manifest(f, tr.date(2026, 6, 29))

    assert [(u["id"], u["kind"]) for u in m["units"]] == [
        ("thesis-1", "thesis"), ("thesis-2", "watch"), ("new-thesis-scan", "scan")]
    assert [r["id"] for r in m["retired"]] == ["old"]
    assert m["retired"][0]["retired_on"] == "2026-06-29"
    assert m["retired"][0]["retired_note"] == "Closed."


def test_watch_prompt_forbids_new_names_and_allows_retirement():
    prompt = tr.build_watch_prompt("preamble", {"title": "T", "body": "B"},
                                   allow_web=False)
    assert "### Indexes" not in prompt and "### Stocks" not in prompt
    assert "Do NOT output an Indexes section" in prompt
    assert "recommend retirement" in prompt
    assert "conviction:" in prompt                     # still yields tracked metadata

    # past-due catalysts still demand structured verdicts, same contract as analysis
    due = [{"date": "2026-06-01", "what": "The event"}]
    with_due = tr.build_watch_prompt("p", {"title": "T", "body": "B"}, False,
                                     prior_context="CONTINUITY — ...", past_cats=due)
    assert "catalyst_outcomes" in with_due and "for | against | mixed | pending" in with_due


# ── residual mode ──────────────────────────────────────────────────────────

def test_residual_mode_rewrites_the_job_and_names_the_spent():
    thesis = {"title": "T", "body": "B", "mode": "residual",
              "spent": ["SNOW", "DDOG"]}
    prompt = tr.build_analysis_prompt("preamble", thesis, allow_web=False)

    assert "RESIDUAL MODE" in prompt
    assert "largely priced in already" in prompt
    assert "do NOT put them forward again: SNOW, DDOG" in prompt
    assert "why it has not moved yet" in prompt
    assert "if the residual is empty, say that plainly" in prompt
    # it augments the normal pass rather than replacing it
    assert "### For" in prompt and "### Stocks" in prompt


def test_standard_mode_carries_no_residual_block():
    prompt = tr.build_analysis_prompt("preamble", {"title": "T", "body": "B"},
                                      allow_web=False)
    assert "RESIDUAL MODE" not in prompt
    # a thesis dict from a pre-schema caller has no mode key at all
    assert "RESIDUAL" not in tr.build_analysis_prompt(
        "p", {"title": "T", "body": "B", "mode": "standard"}, allow_web=False)


def test_residual_mode_without_a_spent_list_still_reframes():
    prompt = tr.build_analysis_prompt("p", {"title": "T", "body": "B",
                                            "mode": "residual", "spent": []},
                                      allow_web=False)
    assert "RESIDUAL MODE" in prompt
    assert "considers these names spent" not in prompt   # no empty list dangling


def test_warn_spent_suggestions_logs_only_a_real_reappearance(capsys):
    thesis = {"spent": ["SNOW", "DDOG"]}
    tr.warn_spent_suggestions(thesis, ["MDB", "ESTC"])
    assert capsys.readouterr().out == ""

    tr.warn_spent_suggestions(thesis, ["MDB", "snow"])       # case-insensitive
    out = capsys.readouterr().out
    assert "SNOW" in out and "listed spent" in out
    assert "DDOG" not in out

    tr.warn_spent_suggestions({}, ["SNOW"])                  # no spent list
    assert capsys.readouterr().out == ""


def test_residual_section_carries_a_badge(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)

    sections, records = tr.compute_and_render(
        [{**_result(), "mode": "residual"}], "2026-06-08")
    assert "⌕ **Residual**" in sections[0]
    assert records[0]["mode"] == "residual"

    plain, plain_recs = tr.compute_and_render([_result()], "2026-06-08")
    assert "Residual" not in plain[0]
    assert plain_recs[0]["mode"] == "standard"

    # watch wins the badge slot — a watched thesis suggests nothing either way
    watched, _ = tr.compute_and_render(
        [{**_result(), "mode": "residual", "status": "watch"}], "2026-06-08")
    assert "◔ **Watch**" in watched[0] and "Residual" not in watched[0]


# ── analysis prompt: the slim format ───────────────────────────────────────

def test_analysis_prompt_asks_for_the_slim_format():
    prompt = tr.build_analysis_prompt("pre", {"title": "T", "body": "B"}, allow_web=False)
    order = [prompt.index(h) for h in ("### For", "### Against", "### Indexes",
                                       "### Stocks", "### Notes")]
    assert order == sorted(order)
    assert "Steel man" not in prompt and "Devil" not in prompt
    assert "1-2 bullets, each at most 30 words" in prompt
    assert "give one bullet" in prompt
    assert "1-3 total" in prompt and "2-5 total" in prompt
    assert "at most 15 words each" in prompt and "`**TICKER**: reason.`" in prompt
    assert "### Since last week" not in prompt            # only with prior context
    assert "Do NOT output any portfolio, position sizing, scenario or trigger content" in prompt
    assert "second pass" not in prompt
    # the machine-parsed pieces are unchanged
    assert "upside: [TICKER1, TICKER2]" in prompt and "downside: [TICKER3]" in prompt
    assert "conviction: 3" in prompt and "conviction_note" in prompt


def test_analysis_prompt_since_last_week_is_short_and_only_with_prior_context():
    prompt = tr.build_analysis_prompt("", {"title": "T", "body": "B"}, allow_web=False,
                                      prior_context="CONTINUITY — prior take")
    assert prompt.index("### Since last week") < prompt.index("### For")
    assert "2-3 bullets, numbers and dates only" in prompt


# ── Foreign tickers, currencies and price grounding ─────────────────────────

def test_extract_tickers_accepts_digit_led_foreign_symbols_only_with_a_suffix():
    found = tr.extract_tickers_from_response(
        '```yaml\nupside: [6324.T, 300124.SZ, 277810.KQ, 0700.HK]\n'
        'downside: ["2026-12-21", "3.5", "2027", NVDA]\n```')
    assert found == ["6324.T", "300124.SZ", "277810.KQ", "0700.HK", "NVDA"]


def test_fmt_price_uses_the_listing_currency():
    assert tr._fmt_price("NVO", 38.49) == "$38.49"
    assert tr._fmt_price("BRK.B", 500) == "$500.00"
    assert tr._fmt_price("6324.T", 5980) == "5,980.00 JPY"
    assert tr._fmt_price("VWS.CO", 165.3) == "165.30 DKK"
    assert "$" not in tr._fmt_price("ABC.XX", 10)


def test_yf_history_drops_the_unfinished_session(monkeypatch):
    import pandas as pd
    df = pd.DataFrame({"Close": [10.0, 11.0, float("nan")]},
                      index=pd.to_datetime(["2026-12-21", "2026-12-22", "2026-12-23"]))
    monkeypatch.setattr(tr.yf, "Ticker", lambda t: type("T", (), {
        "history": lambda self, period: df})())
    hist, err = tr._yf_history_1y("6324.T")
    assert err is None and hist["Close"].iloc[-1] == 11.0


CLAIM_PX = {
    "NVO": {"price": 38.49, "chg_1w": -0.05,
            "closes": {"2026-12-16": 39.61, "2026-12-17": 40.21, "2026-12-18": 38.49}},
    "LLY": {"price": 1316.2, "chg_1w": -0.04, "closes": {"2026-12-18": 1316.2}},
}


@pytest.mark.parametrize("text", [
    "NVO was about +3.5% to $40.99 on 12-18.",
    "NVO rose 3.5% to $40.99 on 2026-12-18.",
    "NVO rose 3.5% to $40.99 on Dec 18.",
    # verbatim from the 2026-12-21 report: "US" must not be taken as the ticker
    "US launch is early January 2027. NVO was about +3.5% to $40.99 on 12-18.",
    "LLY fell 4%, NVO rose 3.5% to $40.99 on 12-18.",
])
def test_price_claim_that_contradicts_the_close_is_flagged(text):
    [warning] = tr.check_price_claims(text, CLAIM_PX)
    assert "$40.99" in warning and "$38.49 on 2026-12-18" in warning


@pytest.mark.parametrize("text", [
    "[LLY fell 4.35% for the week to $1,315](https://x.test/a).",   # right
    "NVO rose 1.5% to $40.20 on 12-17.",                            # right for that day
    "NVO rose 3.5% to $40.99 on 11-02.",                            # no data for that day
    "LLY up 2% as Morgan Stanley raised its target 5% to $1,795.",  # analyst target
    "LLY cut its list price 50% to $299.",                          # product price
    "ZZZ fell 9% to $4.00 on 12-18.",                               # unpriced name
    "NVO +2%, ZZZ -9% to $30.00 on 12-18.",                         # someone else's price
    "NVO sales +39% to $24.4B on volume.",                          # company figure
    "NVO slipped 1%. A rival fell 9% to $30.00 on 12-18.",          # next sentence
])
def test_price_claims_left_alone(text):
    assert tr.check_price_claims(text, CLAIM_PX) == []


def test_price_warning_lands_under_the_names_table():
    text = ("### Since last week\n- NVO was +3.5% to $40.99 on 12-18.\n\n"
            "### Stocks\n```yaml\nupside: [NVO]\n```\n")
    out = tr.render_names_to_watch(text, CLAIM_PX)
    assert out.index("| NVO | up | $38.49 |") < out.index("Price check")


def test_prior_tickers_prefers_the_record_then_reads_the_old_report(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    (tmp_path / "2026-12-21_research.md").write_text(
        "## Thesis: Robots\n\n| Ticker | Side | Price |\n|---|---|---|\n"
        "| BOTZ | up | $1 |\n| 6324.T | up | — |\n\n---\n\n"
        "## Thesis: Other\n\n| XYZ | up | $1 |\n", encoding="utf-8")
    assert tr.prior_tickers(("2026-12-21", {"title": "Robots"})) == ["BOTZ", "6324.T"]
    assert tr.prior_tickers(("2026-12-21", {"title": "Robots", "tickers": ["A"]})) == ["A"]
    assert tr.prior_tickers(("2026-12-14", {"title": "Robots"})) == []
    assert tr.prior_tickers(None) == []


def test_price_context_lists_closes_and_survives_an_outage(monkeypatch):
    monkeypatch.setattr(tr, "enrich_tickers", lambda ts: CLAIM_PX)
    block = tr.build_price_context(["NVO", "MISSING"])
    assert "2026-12-18 38.49" in block and "MISSING" not in block

    def boom(ts):
        raise RuntimeError("down")
    monkeypatch.setattr(tr, "enrich_tickers", boom)
    assert tr.build_price_context(["NVO"]) == ""


# ── At a glance ─────────────────────────────────────────────────────────────

def _glance_rec(title="Iran — long subtitle", **kw):
    return {"title": title, "status": "active", "conviction": 2, "prior_conviction": 3,
            "conviction_note": "slipping", "low_conviction_weeks": 1,
            "catalysts": [{"date": "2026-12-29", "what": "at the edge"}], **kw}


def test_glance_shows_conviction_moves_and_only_the_next_14_days():
    rec = _glance_rec(catalysts=[
        {"date": "2026-12-30", "what": "too far"}, {"date": "2026-12-29", "what": "at the edge"},
        {"date": "2026-12-15", "what": "today"}, {"date": "2026-12-14", "what": "past"},
        {"date": "soon", "what": "undated"}])
    out = tr.render_at_a_glance([rec], [], [], "2026-12-15")
    assert "- **Iran:** 2/5 ↓ — slipping" in out
    assert out.index("**Tue Dec 15** · Iran: today") < out.index("**Tue Dec 29** · Iran: at the edge")
    assert not any(x in out for x in ("too far", "past", "undated"))
    assert "### Needs a decision\n- Nothing this week." in out


def test_glance_asks_for_a_decision_on_stalled_or_spent_theses_but_not_watched_ones():
    stalled = _glance_rec("Stalled", low_conviction_weeks=4)
    spent = _glance_rec("Spent", catalysts=[])
    parked = _glance_rec("Parked", status="watch", low_conviction_weeks=9, catalysts=[])
    decide = tr.render_at_a_glance([stalled, spent, parked], [], [{"title": "Big idea — why"}],
                                   "2026-12-15").split("### Needs a decision")[1]
    assert "**Stalled:** conviction has been 2 or lower for 4 reports in a row" in decide
    assert "**Spent:** no upcoming catalysts" in decide
    assert "Parked" not in decide.split("### Next")[0]
    assert "pass on:** Big idea\n" in decide


def test_glance_covers_topics_missing_theses_and_price_warnings():
    def topic(title, changed, items=(), **kw):
        return {"title": title, "meta": {"changed": changed, "items": list(items)}, **kw}
    out = tr.render_at_a_glance(
        [_glance_rec()],
        [topic("Health", True, [{"headline": "UK report"}, {"headline": "b"}]),
         topic("Quiet", False), topic("Broken", False, failed=True),
         topic("Condos", True, [{"headline": "x"}] * 3, extra={"listings": []})],
        [], "2026-12-15", ["Lost thesis"], ["text\n> ⚠ **Price check:** off"])
    assert "- **Health:** UK report (+1 more)" in out
    assert "- **Condos:** 3 new on the shortlist" in out
    assert "- **Broken:** ⚠ research failed" in out
    assert "- **Lost thesis:** ⚠ not researched" in out
    assert "_No real updates: Quiet_" in out
    assert "a price in this section looks wrong" in out
    assert tr.render_at_a_glance([], [], [], "2026-12-15") is None


def test_short_title_drops_the_subtitle_and_cuts_at_a_word():
    assert tr._short_title("Prohibition Unwind — Legalization is inevitable") == "Prohibition Unwind"
    assert tr._short_title("GLP-1 Market Size Is Massively Underpriced Across the Chain") == (
        "GLP-1 Market Size Is Massively Underpriced…")


def test_glance_caps_a_crowded_fortnight():
    cats = [{"date": "2026-12-16", "what": f"e{i}"} for i in range(11)]
    out = tr.render_at_a_glance([_glance_rec(catalysts=cats)], [], [], "2026-12-15")
    assert out.count("**Wed Dec 16**") == 8 and "and 3 more" in out


def test_low_conviction_streak_breaks_on_recovery_and_on_a_reframe(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    for day, conv, ver in (("01", 2, 1), ("08", 3, 1), ("15", 2, 1), ("22", 1, 1)):
        (tmp_path / f"2026-06-{day}_research.json").write_text(json.dumps(
            {"theses": [{"key": "t", "conviction": conv, "version": ver}]}), encoding="utf-8")
    assert tr.low_conviction_weeks("t", 2, 1, "2026-06-29") == 3
    assert tr.low_conviction_weeks("t", 2, 2, "2026-06-29") == 1    # just amended
    assert tr.low_conviction_weeks("t", 3, 1, "2026-06-29") == 0
    assert tr.low_conviction_weeks("t", None, 1, "2026-06-29") == 0
