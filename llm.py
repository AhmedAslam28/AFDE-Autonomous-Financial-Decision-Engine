"""
llm.py — lazily created OpenAI clients.

Modules used to build AsyncOpenAI(...) at import time, which crashes the whole
app when OPENAI_API_KEY is missing. The client is now created on first use and
a missing key fails with a clear message at that point instead.
"""
from __future__ import annotations

import asyncio
import weakref

import config
from config import require_openai_key

# Model families that reject temperature/seed and take reasoning effort instead.
_REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")

# Flask routes call asyncio.run() per request, so each request has its own
# event loop. An AsyncOpenAI client's connection pool is bound to the loop it
# was first used on, so keep one client per loop.
_async_clients: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_sync_client = None


def get_async_client():
    from openai import AsyncOpenAI
    key  = require_openai_key()
    loop = asyncio.get_running_loop()
    client = _async_clients.get(loop)
    if client is None:
        client = AsyncOpenAI(api_key=key)
        _async_clients[loop] = client
    return client


def get_sync_client():
    global _sync_client
    key = require_openai_key()
    if _sync_client is None:
        from openai import OpenAI
        _sync_client = OpenAI(api_key=key)
    return _sync_client


def is_reasoning_model(model: str | None = None) -> bool:
    return (model or config.OPENAI_MODEL).lower().startswith(_REASONING_PREFIXES)


def sampling_kwargs(temperature: float, seed: int | None = None) -> dict:
    """Sampling args for a Chat Completions call on the configured model.

    Reasoning models reject temperature/seed, so they get reasoning_effort instead.
    """
    if is_reasoning_model():
        return {"reasoning_effort": config.OPENAI_REASONING_EFFORT}
    kwargs = {"temperature": temperature}
    if seed is not None:
        kwargs["seed"] = seed
    return kwargs


def agent_model_settings():
    """ModelSettings for Agents SDK agents (reasoning effort on reasoning models)."""
    from agents import ModelSettings
    if is_reasoning_model():
        from openai.types.shared import Reasoning
        return ModelSettings(reasoning=Reasoning(effort=config.OPENAI_REASONING_EFFORT))
    return ModelSettings()
