"""
debate/debate_engine.py

Bull vs Bear debate engine.
Uses direct OpenAI calls (no MCP needed — debate is reasoning only, no tool calls).

Round 1: Bull and Bear build independent cases from the computed scorecard + agent narratives.
Round 2: Each sees the other's case and prepares a counter.
Round 3: Judge EXPLAINS the verdict computed by scoring/ — it cannot change it.

The judge runs at temperature 0 with a fixed seed to keep its wording stable,
but nothing depends on that: decision and confidence come from the Scorecard.
"""
from __future__ import annotations
import asyncio
import logging
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import (
    OPENAI_MODEL, JUDGE_SEED,
    BULL_PROMPT, BEAR_PROMPT, JUDGE_PROMPT,
    AgentSignal, Decision, DebateVerdict,
)
from llm import get_async_client, sampling_kwargs
from scoring import Scorecard, scorecard_text
from afde_agents.utils import parse_json_output

logger = logging.getLogger(__name__)


def _signals_to_text(signals: dict[str, AgentSignal], card: Scorecard) -> str:
    lines = [scorecard_text(card), "", "Agent narratives (explanations, not scores):"]
    for name, sig in signals.items():
        lines.append(f"\n[{name.upper()} — weight {card.weights.get(name, 1.0):g}×  |  source: {sig.source}]")
        lines.append(f"  Summary: {sig.summary}")
        for dp in sig.data_points[:3]:
            lines.append(f"  • {dp}")
    return "\n".join(lines)


async def _call_side(role_prompt: str, ticker: str, signals_text: str, counter: str = "") -> dict:
    counter_section = f"\nOpponent's case to counter:\n{counter}" if counter else ""
    resp = await get_async_client().chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": role_prompt},
            {"role": "user", "content": (
                f"Ticker: {ticker.upper()}\n\n{signals_text}{counter_section}"
            )},
        ],
        response_format={"type": "json_object"},
        **sampling_kwargs(0.4),
    )
    return parse_json_output(resp.choices[0].message.content)


def bull_bear_split(card: Scorecard) -> tuple[float, float]:
    """Weighted bull/bear share from the computed factor scores (deterministic)."""
    bull_w = bear_w = 0.0
    for name, f in card.factors.items():
        if f.score is None:
            continue
        w = card.weights.get(name, 1.0)
        bull_w += (f.score / 100) * w
        bear_w += ((100 - f.score) / 100) * w
    total = bull_w + bear_w
    if not total:
        return 50.0, 50.0
    bull_pct = round(bull_w / total * 100, 1)
    return bull_pct, round(100 - bull_pct, 1)


def _cites_numbers(text: str, card: Scorecard) -> bool:
    return f"{card.composite:.0f}" in text or f"{card.composite:.1f}" in text


async def _call_judge(ticker: str, card: Scorecard, signals_text: str,
                      bull: dict, bear: dict) -> dict:
    prompt = (
        f"Ticker: {ticker.upper()}\n\n{signals_text}"
        f"\n\nBull case:\n{bull.get('case', '')}"
        f"\n\nBear case:\n{bear.get('case', '')}"
        f"\n\nThe computed verdict is {card.verdict} (composite {card.composite:.1f}, "
        f"confidence {card.confidence:.0f}%). Explain it and return JSON."
    )
    resp = await get_async_client().chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": JUDGE_PROMPT},
            {"role": "user",   "content": prompt},
        ],
        response_format={"type": "json_object"},
        **sampling_kwargs(0, seed=JUDGE_SEED),
    )
    return parse_json_output(resp.choices[0].message.content)


async def run_debate_engine(
    ticker: str,
    signals: dict[str, AgentSignal],
    card: Scorecard,
) -> DebateVerdict:
    """Run the 3-round debate. Decision and confidence come from `card`, not the LLM."""
    signals_text = _signals_to_text(signals, card)
    logger.info("Debate starting for %s (computed verdict %s)", ticker.upper(), card.verdict)

    bull1, bear1 = await asyncio.gather(
        _call_side(BULL_PROMPT, ticker, signals_text),
        _call_side(BEAR_PROMPT, ticker, signals_text),
    )
    bull2, bear2 = await asyncio.gather(
        _call_side(BULL_PROMPT, ticker, signals_text, counter=bear1.get("case", "")),
        _call_side(BEAR_PROMPT, ticker, signals_text, counter=bull1.get("case", "")),
    )
    judge = await _call_judge(ticker, card, signals_text, bull2, bear2)

    # The judge's explanation must cite the computed numbers. If it did not,
    # lead with them so the reader always sees what the verdict rests on.
    reasoning = str(judge.get("reasoning") or "")
    header = (f"Computed verdict {card.verdict}: composite {card.composite:.1f}/100 "
              f"(BUY ≥ {card.thresholds['buy']:.0f}, SELL ≤ {card.thresholds['sell']:.0f}), "
              f"confidence {card.confidence:.0f}%.")
    if not _cites_numbers(reasoning, card):
        reasoning = f"{header} {reasoning}".strip()

    bull_pct, bear_pct = bull_bear_split(card)
    side = str(judge.get("winning_side", "tie")).lower()
    verdict = DebateVerdict(
        decision=Decision(card.verdict),
        confidence=round(card.confidence, 1),
        bull_score=bull_pct,
        bear_score=bear_pct,
        bull_argument=str(bull2.get("case", "")),
        bear_argument=str(bear2.get("case", "")),
        judge_reasoning=reasoning,
        winning_side=side if side in ("bull", "bear", "tie") else "tie",
    )
    logger.info("Verdict for %s: %s (%.0f%% computed confidence)",
                ticker.upper(), verdict.decision.value, verdict.confidence)
    return verdict
