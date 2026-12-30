"""Import smoke tests: the app boots, the pip-installed Agents SDK is used, jobs are scheduled."""
import importlib
import os

import pytest

from conftest import ROOT


def test_app_and_pipeline_modules_import():
    for mod in ("app", "engine", "worker", "jobs", "db", "llm", "security",
                "scoring", "scoring.data_layer", "afde_agents.orchestrator_agent",
                "debate.debate_engine", "mcp_servers.sec_server", "mcp_servers.market_data_server",
                "mcp_servers.macro_server_proc", "mcp_servers.news_server", "features.pdf_export"):
        importlib.import_module(mod)


def test_agents_sdk_comes_from_pip_not_a_vendored_copy():
    import agents
    from agents import Agent, Runner           # noqa: F401  (used by afde_agents/*)
    from agents.mcp import MCPServerStdio      # noqa: F401  (used by server_registry)
    assert not os.path.exists(os.path.join(ROOT, "agents"))
    assert os.path.commonpath([agents.__file__, ROOT]) != ROOT
    assert agents.__version__ == "0.3.0"


def test_mcp_server_factories_construct_without_starting():
    from mcp_servers import server_registry
    for name in ("fundamental", "sentiment", "insider", "macro"):
        servers = server_registry.get_servers_for_agent(name)
        assert servers and all(hasattr(s, "connect") for s in servers)


def test_health_endpoint(flask_app):
    r = flask_app.app.test_client().get("/health")
    assert r.status_code == 200 and r.get_json()["db"] is True


def test_index_renders_for_guest(flask_app):
    r = flask_app.app.test_client().get("/")
    assert r.status_code == 200 and b'name="csrf-token"' in r.data


def test_missing_openai_key_fails_at_point_of_use(monkeypatch, flask_app):
    import config, llm
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    monkeypatch.setattr(llm, "require_openai_key", config.require_openai_key)
    with pytest.raises(EnvironmentError):
        llm.get_sync_client.__wrapped__() if hasattr(llm.get_sync_client, "__wrapped__") else config.require_openai_key()
    r = flask_app.app.test_client().post("/analyse", json={"goal": "Should I buy AAPL?"})
    assert r.status_code == 503


def test_scheduler_jobs_use_brief_time_and_timezone(monkeypatch):
    from apscheduler.schedulers.background import BackgroundScheduler
    import jobs
    sched = BackgroundScheduler()
    jobs.add_jobs(sched)
    brief = sched.get_job("brief")
    assert str(brief.trigger.timezone) == "Asia/Kolkata"
    fields = {f.name: str(f) for f in brief.trigger.fields}
    assert fields["hour"] == "7" and fields["minute"] == "0"
    assert {j.id for j in sched.get_jobs()} == {"macro", "brief", "alerts", "tracking"}

    monkeypatch.setattr(jobs, "BRIEF_TIME", "6:15")
    monkeypatch.setattr(jobs, "BRIEF_TIMEZONE", "America/New_York")
    sched2 = BackgroundScheduler()
    jobs.add_jobs(sched2)
    b2 = sched2.get_job("brief")
    assert str(b2.trigger.timezone) == "America/New_York"
    assert {f.name: str(f) for f in b2.trigger.fields}["hour"] == "6"
    with pytest.raises(ValueError):
        jobs.parse_hhmm("25:00")


def test_job_failures_are_logged_not_swallowed(caplog):
    import jobs

    async def boom():
        raise RuntimeError("kaboom")
    jobs._run("unit", boom)
    assert any("job unit failed" in r.message for r in caplog.records)


def test_worker_rejects_unknown_job():
    import worker
    assert worker.main(["--once", "nope"]) == 2
