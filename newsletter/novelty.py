"""LLM check after selection: is a picked story a rephrased repeat of one we already published?

Triage flags `covered_before` while it clusters ~750 items against the last few editions'
headlines. That is cheap but leaky: it sees only `covered_lookback_editions` editions, and it
is generous with `new_development`. This step is a focused second opinion on the few clusters
selection actually wants to show, compared with the headlines and summaries of the last
`novelty_lookback_editions` editions.

Cost control:
- Only candidates are checked (the selection plus a few reserves in rank order), never all clusters.
- Reserves are checked in the same call, so a rejected story is usually replaced by an
  already-checked one: typically one call per run (~10K input tokens on Haiku, < $0.005).
- Every cluster is checked at most once per run; verdicts are cached across re-selections.
- The check can only remove stories (a veto on top of triage's flags), never re-admit one.
- If the call fails, the run continues with triage's flags alone.
"""
from __future__ import annotations

import json
import logging
from typing import Literal

import anthropic
from pydantic import BaseModel

from .filter import shown_entries
from .llm import LLMError, Usage, load_prompt, parse_call
from .models import Cluster
from .select import Selection, select

log = logging.getLogger(__name__)

MAX_HEADLINES = 8  # per candidate; enough to spot a new fact, keeps the prompt small


class NoveltyVerdict(BaseModel):
    story_id: str
    verdict: Literal["new", "development", "repeat"]
    matches: str
    reason: str


class NoveltyOutput(BaseModel):
    verdicts: list[NoveltyVerdict]


def previous_stories(editions: list[dict]) -> list[dict]:
    """Headline + summary of every story shown in `editions` (newest first)."""
    out = []
    for ed in editions:
        for s in shown_entries(ed):
            if s.get("headline"):
                out.append({"date": ed.get("date", ""), "headline": s["headline"],
                            "summary": s.get("summary", "")})
    return out


def build_user_message(candidates: list[Cluster], previous: list[dict]) -> str:
    cands = []
    for c in candidates:
        titles = list(dict.fromkeys(i.title.strip() for i in c.items if i.title.strip()))
        cands.append({"story_id": c.id, "label": c.label, "headlines": titles[:MAX_HEADLINES]})
    return json.dumps({"previous": previous, "candidates": cands}, ensure_ascii=False, separators=(",", ":"))


def is_rejected(c: Cluster, verdict: NoveltyVerdict, followup_min: int) -> bool:
    """Same policy as triage's covered check: repeats are dropped; developments of an
    earlier story return only when they score >= followup_min."""
    if verdict.verdict == "repeat":
        return True
    return verdict.verdict == "development" and c.importance < followup_min


class NoveltyScreen:
    """Wraps `select()`: re-selects until no shown story is a repeat of a recent edition."""

    def __init__(self, previous_editions: list[dict], *, cfg: dict, client: anthropic.Anthropic | None,
                 usage: Usage):
        p = cfg["pipeline"]
        self.cfg, self.client, self.usage = cfg, client, usage
        self.previous = previous_stories(previous_editions)
        self.reserve = int(p.get("novelty_reserve", 6))
        self.followup_min = int(p["followup_min_score"])
        self.enabled = bool(p.get("novelty_check", True)) and bool(self.previous) and client is not None
        self.verdicts: dict[str, NoveltyVerdict] = {}
        self.rejected: set[str] = set()

    def _pool(self, clusters: list[Cluster], selection: Selection, exclude: set[str],
              sel_kwargs: dict) -> list[Cluster]:
        """Unchecked clusters in the selection, plus the reserves that would replace them."""
        wider = select(clusters, exclude=exclude, **{
            **sel_kwargs, "n_main": sel_kwargs["n_main"] + self.reserve,
            "brief_max": sel_kwargs["brief_max"] + max(1, self.reserve // 3)})
        seen: set[str] = set()
        pool = []
        for c in selection.all + wider.all:
            if c.id not in seen and c.id not in self.verdicts:
                seen.add(c.id)
                pool.append(c)
        return pool

    def _check(self, candidates: list[Cluster]) -> None:
        m = self.cfg["models"]
        model = m.get("novelty", m["triage"])
        out = parse_call(
            client=self.client, model=model, system=load_prompt("novelty.md"),
            user=build_user_message(candidates, self.previous), schema=NoveltyOutput,
            effort=m.get("novelty_effort", "medium"), max_tokens=16000, step="novelty",
            usage=self.usage, pricing=m.get("pricing", {}),
        )
        wanted = {c.id for c in candidates}
        for v in out.verdicts:
            if v.story_id in wanted:
                self.verdicts.setdefault(v.story_id, v)
        # A candidate the model skipped counts as checked and new, so it is not re-sent forever.
        for cid in wanted - self.verdicts.keys():
            log.warning("novelty: no verdict for %s; treating it as new", cid)
            self.verdicts[cid] = NoveltyVerdict(story_id=cid, verdict="new", matches="", reason="no verdict")

    def select(self, clusters: list[Cluster], *, exclude: set[str], sel_kwargs: dict) -> Selection:
        """Like select(), but drops repeats of recent editions and back-fills from the ranking."""
        by_id = {c.id: c for c in clusters}
        for _ in range(4):
            selection = select(clusters, exclude=exclude | self.rejected, **sel_kwargs)
            if not self.enabled:
                return selection
            if any(c.id not in self.verdicts for c in selection.all):
                pool = self._pool(clusters, selection, exclude | self.rejected, sel_kwargs)
                try:
                    self._check(pool)
                except (anthropic.APIError, LLMError, ValueError) as exc:
                    log.warning("novelty check failed (%s); continuing with triage's covered flags only", exc)
                    self.enabled = False
                    return selection
                log.info("novelty: checked %d candidates against %d previous stories",
                         len(pool), len(self.previous))
            newly = {c.id for c in selection.all
                     if c.id in self.verdicts and is_rejected(c, self.verdicts[c.id], self.followup_min)}
            if not newly:
                self._annotate(by_id)
                return selection
            for cid in sorted(newly):
                v = self.verdicts[cid]
                log.info("novelty: dropping %s (%d) %s — %s: %s [matches: %s]", cid, by_id[cid].importance,
                         by_id[cid].label, v.verdict, v.reason, v.matches)
            self.rejected |= newly
        selection = select(clusters, exclude=exclude | self.rejected, **sel_kwargs)
        self._annotate(by_id)
        return selection

    def _annotate(self, by_id: dict[str, Cluster]) -> None:
        """Store verdicts on the clusters so they are saved with the edition."""
        for cid, v in self.verdicts.items():
            if cid in by_id:
                by_id[cid].novelty = {"verdict": v.verdict, "matches": v.matches, "reason": v.reason}
