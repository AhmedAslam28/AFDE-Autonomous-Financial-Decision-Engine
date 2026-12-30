"""agents/sentiment_agent.py — Sentiment Analysis Agent"""
from __future__ import annotations
import logging, sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents import Agent, Runner
from llm import agent_model_settings
from config import OPENAI_API_KEY, OPENAI_MODEL, SENTIMENT_PROMPT, AgentSignal, DocumentContext
from mcp_servers.server_registry import get_servers_for_agent
from afde_agents.utils import parse_json_output, as_str_list

logger = logging.getLogger(__name__)


async def run_sentiment_agent(
    ticker: str,
    extra_context: str = "",
    doc_context: DocumentContext | None = None,
) -> AgentSignal:
    user_message = f"""Analyse news sentiment for: {ticker.upper()}
Use search_news and get_stock_info tools.
{extra_context}
Return JSON only: {{"summary": "...", "data_points": [...], "source": "live"}}"""

    servers = []
    try:
        for srv in get_servers_for_agent("sentiment"):
            await srv.__aenter__()
            servers.append(srv)
        agent = Agent(name="Sentiment Agent", instructions=SENTIMENT_PROMPT,
                      model=OPENAI_MODEL, model_settings=agent_model_settings(),
                      mcp_servers=servers)
        result = await Runner.run(agent, input=user_message, max_turns=4)
        raw = str(result.final_output) if result.final_output else "{}"
    except Exception as e:
        logger.warning("sentiment agent failed for %s: %s", ticker, e)
        return AgentSignal(agent="sentiment", score=50.0, confidence=0.0,
                           summary=f"Sentiment agent failed: {e}", data_points=[], source="error")
    finally:
        for srv in servers:
            try: await srv.__aexit__(None, None, None)
            except Exception: pass

    # Explanation only: score/confidence are filled in by the orchestrator from
    # the deterministic scoring layer (scoring/), never from LLM text.
    out = parse_json_output(raw)
    return AgentSignal(
        agent="sentiment",
        score=50.0,
        confidence=0.0,
        summary=str(out.get("summary") or "Sentiment analysis completed."),
        data_points=as_str_list(out.get("data_points")),
        source="live",
    )