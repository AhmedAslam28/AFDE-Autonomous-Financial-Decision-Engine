"""
scoring/ — deterministic decision layer.

  data_layer.collect_raw()  raw metrics from yfinance / SEC / FRED / news
  factors.score_*()         raw metrics → per-factor 0-100 scores + coverage
  engine.combine()          weighted composite, BUY/HOLD/SELL via config
                            thresholds, confidence from coverage × agreement

LLM agents and the debate explain the Scorecard; they cannot change it.
"""
from scoring.model import Metric, FactorScore, Scorecard
from scoring.engine import combine, decide, score_ticker, factor_context, scorecard_text

__all__ = ["Metric", "FactorScore", "Scorecard",
           "combine", "decide", "score_ticker", "factor_context", "scorecard_text"]
