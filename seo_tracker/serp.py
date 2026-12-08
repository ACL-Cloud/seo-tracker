"""SERP tracking with competitors: snapshots, our rank vs competitors, share of voice, movement, new entrants."""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from . import budget
from .util import expected_ctr, host_of, registrable_domain

log = logging.getLogger(__name__)
DEFAULT_CAP_UNITS = 1000  # used when SERP_MONTHLY_CAP is not set: small, safe


def due_tasks(conn, site_id: int, devices: list[str], depth: int, every_days: int, today: date | None = None) -> list[dict]:
    today = today or date.today()
    tasks = []
    for kw in conn.execute("SELECT keyword, country FROM tracked_keywords WHERE site_id=? AND serp=1 AND country!='all' "
                           "ORDER BY keyword, country", (site_id,)):
        for dev in devices:
            last = conn.execute(
                "SELECT MAX(date) FROM serp_snapshots WHERE site_id=? AND keyword=? AND country=? AND device=? "
                "AND error IS NULL", (site_id, kw["keyword"], kw["country"], dev)).fetchone()[0]
            if last and (today - date.fromisoformat(last)).days < every_days:
                continue
            tasks.append({"keyword": kw["keyword"], "country": kw["country"], "device": dev, "depth": depth})
    return tasks


def run_serp(conn, site, provider, cap: int, depth: int = 100, devices=("desktop",), every_days: int = 2,
             today: date | None = None, limit: int | None = None) -> dict:
    if provider is None:
        return {"status": "no provider configured", "fetched": 0}
    cap = cap or DEFAULT_CAP_UNITS
    depth = min(depth, provider.max_depth)
    tasks = due_tasks(conn, site["id"], list(devices), depth, every_days, today)
    if limit:
        tasks = tasks[:limit]
    allowed = []
    for t in tasks:
        try:
            budget.reserve(conn, provider.name, provider.units(depth), cap)
            allowed.append(t)
        except budget.BudgetExceeded as e:
            log.warning("SERP budget: %s", e)
            break
    day = (today or date.today()).isoformat()
    fetched = errors = 0
    for t, results, err in provider.fetch_many(allowed):
        store_snapshot(conn, site["id"], t, provider.name, provider.engine, day, results, err,
                       transient=getattr(provider, "transient", False))
        if err:
            errors += 1
        else:
            fetched += 1
    return {"status": "ok", "due": len(tasks), "fetched": fetched, "errors": errors,
            "skipped_budget": len(tasks) - len(allowed), "used_units": budget.used(conn, provider.name), "cap": cap}


def store_snapshot(conn, site_id, t, provider, engine, day, results, err, transient: bool = False):
    with conn:
        if transient and not err:
            old = [r[0] for r in conn.execute(
                "SELECT id FROM serp_snapshots WHERE site_id=? AND keyword=? AND country=? AND device=? AND provider=?",
                (site_id, t["keyword"], t["country"], t["device"], provider))]
            for oid in old:
                conn.execute("DELETE FROM serp_results WHERE snapshot_id=?", (oid,))
                conn.execute("DELETE FROM serp_snapshots WHERE id=?", (oid,))
        sid = conn.execute(
            "INSERT INTO serp_snapshots(site_id,keyword,country,device,provider,engine,date,fetched_at,results,error) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (site_id, t["keyword"], t["country"], t["device"], provider, engine, day,
             datetime.now(timezone.utc).isoformat(timespec="seconds"), len(results or []), err)).lastrowid
        if results:
            conn.executemany("INSERT OR IGNORE INTO serp_results VALUES(?,?,?,?,?)",
                             [(sid, r["rank"], r["url"], registrable_domain(host_of(r["url"])), r.get("title", ""))
                              for r in results if r.get("url")])


def _snapshots(conn, site_id, nth: int = 0):
    """Latest (nth=0) or previous (nth=1) successful snapshot per keyword/country/device."""
    rows = conn.execute(
        "SELECT * FROM serp_snapshots WHERE site_id=? AND error IS NULL ORDER BY keyword, country, device, id DESC",
        (site_id,)).fetchall()
    seen: dict[tuple, int] = defaultdict(int)
    out = {}
    for r in rows:
        k = (r["keyword"], r["country"], r["device"])
        if seen[k] == nth:
            out[k] = r
        seen[k] += 1
    return out


def _ranks(conn, snapshot_id) -> dict[str, tuple[int, str]]:
    best: dict[str, tuple[int, str]] = {}
    for r in conn.execute("SELECT rank, url, domain FROM serp_results WHERE snapshot_id=? ORDER BY rank", (snapshot_id,)):
        if r["domain"] not in best:
            best[r["domain"]] = (r["rank"], r["url"])
    return best


def competitor_domains(conn, site_id) -> list[str]:
    return [r[0] for r in conn.execute("SELECT domain FROM competitors WHERE site_id=? ORDER BY domain", (site_id,))]


def serp_table(conn, site) -> list[dict]:
    """One row per keyword/country/device: our rank, url, change, best competitor ranks."""
    me = registrable_domain(site["domain"])
    comps = competitor_domains(conn, site["id"])
    latest, prev = _snapshots(conn, site["id"], 0), _snapshots(conn, site["id"], 1)
    out = []
    for k, snap in sorted(latest.items()):
        ranks = _ranks(conn, snap["id"])
        pranks = _ranks(conn, prev[k]["id"]) if k in prev else {}
        ours = ranks.get(me)
        before = pranks.get(me)
        comp = sorted(((d, ranks[d][0]) for d in comps if d in ranks), key=lambda x: x[1])
        out.append({
            "keyword": k[0], "country": k[1], "device": k[2], "date": snap["date"], "engine": snap["engine"],
            "rank": ours[0] if ours else None, "url": ours[1] if ours else None,
            "prev_rank": before[0] if before else None,
            "change": (ours[0] - before[0]) if ours and before else None,
            "competitors": ", ".join(f"{d}:{r}" for d, r in comp[:6]),
            "best_competitor": comp[0][0] if comp else None, "best_competitor_rank": comp[0][1] if comp else None,
        })
    return out


def share_of_voice(conn, site, top: int = 30) -> list[dict]:
    """Visibility per domain over the latest snapshots: sum of expected CTR at its best rank / number of SERPs."""
    latest = _snapshots(conn, site["id"], 0)
    if not latest:
        return []
    vis: dict[str, float] = defaultdict(float)
    top3: dict[str, int] = defaultdict(int)
    top10: dict[str, int] = defaultdict(int)
    for snap in latest.values():
        for d, (rank, _) in _ranks(conn, snap["id"]).items():
            vis[d] += expected_ctr(rank) if rank <= 20 else 0.0
            top3[d] += rank <= 3
            top10[d] += rank <= 10
    n = len(latest)
    me = registrable_domain(site["domain"])
    comps = set(competitor_domains(conn, site["id"]))
    rows = [{"domain": d, "sov_pct": round(100 * v / n, 2), "top3": top3[d], "top10": top10[d],
             "is_us": d == me, "is_competitor": d in comps} for d, v in vis.items()]
    rows.sort(key=lambda r: -r["sov_pct"])
    return rows[:top]


def movements(conn, site, min_move: int = 3) -> dict:
    """New entrants into the top 10 and big moves (any domain) between the last two snapshots."""
    latest, prev = _snapshots(conn, site["id"], 0), _snapshots(conn, site["id"], 1)
    entrants, moves = [], []
    for k, snap in latest.items():
        if k not in prev:
            continue
        a, b = _ranks(conn, snap["id"]), _ranks(conn, prev[k]["id"])
        for d, (rank, url) in a.items():
            if rank <= 10 and (d not in b or b[d][0] > 10):
                entrants.append({"keyword": k[0], "country": k[1], "device": k[2], "domain": d, "rank": rank,
                                 "prev_rank": b[d][0] if d in b else None, "url": url})
            elif d in b and abs(rank - b[d][0]) >= min_move and min(rank, b[d][0]) <= 20:
                moves.append({"keyword": k[0], "country": k[1], "device": k[2], "domain": d, "rank": rank,
                              "prev_rank": b[d][0], "change": rank - b[d][0]})
    moves.sort(key=lambda m: -abs(m["change"]))
    return {"entrants": entrants, "moves": moves}


def serp_alerts(rows: list[dict], drop: int = 3) -> list[dict]:
    out = []
    for r in rows:
        subj = f"{r['keyword']} [{r['country']}/{r['device']}]"
        if r["change"] is not None and r["change"] > drop:
            out.append({"kind": "serp_drop", "subject": subj,
                        "detail": f"{r['engine']} rank {r['prev_rank']} -> {r['rank']} ({r['url']})"})
        elif r["prev_rank"] is not None and r["prev_rank"] <= 20 and r["rank"] is None:
            out.append({"kind": "serp_lost", "subject": subj, "detail": f"{r['engine']}: was {r['prev_rank']}, now out"})
    return out


def domain_view(conn, site, domain: str) -> list[dict]:
    """All tracked SERPs where a given domain ranks, with its rank vs ours (latest snapshots)."""
    me = registrable_domain(site["domain"])
    out = []
    for k, snap in sorted(_snapshots(conn, site["id"], 0).items()):
        ranks = _ranks(conn, snap["id"])
        if domain in ranks:
            out.append({"keyword": k[0], "country": k[1], "device": k[2], "rank": ranks[domain][0],
                        "url": ranks[domain][1], "our_rank": ranks.get(me, (None,))[0]})
    out.sort(key=lambda r: r["rank"])
    return out
