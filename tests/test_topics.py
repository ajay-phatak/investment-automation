"""Tests for research topics (`## Topic:` sections): parsing, prompt, meta block,
rendering, sidecar history, and the weekend-batch manifest flow. No network, no
real Claude calls — call_claude is always mocked."""

import argparse
import json

import pytest

import thesis_research as tr


def _file(tmp_path, text, name="theses.md"):
    f = tmp_path / name
    f.write_text(text, encoding="utf-8")
    return f


MIXED = (
    "Strategy preamble about tickers.\n\n"
    "## Thesis: First thesis\n\nThesis one body.\n\n"
    "## Topic: Battery tech\n\n```yaml\nid: batteries\naliases: [old-batt]\n```\n\n"
    "Care about solid-state progress.\n\n"
    "## Thesis: Second thesis\n\nThesis two body.\n\n"
    "## Topic: Retired topic\n\n```yaml\nstatus: retired\n```\n\nGone.\n"
)

TOPIC_RESPONSE = (
    "#### What changed this week\n"
    "- A pilot line opened. [Outlet](https://example.com/a)\n\n"
    "#### Sources & detail\n"
    "Detail paragraph. NVDA is a ticker-looking string that must not be extracted.\n\n"
    "```yaml\nchanged: true\nitems:\n"
    "  - headline: Pilot line opened\n    date: 2026-06-10\n    url: https://example.com/a\n```\n"
)


# ── parsing ─────────────────────────────────────────────────────────────────

def test_topic_after_thesis_does_not_leak_either_way(tmp_path):
    pre, theses, topics = tr.parse_research_file(_file(tmp_path, MIXED))
    assert pre == "Strategy preamble about tickers."
    assert [t["title"] for t in theses] == ["First thesis", "Second thesis"]
    assert theses[0]["body"] == "Thesis one body."
    assert "solid-state" not in theses[0]["body"]
    assert theses[1]["body"] == "Thesis two body."
    assert "Gone" not in theses[1]["body"]
    assert [t["title"] for t in topics] == ["Battery tech", "Retired topic"]
    assert topics[0]["body"] == "Care about solid-state progress."
    assert topics[0]["id"] == "batteries" and topics[0]["aliases"] == ["old-batt"]
    assert topics[1]["status"] == "retired" and topics[1]["id"] == "retired-topic"


def test_preamble_ends_at_first_topic_heading(tmp_path):
    f = _file(tmp_path, "Pre.\n\n## Topic: T\n\nBody.\n\n## Thesis: Th\n\nB.\n")
    pre, theses, topics = tr.parse_research_file(f)
    assert pre == "Pre."
    assert len(theses) == 1 and len(topics) == 1


def test_parse_theses_wrapper_drops_topics(tmp_path):
    pre, theses = tr.parse_theses(_file(tmp_path, MIXED))
    assert len(theses) == 2
    with pytest.raises(ValueError):
        tr.parse_theses(_file(tmp_path, "just words\n", "x.md"))


def test_topics_only_file_is_valid(tmp_path):
    _, theses, topics = tr.parse_research_file(_file(tmp_path, "## Topic: Only\n\nB.\n"))
    assert theses == [] and len(topics) == 1


def test_topic_watch_status_is_treated_as_active(tmp_path, capsys):
    _, _, topics = tr.parse_research_file(
        _file(tmp_path, "## Topic: W\n\n```yaml\nstatus: watch\n```\n\nB.\n"))
    assert topics[0]["status"] == "active"
    assert "treating as active" in capsys.readouterr().out


# ── prompt ──────────────────────────────────────────────────────────────────

def test_topic_prompt_window_bar_and_no_investment_context():
    topic = {"title": "Battery tech", "body": "Care about X."}
    p = tr.build_topic_prompt(topic, True, "2026-06-15")
    assert "2026-06-08" in p and "2026-06-15" in p
    assert "WebSearch" in p
    assert "Care about X." in p
    assert tr.TOPIC_NO_UPDATES in p and tr.TOPIC_NO_SOURCES in p
    assert "Padding" in p
    assert "NEVER invent" in p
    assert "Strategy Context" not in p and "mock portfolio" not in p.lower()
    assert "changed:" in p
    assert "LAST WEEK" not in p
    assert "DISABLED" in tr.build_topic_prompt(topic, False, "2026-06-15")


def test_topic_prompt_threads_in_prior_items():
    prior = ("2026-06-08", {"items": [{"headline": "Old thing", "date": "2026-06-05",
                                       "url": "https://example.com/old"}]})
    p = tr.build_topic_prompt({"title": "T", "body": ""}, True, "2026-06-15", prior)
    assert "LAST WEEK'S REPORT (2026-06-08)" in p
    assert "Old thing" in p and "https://example.com/old" in p
    assert "Do NOT report any of these again" in p


# ── meta block ──────────────────────────────────────────────────────────────

def test_split_topic_block_strips_and_parses():
    meta, cleaned = tr.split_topic_block(TOPIC_RESPONSE)
    assert meta["changed"] is True and meta["items"][0]["headline"] == "Pilot line opened"
    assert "```" not in cleaned and "changed: true" not in cleaned
    assert cleaned.endswith("must not be extracted.")


def test_split_topic_block_missing_or_unrelated_yaml():
    meta, cleaned = tr.split_topic_block("No block here.")
    assert meta is None and cleaned == "No block here."
    meta, cleaned = tr.split_topic_block("x\n```yaml\nconviction: 3\n```\n")
    assert meta is None and "conviction" in cleaned


def test_normalize_topic_meta():
    assert tr.normalize_topic_meta(None) == {"changed": False, "items": []}
    out = tr.normalize_topic_meta({"changed": False, "items": [{"headline": "x"}]})
    assert out == {"changed": False, "items": []}
    out = tr.normalize_topic_meta({"changed": "true", "items": [{"headline": "x", "date": "d"},
                                                                "junk"]})
    assert out["changed"] is True and out["items"] == [{"headline": "x", "date": "d", "url": ""}]


# ── rendering ───────────────────────────────────────────────────────────────

def test_render_topic_with_updates_and_no_updates():
    t = {"id": "b", "title": "Battery tech", "aliases": []}
    res = tr.make_topic_result(t, TOPIC_RESPONSE)
    sec = tr.render_topic_section(res)
    assert sec.startswith("### Battery tech\n\n#### What changed this week")
    assert "#### Sources & detail" in sec and "```" not in sec

    quiet = tr.make_topic_result(t, "#### What changed this week\nNo real updates.\n\n"
                                    "#### Sources & detail\nNothing new to source this week.\n\n"
                                    "```yaml\nchanged: false\nitems: []\n```")
    assert quiet["meta"] == {"changed": False, "items": []}
    assert "No real updates." in tr.render_topic_section(quiet)

    # a model that forgot the headings still yields the stable layout
    bare = tr.make_topic_result(t, "No real updates.")
    text = tr.render_topic_section(bare)
    assert "#### What changed this week" in text and "#### Sources & detail" in text


def test_failed_topic_renders_a_note_not_a_crash():
    res = tr.make_topic_result({"id": "b", "title": "Battery tech"}, None, "call failed")
    sec = tr.render_topic_section(res)
    assert "Battery tech" in sec and "Research failed this week" in sec
    assert tr.build_topic_records([res], "2026-06-15") == {}   # nothing recorded


def test_research_updates_section_absent_without_topics():
    assert tr.render_research_updates([]) is None
    res = tr.make_topic_result({"id": "b", "title": "B"}, TOPIC_RESPONSE)
    assert tr.render_research_updates([res]).startswith("## Research Updates\n\n### B")


# ── sidecar history ─────────────────────────────────────────────────────────

def test_topic_records_roundtrip_and_old_sidecars_load(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    t = {"id": "batteries", "aliases": ["old-batt"], "title": "Battery tech"}
    res = tr.make_topic_result(t, TOPIC_RESPONSE)
    tr.write_sidecar("2026-06-08", [], [], tr.build_topic_records([res], "2026-06-08"))
    # a pre-topics sidecar (no "topics" key) alongside it
    (tmp_path / "2026-06-01_research.json").write_text(
        json.dumps({"theses": [{"key": "x"}]}), encoding="utf-8")

    date_, rec = tr.load_prior_topic(["batteries"], "2026-06-15")
    assert date_ == "2026-06-08" and rec["changed"] is True
    assert rec["items"][0]["url"] == "https://example.com/a"
    # alias lookup, and the thesis loader ignores topic records entirely
    assert tr.load_prior_topic(["nope", "batteries"], "2026-06-15")[0] == "2026-06-08"
    assert tr.load_prior_topic(["batteries"], "2026-06-08") is None
    assert tr.load_prior_state("batteries", "2026-06-15") is None
    assert tr.load_scan_suggestions("2026-06-15") == []


# ── manifest / batch flow ───────────────────────────────────────────────────

def test_manifest_has_topic_units_and_scan_last(tmp_path):
    m = tr.create_manifest(_file(tmp_path, MIXED), tr.date(2026, 6, 15))
    assert [(u["id"], u["kind"]) for u in m["units"]] == [
        ("thesis-1", "thesis"), ("thesis-2", "thesis"),
        ("topic-1", "topic"), ("new-thesis-scan", "scan")]
    assert "topic" not in tr.THESIS_KINDS
    topic_unit = m["units"][2]
    assert topic_unit["topic"]["id"] == "batteries" and topic_unit["title"] == "Battery tech"
    assert tr.unit_topic(topic_unit)["aliases"] == ["old-batt"]
    # retired topic: no unit
    assert all(u["title"] != "Retired topic" for u in m["units"])

    m2 = tr.create_manifest(_file(tmp_path, MIXED), tr.date(2026, 6, 15), include_topics=False)
    assert all(u["kind"] != "topic" for u in m2["units"])


@pytest.fixture
def batch_env(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    monkeypatch.setattr(tr, "REPORTS_DIR", reports)
    monkeypatch.setattr(tr, "PARTIAL_DIR", reports / "partial")
    monkeypatch.setattr(tr, "ARCHIVE_DIR", reports / "partial" / "archive")
    monkeypatch.setattr(tr, "upcoming_monday", lambda d=None: tr.date(2026, 6, 15))
    monkeypatch.setattr(tr, "enrich_tickers", lambda tickers: {})
    monkeypatch.setattr(tr, "token_countdown_line", lambda: "")
    monkeypatch.setattr(tr, "token_expiry", lambda: (None, None))
    monkeypatch.setattr(tr, "OBSIDIAN_VAULT_DIR", None)
    theses = _file(tmp_path, "Pre.\n\n## Thesis: Only thesis\n\nBody.\n\n"
                             "## Topic: Battery tech\n\n```yaml\nid: batteries\n```\n\nCare.\n")
    args = argparse.Namespace(theses=str(theses), no_web=False, test=False,
                              skip_topics=False)
    return reports, args


def test_batch_researches_topic_unit_and_assembles_report(batch_env, monkeypatch):
    reports, args = batch_env
    prompts = []

    def fake_claude(prompt, allow_web=True):
        prompts.append(prompt)
        if "TOPIC: Battery tech" in prompt:
            return TOPIC_RESPONSE
        return "### Steel man\nx\n\n```yaml\nconviction: 3\ndirection: up\n```\n"

    monkeypatch.setattr(tr, "call_claude", fake_claude)
    # a ticker-looking word in the topic text must never reach extraction
    monkeypatch.setattr(tr, "extract_tickers_from_response",
                        lambda text: pytest.fail("extraction applied to topic or scan output")
                        if "ticker-looking" in text else [])
    for _ in range(3):   # thesis, topic, scan -> last slot assembles
        tr.run_research_next(args)

    assert len(prompts) == 3
    topic_prompt = next(p for p in prompts if "TOPIC: Battery tech" in p)
    assert "Pre." not in topic_prompt                      # no strategy preamble
    report = (reports / "2026-06-15_research.md").read_text(encoding="utf-8")
    assert report.startswith("# Weekly Research — 2026-06-15")
    assert report.index("## At a glance") < report.index("## Research Updates")
    assert report.index("## Research Updates") < report.index("## Thesis: Only thesis")
    assert "### Battery tech\n\n#### What changed this week" in report
    assert "changed: true" not in report

    side = json.loads((reports / "2026-06-15_research.json").read_text(encoding="utf-8"))
    assert side["topics"]["batteries"]["changed"] is True
    assert [t["key"] for t in side["theses"]] == ["only-thesis"]
    assert (reports / "partial" / "archive" / "batch_2026-06-15.json").exists()


def test_failed_topic_call_stays_pending_then_retries(batch_env, monkeypatch):
    reports, args = batch_env
    state = {"fail": True}

    def fake_claude(prompt, allow_web=True):
        if "TOPIC: Battery tech" in prompt:
            if state["fail"]:
                raise RuntimeError("boom")
            return TOPIC_RESPONSE
        return "### Steel man\nx\n```yaml\nconviction: 3\n```\n"

    monkeypatch.setattr(tr, "call_claude", fake_claude)
    tr.run_research_next(args)                       # thesis
    with pytest.raises(SystemExit):
        tr.run_research_next(args)                   # topic fails
    mpath = tr.manifest_path(tr.date(2026, 6, 15))
    m = tr.load_manifest(mpath)
    topic = next(u for u in m["units"] if u["kind"] == "topic")
    assert topic["status"] == "pending" and topic["attempts"] == 1

    state["fail"] = False
    tr.run_research_next(args)                       # retried, succeeds
    assert tr.load_manifest(mpath)["units"][1]["status"] == "done"


def test_assemble_with_unfinished_topic_shows_failure_note(batch_env, monkeypatch):
    reports, args = batch_env
    monkeypatch.setattr(tr, "call_claude", lambda p, allow_web=True: "x")
    m = tr.create_manifest(Path_(args.theses), tr.date(2026, 6, 15))
    tr.save_manifest(tr.manifest_path(tr.date(2026, 6, 15)), m)
    tr.run_assemble(args)
    report = (reports / "2026-06-15_research.md").read_text(encoding="utf-8")
    assert "## Research Updates" in report and "Research failed this week" in report
    side = json.loads((reports / "2026-06-15_research.json").read_text(encoding="utf-8"))
    assert side["topics"] == {}


def Path_(p):
    from pathlib import Path
    return Path(p)


def test_no_topics_report_is_unchanged_apart_from_h1(batch_env, monkeypatch, tmp_path):
    reports, args = batch_env
    args.theses = str(_file(tmp_path, "Pre.\n\n## Thesis: Solo\n\nB.\n", "solo.md"))
    monkeypatch.setattr(tr, "call_claude",
                        lambda p, allow_web=True: "### Steel man\nx\n```yaml\nconviction: 3\n```\n")
    tr.run_research_next(args)
    tr.run_research_next(args)
    report = (reports / "2026-06-15_research.md").read_text(encoding="utf-8")
    assert report.startswith("# Weekly Research — 2026-06-15")
    assert "Research Updates" not in report


def _run_args(theses, **kw):
    base = dict(theses=str(theses), thesis=None, no_web=False, test=False,
                skip_new_thesis_scan=True, skip_topics=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_full_run_researches_topics_and_filter_and_skip(batch_env, monkeypatch, tmp_path):
    reports, args = batch_env
    calls = []

    def fake_claude(prompt, allow_web=True):
        calls.append(prompt)
        if "TOPIC: Battery tech" in prompt:
            return TOPIC_RESPONSE
        return "### Steel man\nx\n```yaml\nconviction: 3\n```\n"

    monkeypatch.setattr(tr, "call_claude", fake_claude)
    report = tr.run(_run_args(args.theses))
    assert "## Research Updates" in report and report.startswith("# Weekly Research")
    assert sum("TOPIC: Battery tech" in c for c in calls) == 1

    calls.clear()
    report = tr.run(_run_args(args.theses, skip_topics=True))
    assert "Research Updates" not in report
    assert not any("TOPIC:" in c for c in calls)

    calls.clear()                      # --thesis filter also filters topics by title
    report = tr.run(_run_args(args.theses, thesis="battery", test=True))
    assert "### Battery tech" in report and "## Thesis: Only thesis" not in report
    assert len(calls) == 1


# ── assembling the slim report, including pre-slim unit files ──────────────

OLD_UNIT_ANALYSIS = (
    "### Steel man (best arguments FOR the thesis)\n- strong\n\n"
    "### Devil's advocate (best arguments AGAINST the thesis)\n- weak\n\n"
    "### Indexes\n\n```yaml\nupside: [SMH]\ndownside: []\n```\n\n"
    "### Notes\n**SMH**: semis ride the cycle.\n\n"
    "```yaml\nconviction: 4\ndirection: up\nconviction_note: \"firming\"\n"
    "catalysts:\n  - {date: 2026-07-15, what: \"earnings\"}\n```\n")

OLD_UNIT_PORTFOLIO = (
    "### Mock Portfolio (~$5,000 hypothetical)\n\n"
    "| Ticker | Role | Shares | Price | Allocation | Weight | Rationale |\n"
    "|---|---|---|---|---|---|---|\n| SMH | core | 20 | $250.00 | $5,000 | 100% | anchor |\n\n"
    "### Scenario Matrix\n| a | b | c |\n|---|---|---|\n\n### Trigger Logic\nAdd on dips.\n")

SUGGESTIONS_RESPONSE = (
    "## Research suggestions\n\n### Topic: Fusion pilots\n\n**Why you'd care:** x\n\n"
    "**Why now:** y\n\n```markdown\n## Topic: Fusion pilots\n\n```yaml\nid: fusion\n"
    "status: active\n```\n\nWatch confinement results.\n```\n")


def test_assemble_ignores_portfolio_response_from_an_old_unit_file(batch_env, monkeypatch):
    reports, args = batch_env
    monkeypatch.setattr(tr, "enrich_tickers", lambda tickers: {
        "SMH": {"price": 250.0, "low_52w": 150.0, "high_52w": 260.0, "chg_1w": 0.031}})
    m = tr.create_manifest(Path_(args.theses), tr.date(2026, 6, 15))
    for u in m["units"]:
        u["status"], u["researched_at"] = "done", "2026-06-13T10:00:00-04:00"
        if u["kind"] == "thesis":
            u["analysis_response"] = OLD_UNIT_ANALYSIS
            u["portfolio_response"] = OLD_UNIT_PORTFOLIO      # written by the old two-pass flow
        elif u["kind"] == "topic":
            u["raw_response"] = TOPIC_RESPONSE
        else:
            u["raw_response"] = SUGGESTIONS_RESPONSE
    tr.save_manifest(tr.manifest_path(tr.date(2026, 6, 15)), m)

    tr.run_assemble(args)

    report = (reports / "2026-06-15_research.md").read_text(encoding="utf-8")
    for gone in ("Mock Portfolio", "Scenario Matrix", "Trigger Logic", "Portfolio performance",
                 "Calibration"):
        assert gone not in report
    # thesis section: conviction under the heading, names table, next catalyst last
    sec = report.split("## Thesis: Only thesis\n\n")[1].split("\n\n---")[0]
    assert sec.startswith("**Conviction 4/5** — firming")
    assert "| SMH | up | $250.00 | +3.1% | semis ride the cycle. |" in sec
    assert sec.rstrip().endswith("**Next catalyst:** 2026-07-15 — earnings")
    assert report.index("## Thesis: Only thesis") < report.index("## Research suggestions")
    assert report.index("## Research suggestions\n") < report.index("## Catalyst Calendar")

    side = json.loads((reports / "2026-06-15_research.json").read_text(encoding="utf-8"))
    assert "holdings" not in side["theses"][0] and "equity_index" not in side["theses"][0]
    assert side["scan_suggestions"] == [
        {"key": "fusion-pilots", "title": "Fusion pilots", "kind": "topic",
         "date": "2026-06-15"}]


def test_unfinished_suggestions_unit_gets_the_new_heading(batch_env):
    reports, args = batch_env
    m = tr.create_manifest(Path_(args.theses), tr.date(2026, 6, 15))
    tr.save_manifest(tr.manifest_path(tr.date(2026, 6, 15)), m)
    tr.run_assemble(args)
    report = (reports / "2026-06-15_research.md").read_text(encoding="utf-8")
    assert "## Research suggestions\n\n> ⚠ Not researched this batch" in report
    assert "Suggested new theses" not in report


def test_suggestions_prompt_for_a_batch_sees_theses_and_topics(batch_env, monkeypatch):
    reports, args = batch_env
    prompts = []

    def fake_claude(prompt, allow_web=True):
        prompts.append(prompt)
        if "TOPIC: Battery tech" in prompt:
            return TOPIC_RESPONSE
        if "## Research suggestions" in prompt:
            return SUGGESTIONS_RESPONSE
        return "### For\n- x\n\n```yaml\nconviction: 3\n```\n"

    monkeypatch.setattr(tr, "call_claude", fake_claude)
    for _ in range(3):
        tr.run_research_next(args)
    suggest = prompts[-1]
    assert "- Only thesis — Body." in suggest
    assert "- Battery tech — Care." in suggest


def test_full_run_makes_one_call_per_thesis_plus_suggestions(batch_env, monkeypatch):
    reports, args = batch_env
    calls = []
    monkeypatch.setattr(tr, "enrich_tickers", lambda tickers: {
        t: {"price": 10.0, "low_52w": 5.0, "high_52w": 12.0, "chg_1w": 0.01} for t in tickers})

    def fake_claude(prompt, allow_web=True):
        calls.append(prompt)
        if "TOPIC: Battery tech" in prompt:
            return TOPIC_RESPONSE
        if "## Research suggestions" in prompt:
            return SUGGESTIONS_RESPONSE
        return OLD_UNIT_ANALYSIS

    monkeypatch.setattr(tr, "call_claude", fake_claude)
    report = tr.run(_run_args(args.theses, skip_new_thesis_scan=False, test=True))
    assert len(calls) == 3                                # thesis, topic, suggestions
    assert "- Battery tech — Care." in calls[-1]          # topics reach the suggestions pass
    assert "| SMH | up | $10.00 | +1.0% | semis ride the cycle. |" in report
    assert report.rstrip().endswith("Watch confinement results.\n```")  # suggestions last
    assert "Portfolio" not in report


def test_weekend_batch_prices_last_weeks_names_and_stores_this_weeks(batch_env, monkeypatch):
    reports, args = batch_env
    reports.mkdir(parents=True)
    (reports / "2026-06-08_research.json").write_text(json.dumps({"theses": [
        {"key": "only-thesis", "title": "Only thesis", "conviction": 3,
         "tickers": ["NVDA"]}]}), encoding="utf-8")
    monkeypatch.setattr(tr, "enrich_tickers", lambda tickers: {
        t: {"price": 10.0, "chg_1w": 0.01, "closes": {"2026-06-12": 10.0}} for t in tickers})
    prompts = []

    def fake_claude(prompt, allow_web=True):
        prompts.append(prompt)
        if "TOPIC: Battery tech" in prompt:
            return TOPIC_RESPONSE
        return SUGGESTIONS_RESPONSE if "## Research suggestions" in prompt else OLD_UNIT_ANALYSIS

    monkeypatch.setattr(tr, "call_claude", fake_claude)
    for _ in range(3):
        tr.run_research_next(args)
    assert "- NVDA: $10.00, 1w +1.0% (daily closes: 2026-06-12 10.00)" in prompts[0]
    side = json.loads((reports / "2026-06-15_research.json").read_text(encoding="utf-8"))
    assert side["theses"][0]["tickers"] == ["SMH"]
