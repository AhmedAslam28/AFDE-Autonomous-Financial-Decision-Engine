"""
engine.py — AFDE core pipeline with all features wired in.
Streaming / macro-regime / memory / audit trail / alerts / forward tracking

Decisions are made in code (scoring/): every verdict, winner, stance and
confidence below comes from a Scorecard. LLM calls only write explanations.
"""
from __future__ import annotations
import sys, os, asyncio, logging, threading
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import (
    OPENAI_MODEL,
    AnalysisMode, AgentSignal, DocumentContext,
    COMPARE_JUDGE_PROMPT, MACRO_ONLY_PROMPT, PORTFOLIO_PROMPT,
)
from llm import get_async_client, sampling_kwargs
from scoring import Scorecard, scorecard_text
from afde_agents.orchestrator_agent import run_orchestrator
from afde_agents.utils import parse_json_output
from debate.debate_engine            import run_debate_engine
from output.formatter                import build_final_decision, print_decision, to_json
from features.streaming    import (emit_stage, emit_agent, emit_signal,
                                   emit_verdict, emit_done, emit_error)
from features.macro_regime import regime_note, get_current_regime
from features.memory       import store_analysis_memory
from features.audit        import build_audit_trail
from features.alerts       import register_alert
from features.backtest            import store_decision
from features.email_notifications import send_verdict_email

logger = logging.getLogger(__name__)

DISCLAIMER = "AI-generated analysis only. Not financial advice."


async def _explain(system_prompt: str, user: str, temperature: float = 0.1) -> dict:
    """LLM explanation of an already-computed result. Failures degrade to {}."""
    try:
        resp = await get_async_client().chat.completions.create(
            model=OPENAI_MODEL,
            messages=[{"role": "system", "content": system_prompt},
                      {"role": "user",   "content": user}],
            response_format={"type": "json_object"}, **sampling_kwargs(temperature),
        )
        return parse_json_output(resp.choices[0].message.content)
    except Exception as e:
        logger.warning("Explanation call failed: %s", e)
        return {}


def compare_cards(c1: Scorecard, c2: Scorecard) -> dict:
    """Deterministic comparison: higher composite wins; confidence drops when close."""
    winner, loser = (c1, c2) if c1.composite >= c2.composite else (c2, c1)
    gap = winner.composite - loser.composite
    # Below a 10-point gap the call is weak: scale confidence by gap/10.
    confidence = min(winner.confidence, loser.confidence) * min(gap / 10.0, 1.0)
    return {"winner": winner, "loser": loser, "gap": round(gap, 1),
            "confidence": round(confidence, 1)}


async def _run_compare(goal, signals, cards, sid=""):
    t1, t2 = goal.tickers[0], goal.tickers[1]
    if sid: emit_stage(sid, "compare_judge", f"Comparing {t1} vs {t2}")
    cmp = compare_cards(cards[t1], cards[t2])
    w, l = cmp["winner"], cmp["loser"]

    def _sum(ticker):
        lines = [scorecard_text(cards[ticker])]
        for key, sig in signals.items():
            if key.startswith(f"{ticker}_"):
                lines.append(f"  [{key[len(ticker)+1:].upper()}] {sig.summary}")
        return "\n".join(lines)

    r = await _explain(COMPARE_JUDGE_PROMPT, (
        f"Goal: {goal.raw_goal}\n\n{_sum(t1)}\n\n{_sum(t2)}\n\n"
        f"Computed result: {w.ticker} wins (composite {w.composite:.1f} vs {l.composite:.1f}, "
        f"gap {cmp['gap']}). Computed confidence {cmp['confidence']:.0f}%. Return JSON."
    ), temperature=0)
    if sid: emit_verdict(sid, w.verdict, cmp["confidence"], w.composite, l.composite)
    regime = get_current_regime()

    return {
        "mode": "compare", "goal": goal.raw_goal,
        "tickers_compared": [t1, t2],
        "winner": w.ticker, "loser": l.ticker,
        "winner_decision": w.verdict,
        "loser_decision":  l.verdict,
        "confidence": cmp["confidence"], "regime_note": regime_note(),
        "macro_regime": regime.get("regime"),
        "reasoning": r.get("reasoning") or (
            f"{w.ticker} scores {w.composite:.1f} vs {l.ticker} {l.composite:.1f} "
            f"on AFDE's deterministic composite."),
        "winner_strengths": r.get("winner_strengths", []),
        "loser_weaknesses": r.get("loser_weaknesses", []),
        "scorecards": {t: c.to_dict() for t, c in cards.items()},
        f"{t1}_analysis": {k[len(t1)+1:]: v.summary for k,v in signals.items() if k.startswith(f"{t1}_")},
        f"{t2}_analysis": {k[len(t2)+1:]: v.summary for k,v in signals.items() if k.startswith(f"{t2}_")},
        "timestamp": datetime.now().isoformat(),
        "disclaimer": DISCLAIMER,
    }


def macro_stance(card: Scorecard) -> tuple[str, float]:
    """Market stance from the macro factor alone (SPY proxy)."""
    f = card.factors.get("macro")
    if f is None or f.score is None:
        return "NEUTRAL", 0.0
    stance = ("BULLISH" if f.score >= card.thresholds["buy"]
              else "BEARISH" if f.score <= card.thresholds["sell"] else "NEUTRAL")
    return stance, round(f.coverage * 100, 1)


async def _run_macro(goal, signals, cards, sid=""):
    if sid: emit_stage(sid, "macro_report", "Building macro report")
    card = cards["SPY"]
    stance, conf = macro_stance(card)
    mf = card.factors.get("macro")
    facts = "\n".join(f"• {m.label}: {m.display}" for m in (mf.metrics if mf else []))
    summaries = "\n".join(f"{n}: {s.summary}" for n, s in signals.items())
    r = await _explain(MACRO_ONLY_PROMPT,
                       f"Goal: {goal.raw_goal}\n\nComputed market stance: {stance} "
                       f"(macro factor {mf.score if mf and mf.score is not None else 'n/a'}, "
                       f"coverage {conf:.0f}%)\n{facts}\n\n{summaries}\n\nReturn JSON.")
    if sid: emit_signal(sid, "Market stance", stance, stance == "BULLISH")
    return {
        "mode": "macro", "goal": goal.raw_goal,
        "overall_stance": stance,
        "confidence": conf, "summary": r.get("summary", ""),
        "key_signals": r.get("key_signals") or [f"{m.label}: {m.display}" for m in (mf.metrics if mf else [])],
        "equity_implication": r.get("equity_implication", ""),
        "sectors_favoured": r.get("sectors_favoured", []),
        "sectors_avoid": r.get("sectors_avoid", []),
        "scorecard": card.to_dict(),
        "raw_signals": {n: s.summary for n,s in signals.items()},
        "timestamp": datetime.now().isoformat(),
        "disclaimer": DISCLAIMER,
    }


def portfolio_risk(holdings, cards: dict[str, Scorecard]) -> tuple[str, list[str]]:
    """Deterministic risk label from concentration and computed verdicts."""
    if not holdings:
        return "MEDIUM", ["No holdings"]
    top = max(holdings, key=lambda h: h.weight)
    sell_w = sum(h.weight for h in holdings if cards.get(h.ticker) and cards[h.ticker].verdict == "SELL")
    reasons = [f"Largest position {top.ticker} = {top.weight:.0%} of cost basis",
               f"{sell_w:.0%} of the portfolio has a computed SELL verdict"]
    if top.weight >= 0.40 or sell_w >= 0.50:
        return "HIGH", reasons
    if top.weight >= 0.25 or sell_w > 0:
        return "MEDIUM", reasons
    return "LOW", reasons


async def _run_portfolio(goal, signals, cards, confidence, sid=""):
    if sid: emit_stage(sid, "portfolio_risk", "Assessing portfolio risk")
    holdings = goal.doc_context.holdings if goal.doc_context else []
    ticker_summaries: dict[str, list] = {}
    for key, sig in signals.items():
        parts = key.split("_", 1)
        if len(parts) == 2:
            t, agent = parts
            ticker_summaries.setdefault(t, []).append(
                f"{agent}: score={sig.score:.0f} — {sig.summary[:80]}")

    risk, risk_reasons = portfolio_risk(holdings, cards)
    holdings_text = "\n".join(
        f"  {h.ticker}: {h.shares} shares @ ${h.cost_basis:.2f} ({h.weight:.1%})"
        + (f" → computed {cards[h.ticker].verdict} ({cards[h.ticker].composite:.0f}/100)"
           if h.ticker in cards else "")
        for h in holdings
    )
    analysis_text = "\n".join(
        f"\n{t}:\n" + "\n".join(f"  {s}" for s in sums)
        for t, sums in ticker_summaries.items()
    )
    r = await _explain(PORTFOLIO_PROMPT,
                       f"Computed overall risk: {risk} ({'; '.join(risk_reasons)})\n\n"
                       f"Holdings:\n{holdings_text}\n\nAnalyses:\n{analysis_text}\n\nReturn JSON.")
    regime = get_current_regime()
    if sid: emit_done(sid, {"mode": "portfolio"})
    return {
        "mode": "portfolio", "goal": goal.raw_goal,
        "holdings_analysed": list(ticker_summaries.keys()),
        "overall_risk": risk,
        "risk_reasons": risk_reasons,
        "confidence": round(confidence, 1),
        "summary": r.get("summary", ""),
        "concentration_risk": r.get("concentration_risk") or risk_reasons[0],
        "recommendations": r.get("recommendations", []),
        "rebalance_needed": bool(r.get("rebalance_needed", risk == "HIGH")),
        "per_stock_analysis": ticker_summaries,
        "per_stock_verdicts": {t: {"decision": c.verdict, "composite": round(c.composite, 1),
                                   "confidence": round(c.confidence, 1)} for t, c in cards.items()},
        "macro_regime": regime.get("regime"),
        "regime_note": f"Current macro regime: {regime.get('regime')}",
        "holdings": [{"ticker":h.ticker,"shares":h.shares,"cost_basis":h.cost_basis,"weight":h.weight} for h in holdings],
        "timestamp": datetime.now().isoformat(),
        "disclaimer": DISCLAIMER,
    }


async def _spy_price() -> float | None:
    def _f():
        import yfinance as yf
        i = yf.Ticker("SPY").info
        return i.get("currentPrice") or i.get("regularMarketPrice")
    try:
        return await asyncio.get_running_loop().run_in_executor(None, _f)
    except Exception as e:
        logger.warning("SPY price fetch failed: %s", e)
        return None


async def run_afde(
    goal:        str,
    verbose:     bool = True,
    doc_context: DocumentContext | None = None,
    session_id:  str  = "",
    user_id:     int  = 0,
) -> dict:
    """
    Full AFDE pipeline — single entry point for all modes.
    Wires streaming, macro regime, memory, audit trail, and alerts.
    """
    sid = session_id
    try:
        if sid: emit_stage(sid, "parse", "Parsing goal and routing to agents")

        # Memory context is fetched INSIDE run_orchestrator after the ticker is parsed
        # We pass user_id so orchestrator can look up the right user's history
        goal_ctx, signals, loops, confidence, cards = await run_orchestrator(
            goal, doc_context, user_id=user_id
        )

        # Stream agent results (score/confidence are the computed factor values)
        if sid:
            for name, sig in signals.items():
                if "_" not in name:
                    emit_agent(sid, name, "done", sig.score, sig.confidence, sig.summary)
                    for dp in sig.data_points[:2]:
                        emit_signal(sid, name, dp[:80], sig.score > 55)

        # Non-single modes
        if goal_ctx.mode == AnalysisMode.COMPARE:
            result = await _run_compare(goal_ctx, signals, cards, sid)
            if sid: emit_done(sid, result)
            return result

        if goal_ctx.mode == AnalysisMode.MACRO:
            result = await _run_macro(goal_ctx, signals, cards, sid)
            if sid: emit_done(sid, result)
            return result

        if goal_ctx.mode == AnalysisMode.PORTFOLIO:
            result = await _run_portfolio(goal_ctx, signals, cards, confidence, sid)
            if sid: emit_done(sid, result)
            return result

        # SINGLE mode — debate explains the computed verdict
        card = cards[goal_ctx.ticker]
        if sid: emit_stage(sid, "debate", "Bull vs Bear debate")
        verdict = await run_debate_engine(goal_ctx.ticker, signals, card)
        if sid: emit_verdict(sid, verdict.decision.value, verdict.confidence,
                             verdict.bull_score, verdict.bear_score)

        final  = build_final_decision(goal_ctx, signals, verdict, loops, card.confidence)
        if verbose: print_decision(final)
        result = to_json(final)
        result["scorecard"] = card.to_dict()

        # Macro regime is context only. It no longer shifts the computed confidence.
        result["regime_note"]  = regime_note()
        result["macro_regime"] = get_current_regime().get("regime")

        # Memory storage
        store_analysis_memory(goal_ctx.ticker, signals, result["decision"], user_id)

        # Forward tracking: store the price at decision time (and SPY's) so the
        # outcome can be measured against the benchmark ~30 days later.
        price = card.price
        if price:
            store_decision(goal_ctx.ticker, result["decision"], result["confidence"],
                           price, user_id, spy_price=await _spy_price())

        # Audit trail — sources come from the data layer, not keyword guesses
        result["audit_trail"] = build_audit_trail(
            goal_ctx.ticker, signals, result["decision"], result["timestamp"],
            doc_filename=doc_context.filename if doc_context else None,
            scorecard=card,
        )

        # Price alert
        if result["decision"] == "BUY":
            register_alert(goal_ctx.ticker, "BUY", price or 0, user_id)
            result["alert_registered"] = bool(price)
            result["alert_price"]      = price

        # Send verdict email — non-blocking background task
        if user_id:
            def _send_ve():
                try:
                    asyncio.run(send_verdict_email(result, user_id))
                except Exception:
                    logger.exception("Verdict email failed for user %s", user_id)
            threading.Thread(target=_send_ve, daemon=True).start()

        if sid: emit_done(sid, result)
        return result

    except Exception as e:
        if sid: emit_error(sid, str(e))
        raise
