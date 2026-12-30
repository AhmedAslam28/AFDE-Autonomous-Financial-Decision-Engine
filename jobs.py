"""
jobs.py — scheduled jobs (APScheduler), shared by worker.py and the optional
in-web scheduler (RUN_SCHEDULER_IN_WEB=1 for single-process development).

All times are timezone-aware in BRIEF_TIMEZONE (default Asia/Kolkata):
  macro regime    06:45      (context label shown in the UI)
  morning brief   BRIEF_TIME (default 07:00)
  price alerts    08:00
  forward tracker 08:30      (resolves verdicts 30 days old against SPY)

Every job logs its failures instead of swallowing them.
"""
from __future__ import annotations
import asyncio
import logging
from zoneinfo import ZoneInfo

from config import BRIEF_TIME, BRIEF_TIMEZONE, OPENAI_API_KEY

logger = logging.getLogger("afde.jobs")


def _run(name: str, coro_fn) -> None:
    """Run one async job in a fresh event loop; log the outcome or the traceback."""
    try:
        result = asyncio.run(coro_fn())
        logger.info("job %s finished: %s", name, result)
    except Exception:
        logger.exception("job %s failed", name)


def job_macro_regime() -> None:
    if not OPENAI_API_KEY:
        logger.warning("job macro_regime skipped: OPENAI_API_KEY not set")
        return
    from features.macro_regime import classify_regime
    _run("macro_regime", classify_regime)


def job_morning_brief() -> None:
    from features.email_notifications import send_morning_brief
    _run("morning_brief", send_morning_brief)


def job_alerts() -> None:
    from features.alerts import check_all_alerts
    _run("alerts", check_all_alerts)


def job_forward_tracking() -> None:
    from features.backtest import check_outcomes
    _run("forward_tracking", check_outcomes)


def parse_hhmm(value: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in value.strip().split(":"))
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError
        return h, m
    except ValueError:
        raise ValueError(f"BRIEF_TIME must be HH:MM (24h), got {value!r}")


def add_jobs(scheduler) -> None:
    tz = ZoneInfo(BRIEF_TIMEZONE)
    bh, bm = parse_hhmm(BRIEF_TIME)
    opts = dict(timezone=tz, misfire_grace_time=3600, coalesce=True, max_instances=1,
                replace_existing=True)
    scheduler.add_job(job_macro_regime,     "cron", hour=6,  minute=45, id="macro",    **opts)
    scheduler.add_job(job_morning_brief,    "cron", hour=bh, minute=bm, id="brief",    **opts)
    scheduler.add_job(job_alerts,           "cron", hour=8,  minute=0,  id="alerts",   **opts)
    scheduler.add_job(job_forward_tracking, "cron", hour=8,  minute=30, id="tracking", **opts)
    logger.info("Scheduled jobs (tz=%s): brief %02d:%02d, macro 06:45, alerts 08:00, tracking 08:30",
                BRIEF_TIMEZONE, bh, bm)


def start_background_scheduler():
    """In-process scheduler for single-process dev (RUN_SCHEDULER_IN_WEB=1)."""
    from apscheduler.schedulers.background import BackgroundScheduler
    sched = BackgroundScheduler(timezone=ZoneInfo(BRIEF_TIMEZONE))
    add_jobs(sched)
    sched.start()
    return sched
