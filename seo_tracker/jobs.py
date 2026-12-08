"""Job entry points shared by the scheduler, the CLI and the web UI. Each job takes a file lock."""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
from datetime import datetime, timezone

import httpx

from . import analytics, audit, backlinks, gsc, psi, serp
from .config import settings
from .db import connect
from .google_auth import ServiceAccount
from .providers.serp import choose_provider

log = logging.getLogger(__name__)


class JobBusy(RuntimeError):
    pass


@contextlib.contextmanager
def job_lock(name: str):
    s = settings()
    d = os.path.join(s.data_dir, "locks")
    os.makedirs(d, exist_ok=True)
    f = open(os.path.join(d, f"{name}.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise JobBusy(f"job {name} is already running")
    try:
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def _record(conn, job, fn):
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rid = conn.execute("INSERT INTO job_runs(job, started_at, status) VALUES(?,?,?)", (job, started, "running")).lastrowid
    conn.commit()
    try:
        res = fn()
        conn.execute("UPDATE job_runs SET finished_at=?, status='done', detail=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(timespec="seconds"), str(res)[:1000], rid))
        conn.commit()
        return res
    except Exception as e:
        conn.execute("UPDATE job_runs SET finished_at=?, status='failed', detail=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(timespec="seconds"), str(e)[:1000], rid))
        conn.commit()
        raise


def mark_interrupted(conn) -> None:
    """At startup nothing can be running: close rows left 'running' by a killed container."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute("UPDATE job_runs SET status='interrupted', finished_at=? WHERE status='running'", (now,))
    conn.execute("UPDATE audit_runs SET status='interrupted', finished_at=? WHERE status='running'", (now,))
    conn.execute("UPDATE backlink_sources SET status='interrupted' WHERE status='running'")
    conn.commit()


def save_alerts(conn, site, alerts: list[dict], day: str) -> list[dict]:
    new = []
    for a in alerts:
        cur = conn.execute("INSERT OR IGNORE INTO alerts(site_id, date, kind, subject, detail) VALUES(?,?,?,?,?)",
                           (site["id"], day, a["kind"], a["subject"], a["detail"]))
        if cur.rowcount:
            new.append(a)
    conn.commit()
    url = settings().alert_webhook_url
    if new and url:
        text = f"seo-tracker {site['domain']}: {len(new)} alert(s)\n" + "\n".join(
            f"- {a['kind']} {a['subject']}: {a['detail']}" for a in new[:15])
        try:
            httpx.post(url, json={"content": text[:1900]}, timeout=20)
        except httpx.HTTPError as e:
            log.warning("alert webhook failed: %s", e)
    return new


def sites(conn):
    return conn.execute("SELECT * FROM sites ORDER BY id").fetchall()


def gsc_sync(domain: str | None = None, max_days: int | None = None, progress=None) -> dict:
    s = settings()
    conn = connect(s.db_path)
    out = {}
    with job_lock("gsc"):
        client = gsc.GSCClient(ServiceAccount.from_b64(s.gsc_json_b64))
        for site in sites(conn):
            if domain and site["domain"] != domain:
                continue
            res = _record(conn, f"gsc:{site['domain']}",
                          lambda: gsc.sync_site(conn, client, site, max_days=max_days, progress=progress))
            rows = analytics.keyword_report(conn, site["id"])
            day = analytics.period(conn, site["id"], 1)[1]
            res["alerts"] = len(save_alerts(conn, site, analytics.keyword_alerts(rows), day))
            out[site["domain"]] = res
    return out


def audit_run(domain: str | None = None, progress=None) -> dict:
    s = settings()
    conn = connect(s.db_path)
    out = {}
    with job_lock("audit"):
        for site in sites(conn):
            if domain and site["domain"] != domain:
                continue
            out[site["domain"]] = _record(conn, f"audit:{site['domain']}",
                                          lambda: audit.run_audit(conn, site, progress=progress))
    return out


def psi_run(domain: str | None = None, progress=None) -> dict:
    s = settings()
    conn = connect(s.db_path)
    out = {}
    with job_lock("psi"):
        for site in sites(conn):
            if domain and site["domain"] != domain:
                continue
            account = ServiceAccount.from_b64(s.gsc_json_b64, scope="openid") if s.gsc_json_b64 else None
            out[site["domain"]] = _record(conn, f"psi:{site['domain']}", lambda: psi.run_psi(
                conn, site, s.psi_api_key, progress=progress, account=account))
    return out


def serp_run(domain: str | None = None, limit: int | None = None) -> dict:
    s = settings()
    conn = connect(s.db_path)
    provider = choose_provider(s)
    out = {}
    with job_lock("serp"):
        for site in sites(conn):
            if domain and site["domain"] != domain:
                continue
            res = _record(conn, f"serp:{site['domain']}", lambda: serp.run_serp(
                conn, site, provider, s.serp_monthly_cap, depth=s.serp_depth,
                devices=[d.strip() for d in s.serp_devices.split(",") if d.strip()],
                every_days=s.serp_every_days, limit=limit))
            if res.get("fetched"):
                rows = serp.serp_table(conn, site)
                day = datetime.now(timezone.utc).date().isoformat()
                res["alerts"] = len(save_alerts(conn, site, serp.serp_alerts(rows), day))
            out[site["domain"]] = res
    return out


def backlinks_run(release: str | None = None, domain: str | None = None) -> dict:
    """Process one Common Crawl domain-graph release for all sites' domains + competitors."""
    s = settings()
    conn = connect(s.db_path)
    with job_lock("backlinks"):
        rels = backlinks.releases()
        rel = next((r for r in rels if r["id"] == release), None) if release else rels[0]
        if rel is None:
            raise SystemExit(f"unknown release {release}; known: {', '.join(r['id'] for r in rels[:6])}")
        targets = set()
        for site in sites(conn):
            if domain and site["domain"] != domain:
                continue
            targets.add(site["domain"])
            targets.update(r[0] for r in conn.execute("SELECT domain FROM competitors WHERE site_id=?", (site["id"],)))
        return _record(conn, f"backlinks:{rel['id']}", lambda: backlinks.process_release(
            conn, rel["id"], sorted(targets), base=s.cc_base_url, workdir=os.path.join(s.data_dir, "tmp"),
            released=rel["released"]))


def backlinks_auto() -> dict:
    """Scheduled: process the newest release if not done yet (a new graph appears about every quarter)."""
    conn = connect(settings().db_path)
    newest = backlinks.releases()[0]
    row = conn.execute("SELECT status FROM backlink_sources WHERE name=?", (newest["id"],)).fetchone()
    if row and row[0] == "done":
        return {"status": "up to date", "release": newest["id"]}
    return backlinks_run(newest["id"])
