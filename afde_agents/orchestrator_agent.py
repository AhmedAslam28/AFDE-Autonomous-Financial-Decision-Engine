"""
agents/orchestrator_agent.py

Orchestrator Agent — autonomous brain of AFDE.

Flow per ticker:  data layer (raw metrics) → scoring/ (deterministic verdict
and confidence) → specialist agents explain the computed factors via MCP.

Modes:
  SINGLE    → one ticker, normal agent flow + debate
  COMPARE   → two tickers, run both independently
  MACRO     → no ticker, market-wide macro analysis
  PORTFOLIO → CSV upload, analyse top holdings by weight
"""
from __future__ import annotations
import asyncio
import logging
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from features.memory import get_memory_context
from config import (
    OPENAI_MODEL,
    CONFIDENCE_THRESHOLD, MAX_LOOPS,
    AgentSignal, GoalContext, GoalType, AnalysisMode,
    DocumentContext, DocumentType,
)
from llm import get_async_client, sampling_kwargs
from scoring import Scorecard, FactorScore, score_ticker, factor_context
from scoring import data_layer
from afde_agents.utils import parse_json_output
from afde_agents.fundamental_agent import run_fundamental_agent
from afde_agents.sentiment_agent   import run_sentiment_agent
from afde_agents.insider_agent     import run_insider_agent
from afde_agents.macro_agent       import run_macro_agent

logger = logging.getLogger(__name__)

_AGENT_RUNNERS = {
    "fundamental": run_fundamental_agent,
    "sentiment":   run_sentiment_agent,
    "insider":     run_insider_agent,
    "macro":       run_macro_agent,
}

_AGENT_SELECTION: dict[GoalType, list[str]] = {
    GoalType.LONG_TERM:  ["fundamental", "macro", "insider"],
    GoalType.SHORT_TERM: ["sentiment", "insider", "macro"],
    GoalType.RISK_CHECK: ["fundamental", "sentiment", "insider", "macro"],
    GoalType.GENERAL:    ["fundamental", "sentiment", "insider", "macro"],
}


async def parse_goal(raw_goal: str, doc_context: DocumentContext | None = None) -> GoalContext:
    """Use LLM to extract tickers, mode, goal type from natural language + optional document."""

    doc_hint = ""
    if doc_context:
        if doc_context.doc_type == DocumentType.PORTFOLIO_CSV:
            doc_hint = f"\nDocument uploaded: Portfolio CSV with {len(doc_context.holdings)} holdings."
        else:
            doc_hint = (
                f"\nDocument uploaded: {doc_context.doc_type.value} "
                f"(ticker hint: {doc_context.ticker_hint or 'unknown'})"
            )

    resp = await get_async_client().chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {"role": "system", "content": (
                "Extract financial goal info. Return JSON:\n"
                "- tickers: list of uppercase stock ticker symbols ([] if none)\n"
                "- mode: 'single' | 'compare' | 'macro' | 'portfolio'\n"
                "  portfolio = user uploaded a portfolio file\n"
                "  macro = market-wide question, no specific stock\n"
                "- goal_type: long_term | short_term | risk_check | general\n"
                "- timeframe: string\n\n"
                "Examples:\n"
                "  'Compare MSFT vs GOOGL' → mode=compare, tickers=[MSFT,GOOGL]\n"
                "  'Is S&P 500 bullish?'   → mode=macro, tickers=[]\n"
                "  'Analyse my portfolio'  → mode=portfolio, tickers=[]\n"
                "  'Should I buy TSLA?'    → mode=single, tickers=[TSLA]"
            )},
            {"role": "user", "content": raw_goal + doc_hint},
        ],
        response_format={"type": "json_object"},
        **sampling_kwargs(0.0),
    )

    parsed  = parse_json_output(resp.choices[0].message.content)
    tickers = [str(t).upper().strip() for t in parsed.get("tickers", []) if str(t).strip()]
    raw_mode = parsed.get("mode", "single").lower()

    # Override mode if portfolio CSV was uploaded
    if doc_context and doc_context.doc_type == DocumentType.PORTFOLIO_CSV:
        mode    = AnalysisMode.PORTFOLIO
        tickers = [h.ticker for h in (doc_context.holdings or [])]
        ticker  = tickers[0] if tickers else "PORTFOLIO"
    elif raw_mode == "macro" or len(tickers) == 0:
        mode   = AnalysisMode.MACRO
        ticker = "MACRO"
        tickers = []
    elif raw_mode == "compare" or len(tickers) >= 2:
        mode    = AnalysisMode.COMPARE
        tickers = tickers[:2]
        ticker  = tickers[0]
    else:
        mode   = AnalysisMode.SINGLE
        ticker = tickers[0] if tickers else None

        # If document has ticker hint and user didn't specify, use document's ticker
        if not ticker and doc_context and doc_context.ticker_hint:
            ticker  = doc_context.ticker_hint
            tickers = [ticker]

        if not ticker:
            raise ValueError(
                f"Could not extract a ticker from: '{raw_goal}'\n"
                "Try: 'Should I invest in AAPL?' or 'Compare MSFT vs GOOGL'\n"
                "Or upload a financial document with a ticker visible."
            )

    goal_type_map = {
        "long_term":  GoalType.LONG_TERM,
        "short_term": GoalType.SHORT_TERM,
        "risk_check": GoalType.RISK_CHECK,
        "general":    GoalType.GENERAL,
    }

    return GoalContext(
        raw_goal=raw_goal,
        ticker=ticker,
        tickers=tickers,
        goal_type=goal_type_map.get(parsed.get("goal_type", "general"), GoalType.GENERAL),
        timeframe=parsed.get("timeframe", "not specified"),
        mode=mode,
        doc_context=doc_context,
    )


def _apply_scorecard(signals: dict[str, AgentSignal], card: Scorecard) -> None:
    """Overwrite each agent's score/confidence with the computed factor values."""
    for name, sig in signals.items():
        f = card.factors.get(name)
        if f is None:
            continue
        sig.score      = round(f.score, 1) if f.score is not None else 50.0
        sig.confidence = round(f.coverage * 100, 1)


_RERUN_HINTS = {
    "fundamental": "Use get_stock_info, and get_sec_filings for the latest 10-Q/10-K, to look for these "
                   "specific figures. Say explicitly which ones remain unavailable.",
    "insider":     "Call get_insider_transactions with days_back=180 and report how many Form 4 "
                   "filings could not be parsed.",
    "macro":       "Call get_yield_curve, get_fed_rate and get_vix one at a time and report which "
                   "series are unavailable (FRED_API_KEY may be missing).",
    "sentiment":   "Call search_news again with the company name and report how many articles "
                   "were found and how many were relevant.",
}


def _rerun_prompt(f: FactorScore, card: Scorecard) -> str:
    """Targeted re-run instruction built from what the scorer was missing."""
    missing = ", ".join(f.missing) or f.note or "unknown inputs"
    return (f"\n[TARGETED RE-RUN] Overall computed confidence is {card.confidence:.0f}% "
            f"(threshold {CONFIDENCE_THRESHOLD}%). The {f.name} factor had the lowest data "
            f"coverage ({f.coverage:.0%}). Missing: {missing}. {_RERUN_HINTS.get(f.name, '')}")


async def _run_agents(
    names: list[str],
    ticker: str,
    context: str,
    doc_context: DocumentContext | None = None,
    card: Scorecard | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, AgentSignal]:
    """Run selected agents concurrently. Each gets its COMPUTED FACTOR block."""
    def _ctx(n: str) -> str:
        c = context
        if card and n in card.factors:
            c += factor_context(card.factors[n], card)
        if extra and n in extra:
            c += extra[n]
        return c

    tasks = {
        n: _AGENT_RUNNERS[n](ticker, _ctx(n), doc_context)
        for n in names if n in _AGENT_RUNNERS
    }
    done = await asyncio.gather(*tasks.values(), return_exceptions=True)
    result = {}
    for name, outcome in zip(tasks.keys(), done):
        if isinstance(outcome, Exception):
            logger.warning("Agent '%s' failed for %s: %s", name, ticker, outcome)
            result[name] = AgentSignal(
                agent=name, score=50.0, confidence=0.0,
                summary=f"Failed: {outcome}", data_points=[], source="error"
            )
        else:
            result[name] = outcome
    return result


async def _run_single_ticker(
    ticker: str,
    goal: GoalContext,
    doc_context: DocumentContext | None = None,
    memory_context: str = "",
) -> tuple[dict[str, AgentSignal], int, Scorecard]:
    """
    One ticker: raw data → deterministic scorecard → agents explain it.

    Self-reflection triggers on the COMPUTED confidence (coverage x agreement).
    Each pass re-fetches the factor with the lowest data coverage (wider
    window where that helps), re-scores, and re-runs only that factor's agent
    with a prompt naming exactly what was missing.
    """
    selected = _AGENT_SELECTION[goal.goal_type]
    context  = f"Goal: {goal.raw_goal} | Ticker: {ticker}"
    if doc_context:
        context += f" | Document: {doc_context.filename} ({doc_context.doc_type.value})"
    if memory_context:
        context += memory_context   # inject previous analysis into all agent prompts

    raw  = await data_layer.collect_raw(ticker, selected)
    card = score_ticker(ticker, raw, selected)
    signals = await _run_agents(selected, ticker, context, doc_context, card)
    loops = 1
    logger.info("%s loop %d: composite %.1f → %s, confidence %.1f%%",
                ticker, loops, card.composite, card.verdict, card.confidence)

    tried: set[str] = set()
    while card.confidence < CONFIDENCE_THRESHOLD and loops < MAX_LOOPS:
        gaps = [f for f in card.factors.values() if f.coverage < 1.0 and f.name not in tried]
        if not gaps:
            break   # nothing left that more fetching could fix
        weakest = min(gaps, key=lambda f: (f.coverage, -card.weights.get(f.name, 1.0)))
        tried.add(weakest.name)
        loops += 1
        prompt = _rerun_prompt(weakest, card)
        logger.info("%s: re-running '%s' (coverage %.0f%%, missing: %s)",
                    ticker, weakest.name, weakest.coverage * 100, ", ".join(weakest.missing))
        raw  = await data_layer.refetch(ticker, weakest.name, raw, attempt=loops)
        card = score_ticker(ticker, raw, selected)
        signals.update(await _run_agents([weakest.name], ticker, context, doc_context, card,
                                         extra={weakest.name: prompt}))
        logger.info("%s loop %d: composite %.1f → %s, confidence %.1f%%",
                    ticker, loops, card.composite, card.verdict, card.confidence)

    if card.confidence < CONFIDENCE_THRESHOLD:
        logger.info("%s: confidence %.1f%% still below %d%% after %d loop(s)",
                    ticker, card.confidence, CONFIDENCE_THRESHOLD, loops)

    _apply_scorecard(signals, card)
    return signals, loops, card


async def run_orchestrator(
    raw_goal: str,
    doc_context: DocumentContext | None = None,
    user_id: int = 0,
) -> tuple[GoalContext, dict[str, AgentSignal], int, float, dict[str, Scorecard]]:
    """
    Main orchestrator. Returns (goal_context, signals, loops_run, confidence, scorecards).
    confidence is the COMPUTED confidence; scorecards maps ticker → Scorecard.
    For COMPARE: signals keys are prefixed with ticker e.g. 'MSFT_fundamental'.
    For PORTFOLIO: signals contain top-3 holdings analysed.
    """
    goal = await parse_goal(raw_goal, doc_context)

    # Fetch memory AFTER real ticker is known from LLM parse (not regex guessing)
    memory_context = ""
    if goal.ticker and goal.ticker not in ("UNKNOWN", "MACRO", "PORTFOLIO"):
        memory_context = get_memory_context(goal.ticker, user_id)
        if memory_context:
            logger.info("Memory: prior analyses found for %s", goal.ticker)

    logger.info("Mode: %s  Tickers: %s  Type: %s%s", goal.mode.value, goal.tickers or "N/A",
                goal.goal_type.value, f"  Doc: {doc_context.filename}" if doc_context else "")

    # ── MACRO ────────────────────────────────────────────────────────
    if goal.mode == AnalysisMode.MACRO:
        logger.info("Macro-only mode: using SPY as market proxy")
        signals, loops, card = await _run_single_ticker("SPY", goal, doc_context)
        return goal, signals, loops, card.confidence, {"SPY": card}

    # ── SINGLE ───────────────────────────────────────────────────────
    if goal.mode == AnalysisMode.SINGLE:
        logger.info("Running %s for %s", ", ".join(_AGENT_SELECTION[goal.goal_type]), goal.ticker)
        signals, loops, card = await _run_single_ticker(
            goal.ticker, goal, doc_context, memory_context=memory_context
        )
        return goal, signals, loops, card.confidence, {goal.ticker: card}

    # ── COMPARE ──────────────────────────────────────────────────────
    if goal.mode == AnalysisMode.COMPARE:
        t1, t2 = goal.tickers[0], goal.tickers[1]
        logger.info("Comparing %s vs %s in parallel", t1, t2)
        (sig1, loops1, card1), (sig2, loops2, card2) = await asyncio.gather(
            _run_single_ticker(t1, goal, doc_context),
            _run_single_ticker(t2, goal, doc_context),
        )
        merged = {}
        for name, sig in sig1.items():
            merged[f"{t1}_{name}"] = sig
        for name, sig in sig2.items():
            merged[f"{t2}_{name}"] = sig
        return (goal, merged, max(loops1, loops2),
                min(card1.confidence, card2.confidence), {t1: card1, t2: card2})

    # ── PORTFOLIO ────────────────────────────────────────────────────
    if goal.mode == AnalysisMode.PORTFOLIO:
        holdings = doc_context.holdings if doc_context else []
        if not holdings:
            raise ValueError("Portfolio mode requires a CSV file with holdings.")

        # Compute portfolio weights using cost basis * shares as proxy for value
        total_value = sum(h.shares * h.cost_basis for h in holdings) or 1
        for h in holdings:
            h.weight = round((h.shares * h.cost_basis) / total_value, 4)

        # Analyse top 3 holdings by weight
        top3 = sorted(holdings, key=lambda h: h.weight, reverse=True)[:3]
        logger.info("Portfolio mode: analysing top 3 holdings: %s", [h.ticker for h in top3])

        tasks = [
            _run_single_ticker(h.ticker, goal, None)
            for h in top3
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        merged: dict[str, AgentSignal] = {}
        cards:  dict[str, Scorecard] = {}
        total_loops = 1
        conf_w = conf_sum = 0.0
        for h, outcome in zip(top3, results):
            if isinstance(outcome, Exception):
                logger.warning("%s failed: %s", h.ticker, outcome)
                continue
            sigs, loops, card = outcome
            for name, sig in sigs.items():
                merged[f"{h.ticker}_{name}"] = sig
            cards[h.ticker] = card
            total_loops = max(total_loops, loops)
            conf_sum += card.confidence * h.weight
            conf_w   += h.weight

        return goal, merged, total_loops, (conf_sum / conf_w if conf_w else 0.0), cards

    raise ValueError(f"Unknown mode: {goal.mode}")
