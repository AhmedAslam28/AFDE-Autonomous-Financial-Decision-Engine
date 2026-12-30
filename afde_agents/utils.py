"""afde_agents/utils.py — helpers shared by the specialist agents."""
from __future__ import annotations
import json
import re


def parse_json_output(raw: str) -> dict:
    """
    Best-effort extraction of a JSON object from an LLM reply (plain JSON,
    ```json fenced blocks, or JSON embedded in prose). Never raises; returns {}
    when nothing parseable is found.
    """
    raw = (raw or "").strip()
    candidates = []
    if "```" in raw:
        for p in raw.split("```"):
            p = p.strip()
            if p.startswith("json"):
                p = p[4:].strip()
            if p.startswith("{"):
                candidates.append(p)
    candidates.append(raw)
    m = re.search(r"\{.*\}", raw, re.DOTALL)   # outermost braces
    if m:
        candidates.append(m.group())
    for c in candidates:
        try:
            out = json.loads(c)
            if isinstance(out, dict):
                return out
        except (ValueError, TypeError):
            continue
    return {}


def as_str_list(v) -> list[str]:
    """data_points must be a list of strings for the UI/audit trail."""
    if not isinstance(v, list):
        return []
    return [str(x) for x in v if x is not None]
