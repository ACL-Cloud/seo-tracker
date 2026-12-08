"""Google Search Console sync: one request family per day, idempotent (day rows are replaced)."""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from .db import DimCache
from .util import daterange, norm_query

log = logging.getLogger(__name__)
API = "https://www.googleapis.com/webmasters/v3"
ROW_LIMIT = 25000
HISTORY_DAYS = 486      # GSC keeps 16 months
LAG_DAYS = 3            # final data is ~2-3 days behind
REFRESH_DAYS = 4        # re-fetch the most recent days, they may not be final yet


class GSCClient:
    def __init__(self, account, http: httpx.Client | None = None):
        self.account = account
        self.http = http or httpx.Client(timeout=120)

    def _post(self, path: str, body: dict) -> dict:
        for attempt in range(6):
            r = self.http.post(API + path, json=body, headers={"Authorization": f"Bearer {self.account.token()}"})
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                wait = min(120, 5 * 2 ** attempt)
                log.warning("GSC HTTP %s, retry in %ss", r.status_code, wait)
                time.sleep(wait)
                continue
            raise RuntimeError(f"GSC HTTP {r.status_code}: {r.text[:300]}")
        raise RuntimeError("GSC: too many retries")

    def sites(self) -> list[dict]:
        r = self.http.get(API + "/sites", headers={"Authorization": f"Bearer {self.account.token()}"})
        r.raise_for_status()
        return r.json().get("siteEntry", [])

    def query(self, prop: str, day: str, dimensions: list[str]) -> list[dict]:
        rows: list[dict] = []
        start = 0
        while True:
            data = self._post(f"/sites/{quote(prop, safe='')}/searchAnalytics/query", {
                "startDate": day, "endDate": day, "dimensions": dimensions, "type": "web",
                "rowLimit": ROW_LIMIT, "startRow": start, "dataState": "final",
            })
            batch = data.get("rows", [])
            rows.extend(batch)
            if len(batch) < ROW_LIMIT:
                return rows
            start += ROW_LIMIT


def parse_rows(rows: list[dict], dims: list[str]) -> list[dict]:
    """Turn API rows into flat dicts with integer clicks/impressions."""
    out = []
    for r in rows:
        keys = r.get("keys", [])
        if len(keys) != len(dims):
            continue
        d = dict(zip(dims, keys))
        d["clicks"] = int(round(r.get("clicks", 0)))
        d["impressions"] = int(round(r.get("impressions", 0)))
        d["position"] = float(r.get("position", 0.0))
        out.append(d)
    return out


def store_day(conn, site_id: int, day: str, qp_rows: list[dict], q_rows: list[dict], daily_rows: list[dict]):
    qdim = DimCache(conn, "queries", "text")
    pdim = DimCache(conn, "pages", "url")
    with conn:
        conn.execute("DELETE FROM gsc_qp WHERE site_id=? AND date=?", (site_id, day))
        conn.execute("DELETE FROM gsc_q WHERE site_id=? AND date=?", (site_id, day))
        conn.execute("DELETE FROM gsc_daily WHERE site_id=? AND date=?", (site_id, day))
        agg: dict[tuple, list] = {}
        for r in qp_rows:
            k = (qdim.id(norm_query(r["query"])), pdim.id(r["page"]), r["country"], r["device"].lower())
            _merge(agg, k, r)
        conn.executemany(
            "INSERT INTO gsc_qp VALUES(?,?,?,?,?,?,?,?,?)",
            [(site_id, day, *k, c, i, p) for k, (c, i, p) in _finish(agg)],
        )
        agg = {}
        for r in q_rows:
            k = (qdim.id(norm_query(r["query"])), r["country"], r["device"].lower())
            _merge(agg, k, r)
        conn.executemany(
            "INSERT INTO gsc_q VALUES(?,?,?,?,?,?,?,?)",
            [(site_id, day, *k, c, i, p) for k, (c, i, p) in _finish(agg)],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO gsc_daily VALUES(?,?,?,?,?,?,?)",
            [(site_id, day, r["country"], r["device"].lower(), r["clicks"], r["impressions"], r["position"])
             for r in daily_rows],
        )
        conn.execute(
            "INSERT OR REPLACE INTO gsc_sync_days VALUES(?,?,?,?,?)",
            (site_id, day, len(qp_rows), len(q_rows), datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )


def _merge(agg, k, r):
    # Queries differing only by case/spaces collapse to one key: sum clicks/impressions, weight position.
    cur = agg.get(k)
    if cur is None:
        agg[k] = [r["clicks"], r["impressions"], r["position"] * max(r["impressions"], 1), max(r["impressions"], 1)]
    else:
        cur[0] += r["clicks"]
        cur[1] += r["impressions"]
        cur[2] += r["position"] * max(r["impressions"], 1)
        cur[3] += max(r["impressions"], 1)


def _finish(agg):
    for k, (c, i, pw, w) in agg.items():
        yield k, (c, i, pw / w)


def days_to_sync(conn, site_id: int, today: date | None = None, history_days: int = HISTORY_DAYS) -> list[str]:
    today = today or date.today()
    end = today - timedelta(days=LAG_DAYS)
    start = today - timedelta(days=history_days)
    have = {r[0] for r in conn.execute("SELECT date FROM gsc_sync_days WHERE site_id=?", (site_id,))}
    days = [d.isoformat() for d in daterange(start, end) if d.isoformat() not in have]
    recent = [(end - timedelta(days=i)).isoformat() for i in range(REFRESH_DAYS)]
    for d in recent:
        if d not in days and d >= start.isoformat():
            days.append(d)
    return sorted(set(days), reverse=True)  # newest first: useful data arrives first


def sync_site(conn, client: GSCClient, site, today: date | None = None, history_days: int = HISTORY_DAYS,
              max_days: int | None = None, progress=None) -> dict:
    days = days_to_sync(conn, site["id"], today, history_days)
    if max_days:
        days = days[:max_days]
    total_qp = 0
    for n, day in enumerate(days, 1):
        qp = parse_rows(client.query(site["gsc_property"], day, ["query", "page", "country", "device"]),
                        ["query", "page", "country", "device"])
        q = parse_rows(client.query(site["gsc_property"], day, ["query", "country", "device"]),
                       ["query", "country", "device"])
        daily = parse_rows(client.query(site["gsc_property"], day, ["country", "device"]), ["country", "device"])
        store_day(conn, site["id"], day, qp, q, daily)
        total_qp += len(qp)
        if progress:
            progress(n, len(days), day, len(qp))
    return {"days": len(days), "rows_qp": total_qp}
