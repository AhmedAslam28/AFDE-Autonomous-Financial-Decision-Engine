"""Deterministic scoring: thresholds, confidence from coverage/dispersion, missing data,
reflection loop on computed confidence, and the judge being unable to override."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import config
from config import AgentSignal, GoalContext, GoalType, AnalysisMode
from scoring import combine, decide, score_ticker
from scoring.factors import score_fundamental, score_insider, score_macro, score_sentiment, interp
from scoring.model import FactorScore


def F(name, score, coverage=1.0):
    return FactorScore(name, score, coverage, [], [] if coverage >= 1 else ["x"])


# ── thresholds ────────────────────────────────────────────────────────

@pytest.mark.parametrize("composite,expected", [
    (60.0, "BUY"), (75.0, "BUY"), (59.9, "HOLD"), (50.0, "HOLD"),
    (40.1, "HOLD"), (40.0, "SELL"), (10.0, "SELL"),
])
def test_verdict_thresholds(composite, expected):
    assert decide(composite, confidence=90)[0] == expected


def test_low_confidence_forces_hold():
    verdict, reason = decide(90.0, confidence=config.MIN_CONFIDENCE_TO_ACT - 1)
    assert verdict == "HOLD" and "not enough data" in reason


def test_interp_clamps_and_interpolates():
    pts = [(0, 0), (10, 100)]
    assert interp(-5, pts) == 0 and interp(5, pts) == 50 and interp(50, pts) == 100


# ── confidence = coverage x agreement ─────────────────────────────────

def test_full_coverage_and_agreement_gives_full_confidence():
    card = combine("X", {"fundamental": F("fundamental", 70), "insider": F("insider", 70),
                         "macro": F("macro", 70), "sentiment": F("sentiment", 70)})
    assert card.composite == pytest.approx(70)
    assert card.coverage == pytest.approx(1.0) and card.agreement == pytest.approx(1.0)
    assert card.confidence == pytest.approx(100.0)
    assert card.verdict == "BUY"


def test_disagreement_lowers_confidence_at_same_coverage():
    agree    = combine("X", {"fundamental": F("fundamental", 65), "insider": F("insider", 65)})
    disagree = combine("X", {"fundamental": F("fundamental", 95), "insider": F("insider", 35)})
    assert agree.coverage == disagree.coverage == pytest.approx(1.0)
    assert disagree.dispersion > 25
    assert disagree.confidence < agree.confidence
    assert disagree.confidence >= 60   # floor: full coverage, zero agreement → 60


def test_missing_factor_excluded_from_composite_but_lowers_coverage():
    card = combine("X", {"fundamental": F("fundamental", 80), "insider": F("insider", None, 0.0)})
    assert card.composite == pytest.approx(80)               # insider excluded
    w = config.SIGNAL_WEIGHTS
    assert card.coverage == pytest.approx(w["fundamental"] / (w["fundamental"] + w["insider"]))
    assert card.agreement == 0.5                              # single factor: unknown
    assert card.confidence < config.CONFIDENCE_THRESHOLD


def test_no_data_at_all_is_hold_with_zero_confidence():
    card = combine("X", {"fundamental": F("fundamental", None, 0), "macro": F("macro", None, 0)})
    assert card.verdict == "HOLD" and card.confidence == 0 and card.composite == 50


def test_weights_matter():
    card = combine("X", {"insider": F("insider", 90), "sentiment": F("sentiment", 30)})
    w = config.SIGNAL_WEIGHTS
    assert card.composite == pytest.approx((90 * w["insider"] + 30 * w["sentiment"]) /
                                           (w["insider"] + w["sentiment"]))


# ── per-factor scoring from raw metrics ───────────────────────────────

def test_fundamental_from_raw_yfinance_fields():
    info = {"forward_pe": 15, "revenue_growth": 0.10, "operating_margins": 0.20,
            "debt_to_equity": 50, "free_cashflow": 5e9, "market_cap": 1e11,
            "source_url": "https://finance.yahoo.com/quote/X/key-statistics/"}
    f = score_fundamental(info, "X")
    subs = {m.name: m.score for m in f.metrics}
    assert subs == pytest.approx({"pe": 70, "revenue_growth": 62, "operating_margin": 68,
                                  "debt_to_equity": 70, "fcf_yield": 70})
    assert f.coverage == 1.0 and f.score == pytest.approx(68)
    assert all(m.source == "Yahoo Finance (yfinance)" and m.url for m in f.metrics)


def test_fundamental_partial_data_reports_missing():
    f = score_fundamental({"pe_ratio": 30, "revenue_growth": None}, "X")
    assert f.coverage == pytest.approx(1 / 5)
    assert "revenue growth" in f.missing and "debt/equity" in f.missing
    assert score_fundamental({"error": "timeout"}, "X").score is None


def test_insider_scoring_cluster_grants_and_selling():
    base = {"form4_filings": 3, "form4_parsed": 3, "window_days": 90, "source_url": "u"}
    assert score_insider({**base, "cluster_buy": True, "buy_value": 1e6, "sell_value": 0}).score == 85
    only_grants = score_insider({**base, "buy_value": 0, "sell_value": 0, "other_codes": {"A": 3}})
    assert only_grants.score == 50
    selling = score_insider({**base, "buy_value": 0, "sell_value": 1e6})
    assert selling.score == pytest.approx(35)
    buying = score_insider({**base, "buy_value": 1e6, "sell_value": 0})
    assert buying.score == pytest.approx(80)
    partial = score_insider({**base, "form4_parsed": 1, "buy_value": 0, "sell_value": 0})
    assert partial.coverage == pytest.approx(1 / 3) and partial.missing
    assert score_insider({"form4_filings": 0, "form4_parsed": 0}).coverage == 1.0
    assert score_insider({"error": "CIK not found"}).score is None


def test_macro_and_sentiment_missing_keys():
    m = score_macro({"yield_curve": {"error": "FRED_API_KEY not set"}, "fed": {"error": "x"},
                     "vix": {"vix": 18.0}})
    assert m.coverage == pytest.approx(1 / 3) and m.score == pytest.approx(interp(18, [(16, 60), (20, 50)]))
    s = score_sentiment({"error": "TAVILY_API_KEY not set", "sentiment_score": 50, "articles": []})
    assert s.score is None and s.coverage == 0
    s2 = score_sentiment({"positive": 4, "negative": 1, "neutral": 0, "articles": []})
    assert s2.score == pytest.approx(50 + 40 * 3 / 7) and s2.coverage == 1.0


def test_score_ticker_end_to_end_and_lowest_coverage():
    raw = {
        "fundamental": {"forward_pe": 15, "revenue_growth": 0.1, "operating_margins": 0.2,
                        "debt_to_equity": 50, "free_cashflow": 5e9, "market_cap": 1e11,
                        "current_price": 123.0},
        "insider": {"error": "SEC down"},
        "macro": {"yield_curve": {"spread_2s10s": 0.3, "curve_shape": "normal"},
                  "fed": {"trajectory": "pausing", "current_rate": 4.3},
                  "vix": {"vix": 20.0}},
    }
    card = score_ticker("x", raw, ["fundamental", "insider", "macro"])
    assert card.ticker == "X" and card.price == 123.0
    assert card.factors["insider"].score is None
    assert card.lowest_coverage_factor().name == "insider"
    d = card.to_dict()
    json.dumps(d)   # serialisable for result_json
    assert d["factors"]["fundamental"]["metrics"][0]["source"]


# ── orchestrator: reflection triggers on COMPUTED confidence ──────────

def test_reflection_refetches_lowest_coverage_factor_with_targeted_prompt(monkeypatch):
    from afde_agents import orchestrator_agent as orch

    full_fund = {"forward_pe": 15, "revenue_growth": 0.1, "operating_margins": 0.2,
                 "debt_to_equity": 50, "free_cashflow": 5e9, "market_cap": 1e11, "current_price": 10}
    good_insider = {"form4_filings": 2, "form4_parsed": 2, "buy_value": 0, "sell_value": 0}
    good_macro = {"yield_curve": {"spread_2s10s": 0.3}, "fed": {"trajectory": "pausing"},
                  "vix": {"vix": 20.0}}
    calls = {"refetch": [], "prompts": {}}

    async def collect_raw(ticker, names, attempt=1):
        return {"fundamental": full_fund, "insider": {"error": "SEC timeout"}, "macro": good_macro}

    async def refetch(ticker, factor, raw, attempt):
        calls["refetch"].append((factor, attempt))
        return {**raw, factor: good_insider}

    monkeypatch.setattr(orch.data_layer, "collect_raw", collect_raw)
    monkeypatch.setattr(orch.data_layer, "refetch", refetch)

    def fake_agent(name):
        async def run(ticker, ctx, doc):
            calls["prompts"].setdefault(name, []).append(ctx)
            # An LLM trying to self-report a score must have no effect
            return AgentSignal(agent=name, score=99, confidence=99,
                               summary='{"score": 99} I am very bullish', data_points=[])
        return run

    for n in ("fundamental", "insider", "macro"):
        monkeypatch.setitem(orch._AGENT_RUNNERS, n, fake_agent(n))

    goal = GoalContext(raw_goal="Long term X?", ticker="X", tickers=["X"],
                       goal_type=GoalType.LONG_TERM, timeframe="", mode=AnalysisMode.SINGLE)
    signals, loops, card = asyncio.run(orch._run_single_ticker("X", goal))

    assert calls["refetch"] == [("insider", 2)]      # only the weakest factor, wider window
    assert loops == 2
    rerun_prompt = calls["prompts"]["insider"][-1]
    assert "[TARGETED RE-RUN]" in rerun_prompt and "insider" in rerun_prompt
    assert "Missing:" in rerun_prompt and "days_back=180" in rerun_prompt
    assert "COMPUTED FACTOR (insider)" in rerun_prompt
    # Scores/confidence come from the scorecard, not the agents' 99s
    assert signals["insider"].score == 50.0 and signals["insider"].confidence == 100.0
    assert signals["fundamental"].score == pytest.approx(68.0)
    assert card.confidence >= config.CONFIDENCE_THRESHOLD


def test_reflection_stops_when_nothing_left_to_fix(monkeypatch):
    from afde_agents import orchestrator_agent as orch
    n_refetch = []

    async def collect_raw(ticker, names, attempt=1):
        return {"fundamental": {"error": "down"}, "insider": {"error": "down"},
                "macro": {"yield_curve": {"error": "x"}, "fed": {"error": "x"}, "vix": {"error": "x"}}}

    async def refetch(ticker, factor, raw, attempt):
        n_refetch.append(factor)
        return raw

    async def agent(ticker, ctx, doc):
        return AgentSignal(agent="a", score=50, confidence=0, summary="", data_points=[])

    monkeypatch.setattr(orch.data_layer, "collect_raw", collect_raw)
    monkeypatch.setattr(orch.data_layer, "refetch", refetch)
    for n in ("fundamental", "insider", "macro"):
        monkeypatch.setitem(orch._AGENT_RUNNERS, n, agent)
    monkeypatch.setattr(orch, "MAX_LOOPS", 10)
    goal = GoalContext("q", "X", ["X"], GoalType.LONG_TERM, "", AnalysisMode.SINGLE)
    _, loops, card = asyncio.run(orch._run_single_ticker("X", goal))
    assert sorted(n_refetch) == ["fundamental", "insider", "macro"]   # each tried once
    assert loops == 4 and card.verdict == "HOLD" and card.confidence == 0


# ── debate: judge explains, cannot override ───────────────────────────

class _FakeLLM:
    def __init__(self):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kw):
        self.calls.append(kw)
        system = kw["messages"][0]["content"]
        if "Judge" in system:
            body = {"decision": "SELL", "confidence": 99, "reasoning": "Bears win.", "winning_side": "bear"}
        else:
            body = {"case": "argument", "key_signals": []}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(body)))])


def test_judge_cannot_override_and_must_cite_numbers(monkeypatch):
    from debate import debate_engine
    fake = _FakeLLM()
    monkeypatch.setattr(debate_engine, "get_async_client", lambda: fake)
    card = combine("X", {"fundamental": F("fundamental", 72), "insider": F("insider", 68)})
    assert card.verdict == "BUY"
    signals = {n: AgentSignal(agent=n, score=50, confidence=0, summary="s", data_points=[])
               for n in ("fundamental", "insider")}

    v = asyncio.run(debate_engine.run_debate_engine("X", signals, card))
    assert v.decision.value == "BUY"                       # judge said SELL — ignored
    assert v.confidence == pytest.approx(round(card.confidence, 1))
    assert f"{card.composite:.1f}" in v.judge_reasoning    # numbers injected when not cited
    judge_call = [c for c in fake.calls if "Judge" in c["messages"][0]["content"]][0]
    import llm
    expected = llm.sampling_kwargs(0, seed=config.JUDGE_SEED)
    assert {k: judge_call.get(k) for k in expected} == expected
    assert v.bull_score + v.bear_score == pytest.approx(100)
