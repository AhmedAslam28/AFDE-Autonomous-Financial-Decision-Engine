"""Sampling params adapt to the model family (reasoning models reject temperature/seed)."""
import config
import llm


def test_reasoning_model_gets_effort_not_temperature(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "low")
    assert llm.sampling_kwargs(0, seed=7) == {"reasoning_effort": "low"}


def test_classic_model_keeps_temperature_and_seed(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_MODEL", "gpt-4o")
    assert llm.sampling_kwargs(0.4) == {"temperature": 0.4}
    assert llm.sampling_kwargs(0, seed=7) == {"temperature": 0, "seed": 7}


def test_reasoning_prefixes():
    for m in ["gpt-6-luna", "gpt-5-mini", "o3", "o4-mini", "GPT-6-LUNA"]:
        assert llm.is_reasoning_model(m), m
    for m in ["gpt-4o", "gpt-4o-mini", "gpt-4.1-mini"]:
        assert not llm.is_reasoning_model(m), m


def test_agent_model_settings(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "medium")
    assert llm.agent_model_settings().reasoning.effort == "medium"
    monkeypatch.setattr(config, "OPENAI_MODEL", "gpt-4o")
    assert llm.agent_model_settings().reasoning is None
