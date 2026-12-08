"""Referring domains from the Common Crawl domain-level web graph (free, quarterly), plus optional paid hooks.

The graph is far too big to keep (145M domains, 1.7B edges, ~8 GB gzipped). The job streams it three times
through gzip + mawk and keeps only what touches the tracked target domains:

  1. vertices  -> ids of the target domains                  (stops as soon as all targets are found)
  2. edges     -> (from_id, to_id) where to_id is a target    (the only full pass, ~6.6 GB download)
  3. vertices  -> names of the referring ids (merge join on sorted ids, O(1) memory)

Results go to the `refdomains` table under the release name; temporary files are deleted.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone

import httpx

from .util import registrable_domain

log = logging.getLogger(__name__)
GRAPHINFO = "https://index.commoncrawl.org/graphinfo.json"
MAX_PER_TARGET = int(os.environ.get("CC_MAX_REFDOMAINS_PER_TARGET", "100000"))
RATE_LIMIT = os.environ.get("CC_RATE_LIMIT", "25M")  # curl --limit-rate: keep the host's uplink free


def rev(domain: str) -> str:
    return ".".join(reversed(domain.lower().strip(".").split(".")))


def releases(http: httpx.Client | None = None) -> list[dict]:
    """Graph releases, newest first: [{id, released}] where released is the last crawl id (sortable)."""
    http = http or httpx.Client(timeout=30)
    r = http.get(GRAPHINFO)
    r.raise_for_status()
    return [{"id": g["id"], "released": max(g.get("crawls") or [g["id"]])} for g in r.json()]


def graph_urls(base: str, release: str) -> tuple[str, str]:
    root = f"{base.rstrip('/')}/projects/hyperlinkgraph/{release}/domain/{release}-domain"
    return root + "-vertices.txt.gz", root + "-edges.txt.gz"


# awk programs (mawk-compatible). Fields are tab-separated.
AWK_FIND_TARGETS = r"""
NR==FNR { t[$1]=1; n++; next }
($2 in t) { print $1 "\t" $2 "\t" $3; if (++found == n) exit }
"""
AWK_FILTER_EDGES = r"""
NR==FNR { t[$1]=1; next }
($2 in t) && ($1 != $2) { print $1 "\t" $2 }
"""
# merge join: ids file sorted numerically ascending, vertices ordered by id ascending
AWK_MERGE_NAMES = r"""
BEGIN { if ((getline nxt < ids) <= 0) exit }
{
  while ((nxt + 0) < ($1 + 0)) { if ((getline nxt < ids) <= 0) exit }
  if ((nxt + 0) == ($1 + 0)) print $1 "\t" $2 "\t" $3
}
"""


def _stream_cmd(url: str) -> str:
    return (f"nice -n 10 curl -sfL --retry 5 --retry-delay 10 --connect-timeout 30 --limit-rate {RATE_LIMIT} '{url}'"
            " | nice -n 10 gzip -dc")


def _run(cmd: str, allow_sigpipe: bool = False):
    log.info("run: %s", cmd[:200])
    p = subprocess.run(["bash", "-c", ("" if allow_sigpipe else "set -o pipefail; ") + cmd],
                       capture_output=True, text=True)
    if p.returncode != 0 and not allow_sigpipe:
        raise RuntimeError(f"command failed ({p.returncode}): {p.stderr[-500:]}")
    return p


def process_release(conn, release: str, targets: list[str], base: str = "https://data.commoncrawl.org",
                    workdir: str = "/data/tmp", vertices_url: str | None = None, edges_url: str | None = None,
                    stream_cmd=_stream_cmd, max_per_target: int = MAX_PER_TARGET, released: str | None = None) -> dict:
    v_url, e_url = graph_urls(base, release)
    v_url, e_url = vertices_url or v_url, edges_url or e_url
    os.makedirs(workdir, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="cc-", dir=workdir)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute("INSERT OR REPLACE INTO backlink_sources(name, kind, released, processed_at, status) VALUES(?,?,?,?,?)",
                 (release, "commoncrawl-domain", released or release, started, "running"))
    conn.commit()
    try:
        tfile = os.path.join(tmp, "targets.txt")
        wanted = sorted({rev(registrable_domain(t)) for t in targets})
        with open(tfile, "w") as f:
            f.write("\n".join(wanted) + "\n")
        awk = shutil.which("mawk") or "awk"
        # 1. target ids
        tid = os.path.join(tmp, "target_ids.tsv")
        _run(f"{stream_cmd(v_url)} | {awk} -F'\\t' '{AWK_FIND_TARGETS}' {tfile} - > {tid}", allow_sigpipe=True)
        found = {}
        for line in open(tid):
            i, name, _hosts = line.rstrip("\n").split("\t")[:3]
            found[i] = ".".join(reversed(name.split(".")))
        if not found:
            raise RuntimeError("none of the targets is in this graph release")
        idfile = os.path.join(tmp, "tids.txt")
        with open(idfile, "w") as f:
            f.write("\n".join(found) + "\n")
        # 2. edges into targets
        hits = os.path.join(tmp, "edges.tsv")
        _run(f"{stream_cmd(e_url)} | nice -n 10 {awk} -F'\\t' '{AWK_FILTER_EDGES}' {idfile} - > {hits}")
        # 3. names of referring ids
        src = os.path.join(tmp, "src_ids.txt")
        _run(f"cut -f1 {hits} | sort -n -u -S 48M -T {tmp} > {src}")
        names = os.path.join(tmp, "src_names.tsv")
        _run(f"{stream_cmd(v_url)} | {awk} -F'\\t' -v ids={src} '{AWK_MERGE_NAMES}' > {names}", allow_sigpipe=True)
        stats = _load(conn, release, hits, names, found, tmp, max_per_target)
        stats["targets_found"] = sorted(found.values())
        stats["targets_missing"] = sorted({registrable_domain(t) for t in targets} - set(found.values()))
        conn.execute("UPDATE backlink_sources SET status='done', processed_at=?, stats_json=? WHERE name=?",
                     (datetime.now(timezone.utc).isoformat(timespec="seconds"), json.dumps(stats), release))
        conn.commit()
        return stats
    except Exception as e:
        conn.execute("UPDATE backlink_sources SET status=? WHERE name=?", (f"failed: {e}"[:300], release))
        conn.commit()
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _load(conn, release, hits_path, names_path, targets: dict[str, str], tmp: str, max_per_target: int) -> dict:
    """Join edges with names inside a scratch SQLite file (disk, not RAM), then keep the top N per target."""
    scratch = sqlite3.connect(os.path.join(tmp, "scratch.db"))
    scratch.execute("PRAGMA journal_mode=OFF")
    scratch.execute("PRAGMA synchronous=OFF")
    scratch.execute("PRAGMA cache_size=-8000")
    scratch.execute("CREATE TABLE e(src INTEGER, dst INTEGER)")
    scratch.execute("CREATE TABLE n(id INTEGER PRIMARY KEY, name TEXT, hosts INTEGER)")

    def batches(path, parse):
        buf = []
        with open(path) as f:
            for line in f:
                buf.append(parse(line.rstrip("\n").split("\t")))
                if len(buf) >= 50000:
                    yield buf
                    buf = []
        if buf:
            yield buf

    for b in batches(hits_path, lambda x: (int(x[0]), int(x[1]))):
        scratch.executemany("INSERT INTO e VALUES(?,?)", b)
    for b in batches(names_path, lambda x: (int(x[0]), ".".join(reversed(x[1].split("."))), int(x[2] or 1))):
        scratch.executemany("INSERT OR IGNORE INTO n VALUES(?,?,?)", b)
    scratch.execute("CREATE INDEX e_dst ON e(dst)")
    scratch.commit()
    n_src = scratch.execute("SELECT COUNT(DISTINCT src) FROM e").fetchone()[0]
    n_named = scratch.execute("SELECT COUNT(*) FROM n").fetchone()[0]
    if n_src and n_named < 0.98 * n_src:
        raise RuntimeError(f"vertex pass incomplete: {n_named} names for {n_src} referring ids")
    conn.execute("DELETE FROM refdomains WHERE source=?", (release,))
    counts = {}
    for tid, target in targets.items():
        rows = scratch.execute(
            "SELECT n.name, n.hosts FROM e JOIN n ON n.id=e.src WHERE e.dst=? ORDER BY n.hosts DESC LIMIT ?",
            (int(tid), max_per_target))
        total = scratch.execute("SELECT COUNT(DISTINCT src) FROM e WHERE dst=?", (int(tid),)).fetchone()[0]
        conn.executemany("INSERT OR IGNORE INTO refdomains VALUES(?,?,?,?)",
                         ((release, target, name, hosts) for name, hosts in rows))
        counts[target] = total
    conn.commit()
    scratch.close()
    return {"refdomains_total": counts, "kept_per_target_max": max_per_target}


# ---------------------------------------------------------------- read side

def sources(conn, kind_prefix: str = "") -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM backlink_sources WHERE status='done' AND kind LIKE ? ORDER BY released DESC, name DESC",
        (kind_prefix + "%",))]


def _latest_two(conn) -> tuple[str | None, str | None]:
    s = [x["name"] for x in sources(conn, "commoncrawl")]
    return (s[0] if s else None), (s[1] if len(s) > 1 else None)


def summary(conn, site, source: str | None = None) -> list[dict]:
    cur, prev = _latest_two(conn)
    cur = source or cur
    if not cur:
        return []
    me = registrable_domain(site["domain"])
    targets = [me] + [r[0] for r in conn.execute("SELECT domain FROM competitors WHERE site_id=?", (site["id"],))]
    stats = json.loads(conn.execute("SELECT stats_json FROM backlink_sources WHERE name=?", (cur,)).fetchone()[0] or "{}")
    totals = stats.get("refdomains_total", {})
    out = []
    for t in targets:
        n = conn.execute("SELECT COUNT(*) FROM refdomains WHERE source=? AND target=?", (cur, t)).fetchone()[0]
        row = {"domain": t, "is_us": t == me, "refdomains": totals.get(t, n), "stored": n, "release": cur,
               "new": None, "lost": None, "shared_with_us": None}
        prev_stats = json.loads((conn.execute("SELECT stats_json FROM backlink_sources WHERE name=?", (prev,)).fetchone()
                                 or ["{}"])[0] or "{}") if prev else {}
        prev_total = prev_stats.get("refdomains_total", {}).get(t)
        prev_stored = conn.execute("SELECT COUNT(*) FROM refdomains WHERE source=? AND target=?", (prev, t)).fetchone()[0] \
            if prev else 0
        # new/lost are only meaningful when both releases were stored in full (not cut at max_per_target)
        row["capped"] = bool(n < (totals.get(t) or 0) or (prev_total and prev_stored < prev_total))
        if prev and not row["capped"]:
            row["new"] = conn.execute(
                "SELECT COUNT(*) FROM refdomains a WHERE a.source=? AND a.target=? AND NOT EXISTS "
                "(SELECT 1 FROM refdomains b WHERE b.source=? AND b.target=a.target AND b.refdomain=a.refdomain)",
                (cur, t, prev)).fetchone()[0]
            row["lost"] = conn.execute(
                "SELECT COUNT(*) FROM refdomains a WHERE a.source=? AND a.target=? AND NOT EXISTS "
                "(SELECT 1 FROM refdomains b WHERE b.source=? AND b.target=a.target AND b.refdomain=a.refdomain)",
                (prev, t, cur)).fetchone()[0]
        if t != me:
            row["shared_with_us"] = conn.execute(
                "SELECT COUNT(*) FROM refdomains a JOIN refdomains b ON b.source=a.source AND b.refdomain=a.refdomain "
                "AND b.target=? WHERE a.source=? AND a.target=?", (me, cur, t)).fetchone()[0]
        out.append(row)
    out.sort(key=lambda r: (not r["is_us"], -(r["refdomains"] or 0)))
    return out


def link_gap(conn, site, min_competitors: int = 2, limit: int = 200, source: str | None = None,
             exclude_big: bool = True) -> list[dict]:
    """Referring domains that link to >= N competitors but not to us: the link-building list."""
    cur = source or _latest_two(conn)[0]
    if not cur:
        return []
    me = registrable_domain(site["domain"])
    comps = [r[0] for r in conn.execute("SELECT domain FROM competitors WHERE site_id=?", (site["id"],))]
    if not comps:
        return []
    ph = ",".join("?" * len(comps))
    rows = conn.execute(
        f"""SELECT refdomain, COUNT(DISTINCT target) n, GROUP_CONCAT(target, ' ') targets, MAX(weight) hosts
            FROM refdomains WHERE source=? AND target IN ({ph}) AND refdomain != ?
              AND refdomain NOT IN (SELECT refdomain FROM refdomains WHERE source=? AND target=?)
            GROUP BY refdomain HAVING n >= ? ORDER BY n DESC, hosts DESC LIMIT ?""",
        [cur, *comps, me, cur, me, min_competitors, limit * 2]).fetchall()
    out = []
    for r in rows:
        if exclude_big and r["refdomain"] in comps:
            continue
        out.append({"refdomain": r["refdomain"], "competitors": r["n"], "links_to": r["targets"], "hosts": r["hosts"]})
    return out[:limit]


def changes(conn, site, target: str | None = None, kind: str = "new", limit: int = 100) -> list[dict]:
    cur, prev = _latest_two(conn)
    if not (cur and prev):
        return []
    target = target or registrable_domain(site["domain"])
    a, b = (cur, prev) if kind == "new" else (prev, cur)
    return [dict(r) for r in conn.execute(
        "SELECT refdomain, weight hosts FROM refdomains x WHERE source=? AND target=? AND NOT EXISTS "
        "(SELECT 1 FROM refdomains y WHERE y.source=? AND y.target=x.target AND y.refdomain=x.refdomain) "
        "ORDER BY weight DESC LIMIT ?", (a, target, b, limit))]


def refdomains_of(conn, target: str, limit: int = 200, source: str | None = None) -> list[dict]:
    cur = source or _latest_two(conn)[0]
    return [dict(r) for r in conn.execute(
        "SELECT refdomain, weight hosts FROM refdomains WHERE source=? AND target=? ORDER BY weight DESC LIMIT ?",
        (cur, target, limit))]


# ---------------------------------------------------------------- optional paid providers

def fetch_paid(conn, site, provider: str, settings, limit: int = 1000) -> dict:
    """Snapshot referring domains for us + competitors from a paid API into refdomains (source '<provider>-YYYY-MM-DD')."""
    from . import budget
    me = registrable_domain(site["domain"])
    targets = [me] + [r[0] for r in conn.execute("SELECT domain FROM competitors WHERE site_id=?", (site["id"],))]
    day = datetime.now(timezone.utc).date().isoformat()
    name = f"{provider}-{day}"
    http = httpx.Client(timeout=120)
    cap = settings.backlinks_monthly_cap
    done = {}
    for t in targets:
        if provider == "dataforseo":
            if not (settings.dataforseo_login and settings.dataforseo_password):
                raise RuntimeError("DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD not set")
            budget.reserve(conn, "dataforseo-backlinks", 1, cap)
            r = http.post("https://api.dataforseo.com/v3/backlinks/referring_domains/live",
                          auth=(settings.dataforseo_login, settings.dataforseo_password),
                          json=[{"target": t, "limit": min(limit, 1000), "order_by": ["rank,desc"]}])
            task = (r.json().get("tasks") or [{}])[0]
            items = ((task.get("result") or [{}])[0] or {}).get("items") or []
            rows = [(i.get("domain", ""), int(i.get("rank") or 0)) for i in items]
        elif provider == "moz":
            if not (settings.moz_access_id and settings.moz_secret_key):
                raise RuntimeError("MOZ_ACCESS_ID / MOZ_SECRET_KEY not set")
            budget.reserve(conn, "moz", min(limit, 50), cap)
            r = http.post("https://lsapi.seomoz.com/v2/linking_root_domains",
                          auth=(settings.moz_access_id, settings.moz_secret_key),
                          json={"target": f"{t}/", "target_scope": "root_domain", "limit": min(limit, 50),
                                "sort": "source_domain_authority"})
            items = r.json().get("results") or []
            rows = [(i.get("root_domain", ""), int(i.get("domain_authority") or 0)) for i in items]
        else:
            raise RuntimeError(f"unknown backlink provider {provider}")
        conn.executemany("INSERT OR REPLACE INTO refdomains VALUES(?,?,?,?)",
                         [(name, t, d, w) for d, w in rows if d])
        done[t] = len(rows)
    conn.execute("INSERT OR REPLACE INTO backlink_sources(name, kind, released, processed_at, status, stats_json) "
                 "VALUES(?,?,?,?,?,?)", (name, provider, day, day, "done", json.dumps({"refdomains_total": done})))
    conn.commit()
    return done
