"""scoring/model.py — data structures for the deterministic scoring layer."""
from __future__ import annotations
from dataclasses import dataclass, field, asdict


@dataclass
class Metric:
    """One raw input, carrying its own source so the audit trail never guesses."""
    name:    str                   # machine name, e.g. "forward_pe"
    label:   str                   # human label, e.g. "Forward P/E"
    value:   float | str | bool | None
    display: str                   # formatted value, e.g. "28.4x"
    score:   float | None = None   # 0-100 sub-score (None = informational only)
    source:  str = ""
    url:     str | None = None


@dataclass
class FactorScore:
    name:     str
    score:    float | None          # 0-100, None if no usable data
    coverage: float                 # 0-1, share of expected inputs that had real data
    metrics:  list[Metric] = field(default_factory=list)
    missing:  list[str]    = field(default_factory=list)
    note:     str = ""
    source_url: str | None = None


@dataclass
class Scorecard:
    ticker:     str
    factors:    dict[str, FactorScore]
    weights:    dict[str, float]
    composite:  float
    verdict:    str                 # BUY | HOLD | SELL
    confidence: float               # 0-100, from coverage x agreement
    coverage:   float               # 0-1, weighted
    agreement:  float               # 0-1, 1 = factors agree
    dispersion: float               # weighted std-dev of factor scores
    thresholds: dict[str, float]
    reasons:    list[str] = field(default_factory=list)
    price:      float | None = None # current price from the data layer, if fetched
    cik:        str | None = None

    def lowest_coverage_factor(self) -> FactorScore | None:
        """Factor with the least real data (ties → higher weight). None if all complete."""
        gaps = [f for f in self.factors.values() if f.coverage < 1.0]
        if not gaps:
            return None
        return min(gaps, key=lambda f: (f.coverage, -self.weights.get(f.name, 1.0)))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["composite"]  = round(self.composite, 1)
        d["confidence"] = round(self.confidence, 1)
        d["coverage"]   = round(self.coverage, 3)
        d["agreement"]  = round(self.agreement, 3)
        d["dispersion"] = round(self.dispersion, 2)
        return d
