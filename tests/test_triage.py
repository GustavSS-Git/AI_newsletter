from __future__ import annotations

from datetime import date

from newsletter import triage as T
from newsletter.filter import assign_ids
from newsletter.llm import Usage
from newsletter.triage import TriageCluster, TriageOutput, to_clusters
from tests.conftest import make_item

CFG = {"pipeline": {"triage_min_clusters": 3, "triage_retries": 1},
       "models": {"triage": "claude-haiku-5-5", "pricing": {}}}


def items(n=6):
    return assign_ids([make_item(f"story {k}") for k in range(n)])


def output(groups: list[list[str]], importance: int = 5) -> TriageOutput:
    return TriageOutput(clusters=[
        TriageCluster(item_ids=g, label=f"label {g[0]}", importance=importance, category="products",
                      european=False, finance_consulting=False, covered_before=False,
                      new_development=False, reason="r")
        for g in groups])


class FakeModel:
    """Stands in for parse_call: returns the queued outputs in order."""

    def __init__(self, *outputs: TriageOutput):
        self.outputs, self.calls = list(outputs), 0

    def __call__(self, **_):
        self.calls += 1
        return self.outputs.pop(0)


def run(monkeypatch, *outputs, cfg=CFG):
    fake = FakeModel(*outputs)
    monkeypatch.setattr(T, "parse_call", fake)
    monkeypatch.setattr(T, "load_prompt", lambda name: "system")
    clusters = T.triage(items(), date(2026, 12, 1), [], cfg=cfg, client=object(), usage=Usage())
    return clusters, fake.calls


SINGLE = [["i001", "i002", "i003", "i004", "i005", "i006"]]   # everything lumped together (2026-12-01)
GOOD = [["i001", "i002"], ["i003"], ["i004"], ["i005", "i006"]]


def test_normal_result_makes_one_call(monkeypatch):
    clusters, calls = run(monkeypatch, output(GOOD))
    assert calls == 1 and len(clusters) == 4


def test_too_few_clusters_retries_and_uses_retry(monkeypatch):
    clusters, calls = run(monkeypatch, output(SINGLE), output(GOOD))
    assert calls == 2 and len(clusters) == 4


def test_gives_up_after_retries_and_keeps_best_attempt(monkeypatch):
    clusters, calls = run(monkeypatch, output([["i001", "i002"], ["i003"]]), output(SINGLE))
    assert calls == 2 and len(clusters) == 2      # first attempt had more clusters


def test_no_retry_without_config(monkeypatch):
    clusters, calls = run(monkeypatch, output(SINGLE), cfg={**CFG, "pipeline": {}})
    assert calls == 1 and len(clusters) == 1


def test_to_clusters_drops_unknown_ids_duplicates_and_clamps():
    its = items(3)
    out = output([["i001", "zzz"], ["i001", "i002"], ["nope"]], importance=14)
    cs = to_clusters(out, its)
    assert [[i.id for i in c.items] for c in cs] == [["i001"], ["i002"]]
    assert [c.id for c in cs] == ["c01", "c02"] and all(c.importance == 10 for c in cs)
