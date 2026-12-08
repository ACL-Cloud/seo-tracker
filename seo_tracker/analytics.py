"""Read-side analytics over the GSC tables: overview, keywords, cannibalization, opportunities."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from .db import is_brand, latest_gsc_date
from .util import expected_ctr, norm_query, strip_fragment

MIN_ALERT_IMPRESSIONS = 10
DROP_ALERT_POSITIONS = 3.0


def period(conn, site_id: int, days: int, end: str | None = None) -> tuple[str, str]:
    end = end or latest_gsc_date(conn, site_id) or (date.today() - timedelta(days=3)).isoformat()
    e = date.fromisoformat(end)
    return (e - timedelta(days=days - 1)).isoformat(), end


def shift(p: tuple[str, str], days: int) -> tuple[str, str]:
    return tuple((date.fromisoformat(x) - timedelta(days=days)).isoformat() for x in p)  # type: ignore


def _country_clause(country: str | None, col: str = "country") -> tuple[str, list]:
    if not country or country == "all":
        return "", []
    return f" AND {col}=?", [country.lower()]


def overview(conn, site_id: int, days: int = 28, country: str | None = None, limit: int = 15) -> dict:
    cur = period(conn, site_id, days)
    prev = shift(cur, days)
    cc, ca = _country_clause(country)

    def totals(p):
        r = conn.execute(
            f"SELECT SUM(clicks) c, SUM(impressions) i, SUM(position*impressions)/NULLIF(SUM(impressions),0) pos "
            f"FROM gsc_daily WHERE site_id=? AND date BETWEEN ? AND ?{cc}", [site_id, *p, *ca]).fetchone()
        c, i = r["c"] or 0, r["i"] or 0
        return {"clicks": c, "impressions": i, "ctr": (c / i) if i else 0.0, "position": r["pos"]}

    def top(table_sql, p):
        return [dict(r) for r in conn.execute(table_sql, [site_id, *p, *ca, limit])]

    top_q = top(
        f"SELECT q.text query, SUM(clicks) clicks, SUM(impressions) impressions, "
        f"SUM(position*impressions)/NULLIF(SUM(impressions),0) position FROM gsc_q JOIN queries q ON q.id=query_id "
        f"WHERE site_id=? AND date BETWEEN ? AND ?{cc} GROUP BY query_id ORDER BY clicks DESC, impressions DESC LIMIT ?",
        cur)
    top_p = top(
        f"SELECT p.url page, SUM(clicks) clicks, SUM(impressions) impressions, "
        f"SUM(position*impressions)/NULLIF(SUM(impressions),0) position FROM gsc_qp JOIN pages p ON p.id=page_id "
        f"WHERE site_id=? AND date BETWEEN ? AND ?{cc} GROUP BY page_id ORDER BY clicks DESC, impressions DESC LIMIT ?",
        cur)
    by_country = [dict(r) for r in conn.execute(
        "SELECT country, SUM(clicks) clicks, SUM(impressions) impressions, "
        "SUM(position*impressions)/NULLIF(SUM(impressions),0) position FROM gsc_daily "
        "WHERE site_id=? AND date BETWEEN ? AND ? GROUP BY country ORDER BY clicks DESC, impressions DESC LIMIT 12",
        [site_id, *cur])]
    for r in top_q + top_p + by_country:
        r["ctr"] = r["clicks"] / r["impressions"] if r["impressions"] else 0.0
    return {"period": cur, "previous": prev, "current": totals(cur), "prev": totals(prev),
            "top_queries": top_q, "top_pages": top_p, "countries": by_country}


# ---------------------------------------------------------------- keywords

def _kw_query_ids(conn, kw) -> list[int]:
    text = norm_query(kw["keyword"])
    if kw["match"] == "contains":
        return [r[0] for r in conn.execute("SELECT id FROM queries WHERE text LIKE ?", (f"%{text}%",))]
    r = conn.execute("SELECT id FROM queries WHERE text=?", (text,)).fetchone()
    return [r[0]] if r else []


def _window(conn, site_id, qids, country, start, end) -> dict:
    if not qids:
        return {"clicks": 0, "impressions": 0, "position": None, "ctr": 0.0}
    cc, ca = _country_clause(country)
    ph = ",".join("?" * len(qids))
    r = conn.execute(
        f"SELECT SUM(clicks) c, SUM(impressions) i, SUM(position*impressions)/NULLIF(SUM(impressions),0) pos "
        f"FROM gsc_q WHERE site_id=? AND query_id IN ({ph}) AND date BETWEEN ? AND ?{cc}",
        [site_id, *qids, start, end, *ca]).fetchone()
    c, i = r["c"] or 0, r["i"] or 0
    return {"clicks": c, "impressions": i, "position": r["pos"], "ctr": (c / i) if i else 0.0}


def _ranking_url(conn, site_id, qids, country, start, end) -> tuple[str | None, int]:
    if not qids:
        return None, 0
    cc, ca = _country_clause(country)
    ph = ",".join("?" * len(qids))
    rows = conn.execute(
        f"SELECT p.url, SUM(impressions) i, SUM(clicks) c FROM gsc_qp JOIN pages p ON p.id=page_id "
        f"WHERE site_id=? AND query_id IN ({ph}) AND date BETWEEN ? AND ?{cc} GROUP BY page_id",
        [site_id, *qids, start, end, *ca]).fetchall()
    merged: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        m = merged[strip_fragment(r["url"])]
        m[0] += r["i"]
        m[1] += r["c"]
    if not merged:
        return None, 0
    best = max(merged.items(), key=lambda kv: (kv[1][1], kv[1][0]))
    return best[0], len(merged)


def keyword_report(conn, site_id: int, window: int = 7, end: str | None = None, keyword: str | None = None) -> list[dict]:
    """Per tracked keyword: smoothed position over `window` days and change vs 7 / 28 days earlier."""
    cur = period(conn, site_id, window, end)
    p7, p28 = shift(cur, 7), shift(cur, 28)
    sql = "SELECT * FROM tracked_keywords WHERE site_id=?"
    args: list = [site_id]
    if keyword:
        sql += " AND keyword=?"
        args.append(keyword)
    out = []
    for kw in conn.execute(sql + " ORDER BY keyword, country", args).fetchall():
        qids = _kw_query_ids(conn, kw)
        now = _window(conn, site_id, qids, kw["country"], *cur)
        w7 = _window(conn, site_id, qids, kw["country"], *p7)
        w28 = _window(conn, site_id, qids, kw["country"], *p28)
        url, n_urls = _ranking_url(conn, site_id, qids, kw["country"], *cur)
        prev_url, _ = _ranking_url(conn, site_id, qids, kw["country"], *p7)
        out.append({
            "keyword": kw["keyword"], "country": kw["country"], "tags": kw["tags"],
            "position": now["position"], "clicks": now["clicks"], "impressions": now["impressions"], "ctr": now["ctr"],
            "change_7d": _delta(now["position"], w7["position"]), "change_28d": _delta(now["position"], w28["position"]),
            "prev_impressions_7d": w7["impressions"], "url": url, "urls": n_urls, "prev_url": prev_url,
            "period": f"{cur[0]}..{cur[1]}",
        })
    return out


def _delta(now, before):
    if now is None or before is None:
        return None
    return round(now - before, 2)  # positive = worse (moved down)


def keyword_history(conn, site_id: int, keyword: str, country: str = "all", days: int = 90) -> list[dict]:
    kw = conn.execute("SELECT * FROM tracked_keywords WHERE site_id=? AND keyword=? AND country=?",
                      (site_id, keyword, country)).fetchone()
    fake = kw or {"keyword": keyword, "match": "exact"}
    qids = _kw_query_ids(conn, fake)
    if not qids:
        return []
    start, end = period(conn, site_id, days)
    cc, ca = _country_clause(country)
    ph = ",".join("?" * len(qids))
    return [dict(r) for r in conn.execute(
        f"SELECT date, SUM(clicks) clicks, SUM(impressions) impressions, "
        f"SUM(position*impressions)/NULLIF(SUM(impressions),0) position FROM gsc_q "
        f"WHERE site_id=? AND query_id IN ({ph}) AND date BETWEEN ? AND ?{cc} GROUP BY date ORDER BY date",
        [site_id, *qids, start, end, *ca])]


def keyword_alerts(rows: list[dict]) -> list[dict]:
    alerts = []
    for r in rows:
        subj = f"{r['keyword']} [{r['country']}]"
        if (r["change_7d"] is not None and r["change_7d"] > DROP_ALERT_POSITIONS
                and r["impressions"] >= MIN_ALERT_IMPRESSIONS and r["prev_impressions_7d"] >= MIN_ALERT_IMPRESSIONS):
            alerts.append({"kind": "rank_drop", "subject": subj,
                           "detail": f"position {r['position'] - r['change_7d']:.1f} -> {r['position']:.1f} "
                                     f"(-{r['change_7d']:.1f}) over 7 days, url {r['url']}"})
        if r["url"] and r["prev_url"] and r["url"] != r["prev_url"] and r["impressions"] >= MIN_ALERT_IMPRESSIONS:
            alerts.append({"kind": "url_change", "subject": subj,
                           "detail": f"ranking url changed {r['prev_url']} -> {r['url']}"})
    return alerts


# ---------------------------------------------------------------- cannibalization

def cannibalization(conn, site_id: int, days: int = 28, country: str | None = None, min_impressions: int = 20,
                    min_share: float = 0.05, limit: int = 100, exclude: list[str] | None = None) -> list[dict]:
    """Queries for which >= 2 distinct URLs (fragments merged) received impressions in the period."""
    start, end = period(conn, site_id, days)
    cc, ca = _country_clause(country)
    rows = conn.execute(
        f"""WITH agg AS (
              SELECT query_id, page_id, SUM(clicks) c, SUM(impressions) i, SUM(position*impressions) pw
              FROM gsc_qp WHERE site_id=? AND date BETWEEN ? AND ?{cc} GROUP BY query_id, page_id),
            multi AS (SELECT query_id FROM agg GROUP BY query_id HAVING COUNT(*) >= 2 AND SUM(i) >= ?)
            SELECT q.text query, p.url, agg.c, agg.i, agg.pw FROM agg JOIN multi USING(query_id)
            JOIN queries q ON q.id=agg.query_id JOIN pages p ON p.id=agg.page_id""",
        [site_id, start, end, *ca, min_impressions]).fetchall()
    rows = [dict(r) for r in rows if not (exclude and is_brand(r["query"], exclude))]
    return detect_cannibalization(rows, min_share=min_share, limit=limit)


def detect_cannibalization(rows: list[dict], min_share: float = 0.05, limit: int = 100) -> list[dict]:
    """rows: {query, url, c (clicks), i (impressions), pw (sum position*impressions)}."""
    by_q: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(lambda: [0, 0, 0.0]))
    for r in rows:
        m = by_q[r["query"]][strip_fragment(r["url"])]
        m[0] += r["c"]
        m[1] += r["i"]
        m[2] += r["pw"]
    out = []
    for q, pages in by_q.items():
        total = sum(v[1] for v in pages.values())
        if total <= 0:
            continue
        plist = sorted(({"url": u, "clicks": v[0], "impressions": v[1], "share": v[1] / total,
                         "position": (v[2] / v[1]) if v[1] else None} for u, v in pages.items()),
                       key=lambda x: (-x["impressions"], -x["clicks"]))
        competing = [p for p in plist if p["share"] >= min_share]
        if len(competing) < 2:
            continue
        top_share = plist[0]["share"]
        positions = [p["position"] for p in competing[:2] if p["position"] is not None]
        severity = "high" if competing[1]["share"] >= 0.2 and all(p <= 20 for p in positions) else (
            "medium" if competing[1]["share"] >= 0.1 else "low")
        out.append({
            "query": q, "impressions": total, "clicks": sum(p["clicks"] for p in plist), "urls": len(competing),
            "score": round(total * (1 - top_share), 1), "severity": severity, "pages": competing,
            "top_url": competing[0]["url"], "top_share": round(competing[0]["share"], 3),
            "second_url": competing[1]["url"], "second_share": round(competing[1]["share"], 3),
            "top_position": competing[0]["position"], "second_position": competing[1]["position"],
        })
    out.sort(key=lambda x: -x["score"])
    return out[:limit]


# ---------------------------------------------------------------- opportunities

def striking_distance(conn, site_id: int, days: int = 28, country: str | None = None, min_impressions: int = 50,
                      limit: int = 50, exclude: list[str] | None = None) -> list[dict]:
    start, end = period(conn, site_id, days)
    cc, ca = _country_clause(country)
    rows = conn.execute(
        f"SELECT q.id qid, q.text query, SUM(clicks) clicks, SUM(impressions) impressions, "
        f"SUM(position*impressions)/NULLIF(SUM(impressions),0) position FROM gsc_q JOIN queries q ON q.id=query_id "
        f"WHERE site_id=? AND date BETWEEN ? AND ?{cc} GROUP BY query_id HAVING SUM(impressions) >= ?",
        [site_id, start, end, *ca, min_impressions]).fetchall()
    out = score_opportunities([dict(r) for r in rows if not (exclude and is_brand(r["query"], exclude))])[:limit]
    for r in out:
        r["url"], _ = _ranking_url(conn, site_id, [r.pop("qid")], country, start, end)
    return out


def score_opportunities(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        pos = r["position"]
        if pos is None or pos < 4 or pos > 20:
            continue
        ctr = r["clicks"] / r["impressions"] if r["impressions"] else 0.0
        exp = expected_ctr(pos)
        if ctr >= exp:
            continue
        # clicks we would get at the CTR of position 3 (what moving into the top 3 is worth)
        potential = r["impressions"] * expected_ctr(3) - r["clicks"]
        out.append({**r, "ctr": ctr, "expected_ctr": exp, "missed_clicks": round(r["impressions"] * exp - r["clicks"], 1),
                    "potential_top3": round(potential, 1)})
    out.sort(key=lambda x: -x["potential_top3"])
    return out


def losing_pages(conn, site_id: int, days: int = 28, country: str | None = None, limit: int = 30) -> list[dict]:
    cur = period(conn, site_id, days)
    prev = shift(cur, days)
    cc, ca = _country_clause(country)

    def agg(p):
        res: dict[str, list] = defaultdict(lambda: [0, 0, 0.0])
        for r in conn.execute(
                f"SELECT p.url, SUM(clicks) c, SUM(impressions) i, SUM(position*impressions) pw FROM gsc_qp "
                f"JOIN pages p ON p.id=page_id WHERE site_id=? AND date BETWEEN ? AND ?{cc} GROUP BY page_id",
                [site_id, *p, *ca]):
            m = res[strip_fragment(r["url"])]
            m[0] += r["c"]
            m[1] += r["i"]
            m[2] += r["pw"]
        return res

    a, b = agg(cur), agg(prev)
    return compare_pages(a, b, limit)


def compare_pages(cur: dict, prev: dict, limit: int = 30) -> list[dict]:
    out = []
    for url in set(cur) | set(prev):
        c, p = cur.get(url, [0, 0, 0.0]), prev.get(url, [0, 0, 0.0])
        d = c[0] - p[0]
        if d >= 0 or p[0] == 0:
            continue
        out.append({"url": url, "clicks": c[0], "prev_clicks": p[0], "delta_clicks": d,
                    "delta_pct": round(100 * d / p[0], 1), "impressions": c[1], "prev_impressions": p[1],
                    "position": (c[2] / c[1]) if c[1] else None, "prev_position": (p[2] / p[1]) if p[1] else None})
    out.sort(key=lambda x: x["delta_clicks"])
    return out[:limit]
