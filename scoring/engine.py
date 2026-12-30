"""
scoring/engine.py — composite score, verdict and confidence. Pure functions.

  composite  = weighted mean of the factor scores that had data
  verdict    = BUY if composite >= BUY_THRESHOLD, SELL if <= SELL_THRESHOLD,
               else HOLD; forced to HOLD when confidence < MIN_CONFIDENCE_TO_ACT
  coverage   = weighted share of expected inputs that had real data (0-1)
  agreement  = 1 - min(dispersion / DISPERSION_MAX, 1), where dispersion is the
               weighted std-dev of factor scores around the composite
               (0.5 when fewer than two factors have data — agreement unknown)
  confidence = 100 x coverage x (0.6 + 0.4 x agreement)

Nothing here is self-reported by an LLM.
"""
from __future__ import annotations
import math

import config
from scoring.factors import FACTOR_SCORERS
from scoring.model import FactorScore, Scorecard


def decide(composite: float, confidence: float,
           buy: float | None = None, sell: float | None = None,
           min_conf: float | None = None) -> tuple[str, str]:
    """Apply the explicit thresholds. Returns (verdict, reason)."""
    buy      = config.BUY_THRESHOLD if buy is None else buy
    sell     = config.SELL_THRESHOLD if sell is None else sell
    min_conf = config.MIN_CONFIDENCE_TO_ACT if min_conf is None else min_conf
    if confidence < min_conf:
        return "HOLD", (f"Confidence {confidence:.0f}% < {min_conf:.0f}% minimum to act "
                        f"→ HOLD (not enough data)")
    if composite >= buy:
        return "BUY", f"Composite {composite:.1f} ≥ BUY threshold {buy:.0f} → BUY"
    if composite <= sell:
        return "SELL", f"Composite {composite:.1f} ≤ SELL threshold {sell:.0f} → SELL"
    return "HOLD", f"Composite {composite:.1f} between {sell:.0f} and {buy:.0f} → HOLD"


def combine(ticker: str, factors: dict[str, FactorScore],
            weights: dict[str, float] | None = None) -> Scorecard:
    """Combine factor scores into a Scorecard (composite, confidence, verdict)."""
    weights = {n: (weights or config.SIGNAL_WEIGHTS).get(n, 1.0) for n in factors}
    total_w = sum(weights.values()) or 1.0

    scored = {n: f for n, f in factors.items() if f.score is not None}
    sw = sum(weights[n] for n in scored)
    composite = (sum(weights[n] * f.score for n, f in scored.items()) / sw) if sw else 50.0

    coverage = sum(weights[n] * f.coverage for n, f in factors.items()) / total_w
    if len(scored) >= 2:
        dispersion = math.sqrt(sum(weights[n] * (f.score - composite) ** 2
                                   for n, f in scored.items()) / sw)
        agreement = 1 - min(dispersion / config.DISPERSION_MAX, 1.0)
    else:
        dispersion, agreement = 0.0, 0.5
    confidence = 100 * coverage * (0.6 + 0.4 * agreement)

    verdict, reason = decide(composite, confidence)
    reasons = [
        reason,
        (f"Data coverage {coverage:.0%} (weighted) · factor agreement {agreement:.0%} "
         f"(dispersion {dispersion:.1f}) → confidence {confidence:.0f}%"),
    ]
    for n, f in factors.items():
        if f.score is None:
            reasons.append(f"{n}: no usable data ({f.note or ', '.join(f.missing)}) — excluded")
        else:
            reasons.append(f"{n}: {f.score:.1f}/100 × weight {weights[n]:g}, coverage {f.coverage:.0%}")

    return Scorecard(
        ticker=ticker.upper(), factors=factors, weights=weights,
        composite=composite, verdict=verdict, confidence=confidence,
        coverage=coverage, agreement=agreement, dispersion=dispersion,
        thresholds={"buy": config.BUY_THRESHOLD, "sell": config.SELL_THRESHOLD,
                    "min_confidence": config.MIN_CONFIDENCE_TO_ACT},
        reasons=reasons,
    )


def score_ticker(ticker: str, raw: dict, factor_names: list[str],
                 weights: dict[str, float] | None = None) -> Scorecard:
    """Score the selected factors from raw data-layer payloads."""
    factors = {n: FACTOR_SCORERS[n](raw, ticker.upper()) for n in factor_names if n in FACTOR_SCORERS}
    card = combine(ticker, factors, weights)
    info = raw.get("fundamental") or {}
    card.price = info.get("current_price") if not info.get("error") else None
    card.cik   = (raw.get("insider") or {}).get("cik")
    return card


def factor_context(f: FactorScore, card: Scorecard) -> str:
    """COMPUTED FACTOR block given to the explaining agent."""
    lines = [f"\n=== COMPUTED FACTOR ({f.name}) — deterministic, do not re-score ==="]
    if f.score is None:
        lines.append(f"Score: n/a (no usable data: {f.note or ', '.join(f.missing)})")
    else:
        lines.append(f"Score: {f.score:.1f}/100 (50 = neutral) · data coverage {f.coverage:.0%}")
    for m in f.metrics:
        sub = f" → sub-score {m.score:.0f}" if m.score is not None else ""
        lines.append(f"  • {m.label}: {m.display}{sub} [{m.source}]")
    if f.missing:
        lines.append(f"  Missing: {', '.join(f.missing)}")
    lines.append(f"Overall (all factors): composite {card.composite:.1f} → {card.verdict}, "
                 f"confidence {card.confidence:.0f}%")
    lines.append("=== END COMPUTED FACTOR ===")
    return "\n".join(lines)


def scorecard_text(card: Scorecard) -> str:
    """Plain-text scorecard for the debate and the judge."""
    lines = [f"COMPUTED SCORECARD for {card.ticker}:"]
    for n, f in card.factors.items():
        s = "n/a" if f.score is None else f"{f.score:.1f}/100"
        lines.append(f"  {n}: {s}, weight {card.weights[n]:g}×, coverage {f.coverage:.0%}")
        for m in f.metrics[:5]:
            lines.append(f"      - {m.label}: {m.display}")
    lines.append(f"  Composite: {card.composite:.1f} (BUY ≥ {card.thresholds['buy']:.0f}, "
                 f"SELL ≤ {card.thresholds['sell']:.0f})")
    lines.append(f"  Confidence: {card.confidence:.0f}% (coverage {card.coverage:.0%}, "
                 f"agreement {card.agreement:.0%})")
    lines.append(f"  VERDICT (computed, final): {card.verdict}")
    return "\n".join(lines)
