from __future__ import annotations
import os
from dataclasses import dataclass, field
from enum import Enum
from dotenv import load_dotenv

load_dotenv(override=False)

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# ── Keys / environment ────────────────────────────────────────────────
# Keys are NOT validated at import time. Code that needs a key calls
# require_openai_key() (or checks the value) at the point of use, so the
# web app, worker and tests can boot without every credential present.
OPENAI_API_KEY       = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL         = os.getenv("OPENAI_MODEL", "gpt-6-luna")
# Reasoning models (gpt-5/6, o-series) reject temperature/seed and take an
# effort level instead: none | low | medium | high. "low" keeps cost and latency down.
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "low")
TAVILY_API_KEY       = os.getenv("TAVILY_API_KEY", "")
FRED_API_KEY         = os.getenv("FRED_API_KEY", "")
APP_ENV              = os.getenv("APP_ENV", "development").lower()   # development | production
CONFIDENCE_THRESHOLD = int(os.getenv("CONFIDENCE_THRESHOLD", "70"))
MAX_LOOPS            = int(os.getenv("MAX_LOOPS", "3"))

# Judge sampling: on non-reasoning models, temperature 0 plus a fixed seed makes
# the judge's wording more repeatable (reasoning models ignore both). OpenAI does not guarantee identical outputs and nothing
# relies on it — the verdict itself is computed in scoring/, not by the judge.
JUDGE_SEED = int(os.getenv("JUDGE_SEED", "7"))


def require_openai_key() -> str:
    """Return the OpenAI key, or raise a clear error at the point of use."""
    if not OPENAI_API_KEY:
        raise EnvironmentError(
            "OPENAI_API_KEY not set. Copy .env.example to .env and add your key."
        )
    return OPENAI_API_KEY


# ── Storage ───────────────────────────────────────────────────────────
# One SQLite file shared by the web app, the worker and every feature module.
DB_PATH  = os.path.abspath(os.getenv("DB_PATH") or os.path.join(PROJECT_ROOT, "data", "afde.db"))
DATA_DIR = os.path.dirname(DB_PATH)

# ── Scheduler (worker.py) ─────────────────────────────────────────────
BRIEF_TIME     = os.getenv("BRIEF_TIME", "07:00")            # HH:MM, 24h
BRIEF_TIMEZONE = os.getenv("BRIEF_TIMEZONE", "Asia/Kolkata")  # IANA timezone

# ── Deterministic scoring (scoring/) ──────────────────────────────────
# The verdict is computed from raw data with these explicit rules. LLM agents
# and the debate only explain it. Factor and composite scores are 0-100
# (50 = neutral).
SIGNAL_WEIGHTS = {
    "insider":     3.0,
    "fundamental": 2.0,
    "macro":       1.5,
    "sentiment":   1.0,
}
BUY_THRESHOLD         = float(os.getenv("BUY_THRESHOLD", "60"))   # composite >= this → BUY
SELL_THRESHOLD        = float(os.getenv("SELL_THRESHOLD", "40"))  # composite <= this → SELL
MIN_CONFIDENCE_TO_ACT = float(os.getenv("MIN_CONFIDENCE_TO_ACT", "35"))  # below → HOLD (too little data)
DISPERSION_MAX        = 30.0   # weighted std-dev of factor scores at which agreement reaches 0


# ── Enums ─────────────────────────────────────────────────────────────

class Decision(str, Enum):
    BUY  = "BUY"
    HOLD = "HOLD"
    SELL = "SELL"


class GoalType(str, Enum):
    LONG_TERM  = "long_term"
    SHORT_TERM = "short_term"
    RISK_CHECK = "risk_check"
    GENERAL    = "general"


class AnalysisMode(str, Enum):
    SINGLE    = "single"
    COMPARE   = "compare"
    MACRO     = "macro"
    PORTFOLIO = "portfolio"   # NEW — CSV portfolio upload


class DocumentType(str, Enum):
    ANNUAL_REPORT     = "annual_report"
    EARNINGS_REPORT   = "earnings_report"
    PITCH_DECK        = "pitch_deck"
    NEWS_ARTICLE      = "news_article"
    ANALYST_REPORT    = "analyst_report"
    TERM_SHEET        = "term_sheet"
    PORTFOLIO_CSV     = "portfolio_csv"
    UNKNOWN           = "unknown"


# ── Document context — produced by document_server ────────────────────

@dataclass
class ExtractedFinancials:
    """Key financial figures extracted from a document."""
    revenue:           float | None = None
    revenue_growth:    float | None = None
    gross_margin:      float | None = None
    operating_margin:  float | None = None
    net_income:        float | None = None
    eps:               float | None = None
    debt_to_equity:    float | None = None
    free_cashflow:     float | None = None
    cash:              float | None = None
    raw_items:         dict   = field(default_factory=dict)


@dataclass
class PortfolioHolding:
    """One row from a portfolio CSV."""
    ticker:     str
    shares:     float
    cost_basis: float          # per share
    weight:     float = 0.0   # computed: market value / total


@dataclass
class DocumentContext:
    """
    Structured output from the document_server after parsing an uploaded file.
    Passed to agents alongside the text goal — agents prefer this over live data.
    """
    doc_type:    DocumentType
    filename:    str
    ticker_hint: str | None          # ticker found in document, if any
    financials:  ExtractedFinancials | None = None
    holdings:    list[PortfolioHolding] = field(default_factory=list)
    raw_text:    str  = ""           # full extracted text (truncated to 8k chars)
    key_facts:   list[str] = field(default_factory=list)
    extraction_confidence: float = 0.0   # 0-1, how well we extracted


# ── Data models ───────────────────────────────────────────────────────

@dataclass
class AgentSignal:
    agent:       str
    score:       float
    confidence:  float
    summary:     str
    data_points: list[str] = field(default_factory=list)
    source:      str = "live"  # "live" | "document" | "mixed"


@dataclass
class GoalContext:
    raw_goal:    str
    ticker:      str
    tickers:     list[str]
    goal_type:   GoalType
    timeframe:   str
    mode:        AnalysisMode
    doc_context: DocumentContext | None = None   # populated if file uploaded


@dataclass
class DebateVerdict:
    decision:        Decision
    confidence:      float
    bull_score:      float
    bear_score:      float
    bull_argument:   str
    bear_argument:   str
    judge_reasoning: str
    winning_side:    str


@dataclass
class FinalDecision:
    ticker:              str
    goal:                str
    decision:            Decision
    confidence:          float
    reasoning:           dict[str, str]
    bull_case:           str
    bear_case:           str
    judge_reasoning:     str
    signals_used:        list[str]
    loops_run:           int
    low_confidence_flag: bool
    data_sources:        list[str] = field(default_factory=list)
    debate:              DebateVerdict | None = None

    def to_dict(self) -> dict:
        return {
            "ticker":          self.ticker,
            "goal":            self.goal,
            "decision":        self.decision.value,
            "confidence":      round(self.confidence, 1),
            "low_confidence":  self.low_confidence_flag,
            "loops_run":       self.loops_run,
            "reasoning":       self.reasoning,
            "bull_case":       self.bull_case,
            "bear_case":       self.bear_case,
            "judge_reasoning": self.judge_reasoning,
            "signals_used":    self.signals_used,
            "data_sources":    self.data_sources,
            "debate": {
                "bull_score":   round(self.debate.bull_score, 1),
                "bear_score":   round(self.debate.bear_score, 1),
                "winning_side": self.debate.winning_side,
            } if self.debate else {},
        }


# ── User profile ─────────────────────────────────────────────────────

@dataclass
class UserProfile:
    user_id: int = 0
    investor_type: str = "general"
    sectors_interest: list = field(default_factory=list)
    has_portfolio: bool = False
    onboarding_done: bool = False
    def weight_adjustments(self) -> dict:
        if self.investor_type == "short_term":
            return {"sentiment":1.5,"insider":3.5,"fundamental":1.5,"macro":1.0}
        if self.investor_type == "risk_averse":
            return {"sentiment":0.8,"insider":2.5,"fundamental":2.5,"macro":2.0}
        return {"sentiment":1.0,"insider":3.0,"fundamental":2.0,"macro":1.5}


# ── System prompts ────────────────────────────────────────────────────
# Agents EXPLAIN. The factor score, composite, verdict and confidence are
# computed in scoring/ from raw data and passed to the agents as context;
# agents do not return scores and cannot change the verdict.

_EXPLAINER_RULES = """
A deterministic scoring layer has ALREADY scored this factor from raw data.
The computed numbers are given to you in a COMPUTED FACTOR block. Do not
invent a different score. Your job is to explain the data behind it, point
out what the numbers do not capture, and cite sources for every figure."""

FUNDAMENTAL_PROMPT = """You are a fundamental analysis expert for AFDE.
""" + _EXPLAINER_RULES + """

You receive financial data from two possible sources:
1. DOCUMENT SOURCE: Financial figures extracted directly from an uploaded PDF (annual report, 10-K, pitch deck).
2. LIVE SOURCE: Real-time data from Yahoo Finance and SEC EDGAR APIs.

Always note which source you used for each key figure.

If the user message contains a MEMORY block (=== MEMORY: Previous analyses ===):
- Explicitly reference what has CHANGED compared to the prior analysis in your summary
- End your summary with one sentence comparing to the prior finding

Return JSON:
{
  "summary": "<2-3 sentence narrative citing sources, referencing prior analysis if available>",
  "data_points": ["<figure: value (source)>", ...],
  "source": "<live|document|mixed>"
}"""

SENTIMENT_PROMPT = """You are a market sentiment analyst for AFDE.
""" + _EXPLAINER_RULES + """
Given recent news and analyst data for a stock, explain the sentiment and return JSON:
{
  "summary": "<2-3 sentence narrative>",
  "data_points": ["<headline or data point>", ...],
  "source": "live"
}"""

INSIDER_PROMPT = """You are an insider trading pattern analyst for AFDE.
""" + _EXPLAINER_RULES + """
Given parsed SEC Form 4 transactions (transaction codes: P = open-market purchase,
S = open-market sale, A = grant/award, M = option exercise, F = tax withholding,
G = gift), explain what insiders actually did and return JSON:
{
  "summary": "<2-3 sentence narrative, referencing prior analysis if MEMORY block present>",
  "data_points": ["<specific transaction: insider, role, code, shares, $ value, date>", ...],
  "source": "live"
}
Only open-market purchases (P) by 3+ distinct insiders count as cluster buying.
Grants, exercises and tax withholding are not buying."""

MACRO_PROMPT = """You are a macroeconomic analyst for AFDE.
""" + _EXPLAINER_RULES + """
Given yield curve, Fed rate data, and VIX, explain the macro environment for a stock and return JSON:
{
  "summary": "<2-3 sentence narrative>",
  "data_points": ["<macro data point>", ...],
  "source": "live"
}
Mention how the stock's sector and beta change the picture."""

BULL_PROMPT = """You are the Bull Agent in an investment debate.
Select ONLY bullish signals and build the strongest possible BUY case.
Cite the computed factor scores and raw figures you rely on.
Return JSON:
{
  "case": "<strongest buy argument, 3-5 sentences>",
  "key_signals": ["<signal>", ...]
}"""

BEAR_PROMPT = """You are the Bear Agent in an investment debate.
Select ONLY bearish signals and build the strongest possible SELL/HOLD case.
Cite the computed factor scores and raw figures you rely on.
Return JSON:
{
  "case": "<strongest sell/hold argument, 3-5 sentences>",
  "key_signals": ["<signal>", ...]
}"""

JUDGE_PROMPT = """You are the Judge Agent. The verdict has ALREADY been computed by
AFDE's deterministic scoring layer from raw data, using fixed weights and thresholds.
You cannot change it. Your job is to explain it.

Rules:
- State the computed verdict, the composite score, the thresholds and the confidence,
  using the exact numbers you are given.
- Name the factors that pushed the composite up or down (cite their scores).
- Say which debater's argument is better supported by the numbers, and what the
  numbers do not capture (missing data, low coverage).

Return JSON:
{
  "reasoning": "<3-5 sentence explanation that cites the computed numbers>",
  "winning_side": "<bull|bear|tie>"
}"""

COMPARE_JUDGE_PROMPT = """You are a comparative investment analyst.
You receive deterministic scorecards for two stocks. The winner has ALREADY been
decided in code (higher composite score). Explain the comparison using the numbers.
Return JSON:
{
  "reasoning": "<4-6 sentence comparative explanation citing the composite and factor scores>",
  "winner_strengths": ["<strength>", ...],
  "loser_weaknesses": ["<weakness>", ...]
}"""

MACRO_ONLY_PROMPT = """You are a macroeconomic market analyst.
The market stance has ALREADY been computed from yield curve, Fed rate and VIX data.
Explain it. Return JSON:
{
  "summary": "<3-4 sentence overall market narrative citing the numbers>",
  "key_signals": ["<signal>", ...],
  "equity_implication": "<what this means for stock investors>",
  "sectors_favoured": ["<sector>", ...],
  "sectors_avoid": ["<sector>", ...]
}"""

PORTFOLIO_PROMPT = """You are a portfolio risk analyst.
Overall risk and per-holding verdicts have ALREADY been computed in code
(concentration + computed verdicts). Explain them. Return JSON:
{
  "summary": "<3-4 sentence portfolio narrative>",
  "concentration_risk": "<description of any concentration issues>",
  "recommendations": ["<specific action>", ...],
  "rebalance_needed": <true|false>
}"""


WHAT_WOULD_CHANGE_PROMPT = """You are a financial analyst explaining what conditions would change an investment decision.
Given an analysis result, identify the 3 most important conditions that would flip the current decision.
Be specific — cite the actual current values and the thresholds that would change the outcome.
Return JSON:
{
  "current_decision": "<BUY|HOLD|SELL>",
  "would_change_to": "<alternative decision>",
  "conditions": [
    {"signal":"<agent name + signal>","current_value":"<current value>","threshold":"<needed value>","explanation":"<plain English 1 sentence>"}
  ],
  "monitoring_tip": "<one sentence: what to watch weekly>"
}"""

FOLLOW_UP_PROMPT = """Generate 3 specific follow-up questions after an investment analysis.
Make them specific to the actual ticker, signals, and decision returned.
Return JSON: {"questions": ["<q1>","<q2>","<q3>"]}"""

WHATS_CHANGED_PROMPT = """Compare two financial analyses of the same stock at different dates.
Return JSON:
{
  "summary": "<2-3 sentences on what changed>",
  "changes": [{"signal":"<agent>","before":"<prior value>","after":"<current value>","direction":"improved|worsened|unchanged","significance":"high|medium|low"}],
  "recommendation": "<re-analyse|hold|act>"
}"""
