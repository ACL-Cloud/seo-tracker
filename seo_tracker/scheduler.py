"""In-process scheduler (APScheduler). Times are UTC; every job takes its own file lock."""
from __future__ import annotations

import logging
import os

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import jobs

log = logging.getLogger(__name__)

SCHEDULE = {
    "gsc": ("41 5 * * *", jobs.gsc_sync),          # daily, data lags 3 days
    "serp": ("23 6 * * *", jobs.serp_run),         # daily check, each keyword refreshed every SERP_EVERY_DAYS
    "audit": ("7 3 * * 1", jobs.audit_run),        # weekly, Monday
    "psi": ("17 4 * * 0", jobs.psi_run),           # weekly, Sunday
    "backlinks": ("13 2 * * 3", jobs.backlinks_auto),  # weekly check for a new Common Crawl graph
}


def _safe(name, fn):
    def run():
        try:
            log.warning("job %s: start", name)
            res = fn()
            log.warning("job %s: done %s", name, str(res)[:300])
        except jobs.JobBusy as e:
            log.warning("job %s skipped: %s", name, e)
        except Exception:
            log.exception("job %s failed", name)
    return run


def start() -> BackgroundScheduler | None:
    if os.environ.get("SEO_SCHEDULER", "1") == "0":
        return None
    sched = BackgroundScheduler(timezone="UTC", job_defaults={"coalesce": True, "max_instances": 1,
                                                              "misfire_grace_time": 6 * 3600})
    disabled = {x.strip() for x in os.environ.get("SEO_DISABLED_JOBS", "").split(",") if x.strip()}
    for name, (cron, fn) in SCHEDULE.items():
        if name in disabled:
            continue
        sched.add_job(_safe(name, fn), CronTrigger.from_crontab(cron, timezone="UTC"), id=name, name=name)
    sched.start()
    return sched
