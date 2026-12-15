"""Evidence stacking (Rain 2026-12-11 "do all"): a name with several INDEPENDENT signals in the same direction inside a week is a
different animal from any one of them. Per symbol, the live signals of the last `WINDOW_DAYS` are grouped by class (one vote per
class: its strongest), weighted by the class's live 5-day evidence when it agrees in sign, and summed. Direction-free classes
(halt_reopen, odds_jump, iv_kink …) do not vote but amplify. When ≥ 2 directional classes agree and the opposite side is weak, a
`stacked` signal is emitted (source "evidence") whose dedupe key is the set of classes, so new evidence re-fires, repeats do not.
Pure scoring here; the engine feeds the result back through its own poll."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional

from src.rumor.classify import Verdict
from src.rumor.sources import Item

WINDOW_DAYS = 7
MIN_CLASSES = 2
MIN_SCORE = 1.2
MAX_OPPOSITE = 0.3
AMPLIFIER_PER_CLASS = 0.25
AMPLIFIER_MAX = 1.5


@dataclass(frozen=True)
class Vote:
    klass: str
    direction: int
    confidence: float


@dataclass(frozen=True)
class Stack:
    symbol: str
    direction: int
    score: float
    classes: tuple[str, ...]
    amplifiers: tuple[str, ...]
    confidence: float

    @property
    def key(self) -> str:
        return " + ".join(self.classes)


def class_weight(klass: str, direction: int, live: Optional[dict]) -> float:
    """1.0, plus up to +1.0 when the class's live 5-day t-statistic agrees with this vote's sign (≥ 10 scored signals)."""
    if not live:
        return 1.0
    n, t = int(live.get("n") or 0), float(live.get("t") or 0.0)
    if n < 10 or t == 0.0:
        return 1.0
    if (t > 0) == (direction > 0):
        return 1.0 + min(1.0, abs(t) / 3.0)
    return max(0.5, 1.0 - min(0.5, abs(t) / 6.0))


def stack(symbol: str, votes: Iterable[Vote], live_by_class: Optional[dict[str, dict]] = None) -> Optional[Stack]:
    best: dict[str, Vote] = {}
    amps: list[str] = []
    for v in votes:
        if v.klass == "stacked":
            continue
        if v.direction == 0:
            if v.klass not in amps:
                amps.append(v.klass)
            continue
        cur = best.get(v.klass)
        if cur is None or v.confidence > cur.confidence:
            best[v.klass] = v
    pos = {k: v for k, v in best.items() if v.direction > 0}
    neg = {k: v for k, v in best.items() if v.direction < 0}
    live_by_class = live_by_class or {}
    def total(side: dict[str, Vote]) -> float:
        return sum(v.confidence * class_weight(v.klass, v.direction, live_by_class.get(v.klass)) for v in side.values())
    sp, sn = total(pos), total(neg)
    side, score, opp = (pos, sp, sn) if sp >= sn else (neg, sn, sp)
    if len(side) < MIN_CLASSES:
        return None
    amp = min(AMPLIFIER_MAX, 1.0 + AMPLIFIER_PER_CLASS * len(amps))
    score *= amp
    if score < MIN_SCORE or opp > MAX_OPPOSITE:
        return None
    direction = 1 if side is pos else -1
    conf = min(0.95, 0.6 + 0.1 * (len(side) - MIN_CLASSES) + 0.05 * max(0.0, score - MIN_SCORE) / 0.5)
    return Stack(symbol, direction, round(score, 3), tuple(sorted(side)), tuple(sorted(amps)), round(conf, 2))


def to_item(st: Stack, now: Optional[datetime] = None) -> Item:
    v = Verdict("stacked", st.direction, st.confidence, True, "footprint", f"{len(st.classes)} classes agree ({st.key}), score {st.score:.2f}"
                + (f", amplified by {', '.join(st.amplifiers)}" if st.amplifiers else ""))
    return Item("evidence", st.symbol, f"Stacked evidence {'▲' if st.direction > 0 else '▼'}: {st.key}", "", "", now or datetime.utcnow(),
                {"verdict": v, "score": st.score, "classes": list(st.classes), "amplifiers": list(st.amplifiers)})


MAX_AGE_DAYS = {"analyst_up": 2, "analyst_down": 2}          # 2026-12-15: a 5-day-old HSBC upgrade was the third AZN vote
SAME_STORY_JACCARD = 0.5
SAME_STORY_DAYS = 2
_STOP = {"the", "and", "for", "with", "its", "into", "from", "that", "this", "will", "after", "over", "about", "inc", "corp", "plc", "ltd", "co"}


def _tokens(title: str) -> set[str]:
    import re
    return {w for w in re.sub(r"[^a-z0-9 ]+", " ", (title or "").lower()).split() if len(w) >= 4 and w not in _STOP}


def same_story(a_title: str, a_seen, b_title: str, b_seen) -> bool:
    """Two signals on one name within SAME_STORY_DAYS whose headlines share ≥ SAME_STORY_JACCARD of their words are ONE story:
    'AstraZeneca strikes $11.2bn deal for Rhythm' (takeover) and 'AstraZeneca to buy … Rhythm for $10.1B' (fda_positive) were two votes."""
    if a_seen is None or b_seen is None or abs((a_seen - b_seen).total_seconds()) > SAME_STORY_DAYS * 86400:
        return False
    ta, tb = _tokens(a_title), _tokens(b_title)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= SAME_STORY_JACCARD


def votes_from_signals(rows, now: Optional[datetime] = None, min_conf: float = 0.5) -> list[Vote]:
    now = now or datetime.utcnow()
    lo = now - timedelta(days=WINDOW_DAYS)
    kept = []
    for r in sorted(rows, key=lambda x: -float(x.confidence or 0.0)):          # strongest first: a duplicate story keeps its best reading
        if r.seen_at is None or r.seen_at < lo or not r.in_universe or not r.is_new or r.klass in ("other", "stacked"):
            continue
        if r.direction != 0 and r.confidence < min_conf:
            continue
        max_days = MAX_AGE_DAYS.get(r.klass)
        if max_days is not None and r.seen_at < now - timedelta(days=max_days):
            continue
        if any(same_story(r.title, r.seen_at, k.title, k.seen_at) for k in kept):
            continue
        kept.append(r)
    return [Vote(r.klass, int(r.direction), float(r.confidence)) for r in kept]
