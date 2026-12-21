"""Tests for listings topics (`mode: listings`). No network, no real Claude calls."""

import json

import pytest

import thesis_research as tr

TOPIC = {"id": "homes", "aliases": [], "title": "Home search", "body": "2BR please.",
         "status": "active", "mode": "listings"}


def _unit(**kw):
    base = {"address": "123 Example St", "unit": "4B", "building": "The Example",
            "area": "Midtown", "price": 1_500_000, "beds_baths": "2BR/2BA", "sqft": 1000,
            "common_charges": 1000, "taxes": 500, "status": "active",
            "url": "https://example.com/4b", "why": "Cheap per foot.", "to_confirm": None}
    return {**base, **kw}


def _raw(listings, buildings=()):
    return "```json\n" + json.dumps({"listings": listings, "buildings": list(buildings)}) + "\n```"


@pytest.fixture
def reports(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "REPORTS_DIR", tmp_path)
    return tmp_path


def _week(raw, day):
    res = tr.make_topic_result(TOPIC, raw, report_date=day)
    tr.write_sidecar(day, [], [], tr.build_topic_records([res], day))
    return res


def test_mode_parses_and_survives_the_manifest(tmp_path, capsys):
    f = tmp_path / "t.md"
    f.write_text("## Topic: A\n\n```yaml\nmode: listings\n```\n\nB.\n\n## Topic: C\n\nD.\n\n"
                 "## Topic: E\n\n```yaml\nmode: residual\n```\n\nF.\n", encoding="utf-8")
    _, _, topics = tr.parse_research_file(f)
    assert [t["mode"] for t in topics] == ["listings", "standard", "standard"]
    assert "unknown thesis mode 'residual'" in capsys.readouterr().out
    units = tr.create_manifest(f, tr.date(2026, 6, 15))["units"]
    assert tr.unit_topic(units[0])["mode"] == "listings"
    assert tr.unit_topic({"title": "old manifest", "topic": {"id": "x"}})["mode"] == "standard"


def test_to_num():
    assert tr._to_num("$1,395,000") == 1_395_000
    assert tr._to_num("1.4M") == 1_400_000
    assert tr._to_num("$1,300/mo") == 1300
    for bad in (None, "n/a", 0, True, ""):
        assert tr._to_num(bad) is None


def test_prompt_is_not_limited_to_this_weeks_news():
    p = tr.build_listings_prompt(TOPIC, True, "2026-06-15")
    assert "2BR please." in p and "does NOT need to be new this week" in p
    assert "NEVER invent" in p and "ALREADY ON THE SHORTLIST" not in p
    p = tr.build_listings_prompt(TOPIC, True, "2026-06-15", ("2026-06-08", {"listings": [_unit()]}))
    assert "ALREADY ON THE SHORTLIST (as of 2026-06-08)" in p and "$1,500,000" in p


def test_parse_drops_entries_without_a_link_and_duplicates():
    data = tr.parse_listings_response(_raw(
        [_unit(), _unit(), _unit(unit="5C", url="see StreetEasy"), "junk"],
        [{"name": "Tower", "stage": "Launching", "url": "https://example.com/t"},
         {"name": "No link"}]))
    assert [x["unit"] for x in data["listings"]] == ["4B"]
    assert [b["stage"] for b in data["buildings"]] == ["launching"]
    assert tr.parse_listings_response("I couldn't find anything.") is None
    assert tr.parse_listings_response("Here: " + json.dumps({"listings": []}))["listings"] == []


def test_new_price_cut_gone_and_unchecked_across_weeks(reports):
    first = _week(_raw([_unit(), _unit(unit="5C", url="https://example.com/5c"),
                        _unit(unit="6D", url="https://example.com/6d")]), "2026-06-01")
    assert first["text"].count("**New**") == 3
    assert "$1,500 |" in first["text"]                          # $/sq ft computed here
    assert "$1,500 ($1,000 + $500)" in first["text"]

    second = _week(_raw([_unit(unit="#4B", price="$1,425,000"),
                         _unit(unit="5C", url="https://example.com/5c", status="in contract")]),
                   "2026-06-08")
    assert "↓ $75,000 (-5.0%)" in second["text"]
    assert "**Off the list:** 123 Example St #5C (in contract)" in second["text"]
    assert "**Not rechecked this week:** [123 Example St #6D]" in second["text"]

    third = _week(_raw([_unit(price=1_425_000)]), "2026-06-15")
    assert "Since 2026-06-01" in third["text"]
    assert "6D" not in third["text"] and "5C" not in third["text"]
    assert third["extra"]["listings"][0]["first_price"] == 1_500_000


def test_gone_unit_never_on_the_shortlist_is_ignored(reports):
    res = tr.make_topic_result(TOPIC, _raw([_unit(status="sold")]), report_date="2026-06-15")
    assert "No matching units found" in res["text"] and "Off the list" not in res["text"]


def test_missing_figures_and_buildings_render(reports):
    res = tr.make_topic_result(TOPIC, _raw(
        [_unit(sqft=None, taxes=None, status="unconfirmed", to_confirm="washer/dryer")],
        [{"name": "Later", "stage": "planned", "url": "https://example.com/l"},
         {"name": "Now", "stage": "selling", "url": "https://example.com/n",
          "two_bed_pricing": "from $1.4M", "next_step": "Join list"}]), report_date="2026-06-15")
    assert "| ? | ? | $1,000 + ? | Unverified |" in res["text"]
    assert "_Ask about:_ washer/dryer" in res["text"]
    assert res["text"].index("[Now]") < res["text"].index("[Later]")


def test_unusable_response_raises_so_the_slot_retries(reports, monkeypatch):
    monkeypatch.setattr(tr, "call_claude", lambda p, allow_web=True: "Sorry, blocked.")
    with pytest.raises(RuntimeError, match="no usable JSON"):
        tr.call_topic(TOPIC, True, "2026-06-15")
    assert tr.research_topic(TOPIC, True, "2026-06-15")["failed"]
