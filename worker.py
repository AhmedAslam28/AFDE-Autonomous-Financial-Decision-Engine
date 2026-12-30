"""
worker.py — background worker: runs the scheduled jobs (forward-tracking
resolution, morning brief, price alerts, macro regime) in its own process.

    python worker.py            # run the scheduler (blocks)
    python worker.py --once tracking|brief|alerts|macro   # run one job now

Keeping jobs out of the web process means they run exactly once no matter how
many web workers exist, and a slow job never ties up request threads.
"""
from __future__ import annotations
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from db import init_db
import jobs

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("afde.worker")

ONE_OFF = {
    "tracking": jobs.job_forward_tracking,
    "brief":    jobs.job_morning_brief,
    "alerts":   jobs.job_alerts,
    "macro":    jobs.job_macro_regime,
}


def main(argv: list[str]) -> int:
    init_db()
    if len(argv) >= 2 and argv[0] == "--once":
        fn = ONE_OFF.get(argv[1])
        if not fn:
            logger.error("Unknown job %r. Choose from: %s", argv[1], ", ".join(ONE_OFF))
            return 2
        fn()
        return 0

    from apscheduler.schedulers.blocking import BlockingScheduler
    from zoneinfo import ZoneInfo
    sched = BlockingScheduler(timezone=ZoneInfo(jobs.BRIEF_TIMEZONE))
    jobs.add_jobs(sched)
    logger.info("AFDE worker started")
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("AFDE worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
