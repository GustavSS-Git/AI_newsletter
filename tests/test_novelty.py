from __future__ import annotations

import json

import anthropic
import httpx2  # the HTTP client anthropic>=2 depends on (plain httpx is not installed in CI)
import pytest

from newsletter import novelty
from newsletter.llm import Usage
from newsletter.novelty import NoveltyOutput, NoveltyScreen, NoveltyVerdict, build_user_message, previous_stories
from tests.conftest import make_cluster, make_edition, make_item

SEL = dict(n_main=6, threshold=4, brief_max=2, paywalled=[], followup_min=7, headline_only_min=6,
           headline_only_min_publishers=3, brief_min_publishers=2)
CFG = {"pipeline": {"followup_min_score": 7, "novelty_check": True, "novelty_reserve": 6},
       "models": {"triage": "claude-haiku-5-5", "pricing": {}}}


class FakeModel:
    """Stands in for parse_call: returns the given verdict per story id (default 'new')."""

    def __init__(self, verdicts: dict[str, str] | None = None):
        self.verdicts = verdicts or {}
        self.calls: list[list[str]] = []

    def __call__(self, *, user, **_):
        ids = [c["story_id"] for c in json.loads(user)["candidates"]]
        self.calls.append(ids)
        return NoveltyOutput(verdicts=[
            NoveltyVerdict(story_id=i, verdict=self.verdicts.get(i, "new"),
                           matches="" if self.verdicts.get(i, "new") == "new" else "Old headline", reason="t")
            for i in ids])


@pytest.fixture
def fake(monkeypatch):
    def install(verdicts=None):
        f = FakeModel(verdicts)
        monkeypatch.setattr(novelty, "parse_call", f)
        return f
    return install


def screen(previous=None, client=object()):
    return NoveltyScreen([make_edition()] if previous is None else previous, cfg=CFG, client=client, usage=Usage())


def ranked(n=14):
    """Clusters c01..cNN with strictly decreasing importance (c01 = 10)."""
    return [make_cluster(f"c{k:02d}", importance=max(4, 11 - k), n_publishers=3) for k in range(1, n + 1)]


def ids(cs):
    return [c.id for c in cs]


def test_repeat_is_replaced_by_next_best_with_one_call(fake):
    f = fake({"c02": "repeat"})
    sel = screen().select(ranked(), exclude=set(), sel_kwargs=SEL)
    assert sel.lead.id == "c01"
    assert ids(sel.main) == ["c03", "c04", "c05", "c06", "c07"]
    assert len(f.calls) == 1                     # c07 was checked in the same call as a reserve
    assert {"c01", "c02", "c07", "c12"} <= set(f.calls[0])


def test_repeated_lead_moves_everything_up(fake):
    fake({"c01": "repeat", "c03": "repeat"})
    sel = screen().select(ranked(), exclude=set(), sel_kwargs=SEL)
    assert sel.lead.id == "c02"
    assert ids(sel.main) == ["c04", "c05", "c06", "c07", "c08"]


def test_second_call_only_when_reserves_run_out(fake):
    f = fake({f"c{k:02d}": "repeat" for k in range(1, 12)})
    sel = screen().select(ranked(20), exclude=set(), sel_kwargs=SEL)
    assert sel.lead.id == "c12"
    assert len(f.calls) == 2
    assert not set(f.calls[0]) & set(f.calls[1])  # nothing is checked twice


def test_development_needs_followup_score(fake):
    cs = [make_cluster("c01", importance=8, n_publishers=3), make_cluster("c02", importance=6, n_publishers=3),
          make_cluster("c03", importance=5, n_publishers=3)]
    fake({"c01": "development", "c02": "development"})
    sel = screen().select(cs, exclude=set(), sel_kwargs=SEL)
    assert ids(sel.all) == ["c01", "c03"]       # c01 (8 >= 7) stays as a follow-up; c02 (6) dropped
    assert cs[0].novelty["verdict"] == "development"
    assert cs[0].novelty["matches"] == "Old headline"


def test_respects_callers_exclude(fake):
    fake()
    sel = screen().select(ranked(), exclude={"c01"}, sel_kwargs=SEL)
    assert sel.lead.id == "c02"


def test_briefs_are_checked_too(fake):
    cs = ranked(8) + [make_cluster("e1", importance=5, european=True, n_publishers=2),
                      make_cluster("e2", importance=4, european=True, n_publishers=2)]
    fake({"e1": "repeat"})
    sel = screen().select(cs, exclude=set(), sel_kwargs=SEL)
    assert ids(sel.europe) == ["e2"]


def test_api_failure_falls_back_to_plain_selection(monkeypatch):
    def boom(**_):
        raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))
    monkeypatch.setattr(novelty, "parse_call", boom)
    s = screen()
    sel = s.select(ranked(), exclude=set(), sel_kwargs=SEL)
    assert sel.lead.id == "c01" and len(sel.main) == 5
    assert not s.enabled


def test_disabled_without_previous_editions_or_config(fake):
    f = fake({"c01": "repeat"})
    assert screen(previous=[]).select(ranked(), exclude=set(), sel_kwargs=SEL).lead.id == "c01"
    off = NoveltyScreen([make_edition()], cfg={**CFG, "pipeline": {**CFG["pipeline"], "novelty_check": False}},
                        client=object(), usage=Usage())
    assert off.select(ranked(), exclude=set(), sel_kwargs=SEL).lead.id == "c01"
    assert f.calls == []


def test_missing_verdict_counts_as_new(monkeypatch):
    monkeypatch.setattr(novelty, "parse_call", lambda **_: NoveltyOutput(verdicts=[]))
    s = screen()
    assert s.select(ranked(), exclude=set(), sel_kwargs=SEL).lead.id == "c01"
    assert s.verdicts["c01"].verdict == "new"


def test_previous_stories_and_message():
    ed = make_edition(n_main=2, n_europe=1)
    prev = previous_stories([ed])
    assert [p["headline"] for p in prev] == ["Headline c0", "Headline c1", "Headline c2", "Headline ce0"]
    assert prev[0]["summary"] == "Summary of c0." and prev[0]["date"] == "2026-11-04"
    items = [make_item(f"Title {k % 10}") for k in range(20)] + [make_item("  ")]
    msg = json.loads(build_user_message([make_cluster("c01", items=items)], prev))
    assert msg["candidates"][0]["headlines"] == [f"Title {k}" for k in range(8)]  # deduped, capped
    assert len(msg["previous"]) == 4


def test_edition_schema_accepts_novelty_and_old_records():
    from newsletter.schema import Edition
    ed = make_edition()
    Edition.model_validate(ed)                                   # old editions: no novelty key
    ed["clusters"][0]["novelty"] = {"verdict": "development", "matches": "X", "reason": "y"}
    ed["clusters"][1]["novelty"] = None
    Edition.model_validate(ed)


def test_writer_gets_previous_headline_for_developments():
    from datetime import date
    from newsletter.enrich import StoryContext
    from newsletter.select import Selection
    from newsletter.write import build_user_message as write_message
    a, b = make_cluster("c01", importance=8), make_cluster("c02", importance=7)
    a.novelty = {"verdict": "development", "matches": "Old headline", "reason": "r"}
    b.novelty = {"verdict": "new", "matches": "", "reason": "r"}
    ctx = {c.id: StoryContext(cluster_id=c.id, text_source="snippet") for c in (a, b)}
    stories = json.loads(write_message(Selection(lead=a, main=[b]), ctx, date(2026, 12, 3)))["stories"]
    assert stories[0]["previously_reported"] == "Old headline"
    assert "previously_reported" not in stories[1]
