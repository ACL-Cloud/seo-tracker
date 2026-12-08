import gzip
import json
import os
import shutil

import httpx
import pytest

from seo_tracker import backlinks, budget, psi, serp
from seo_tracker.providers.serp import DataForSEOProvider, SerperProvider


def test_parse_psi():
    data = {"lighthouseResult": {"categories": {"performance": {"score": 0.87}}, "audits": {
        "largest-contentful-paint": {"numericValue": 2100.5}, "cumulative-layout-shift": {"numericValue": 0.02},
        "first-contentful-paint": {"numericValue": 900}, "total-blocking-time": {"numericValue": 120},
        "speed-index": {"numericValue": 1800}}},
        "loadingExperience": {"overall_category": "FAST", "metrics": {
            "LARGEST_CONTENTFUL_PAINT_MS": {"percentile": 1900}, "CUMULATIVE_LAYOUT_SHIFT_SCORE": {"percentile": 5},
            "INTERACTION_TO_NEXT_PAINT": {"percentile": 150}}}}
    r = psi.parse_psi(data)
    assert r["score"] == 87.0 and r["lcp_ms"] == 2100.5 and r["field_cls"] == 0.05 and r["field_inp_ms"] == 150
    assert psi.parse_psi({})["score"] is None


def test_budget_cap(conn):
    budget.reserve(conn, "p", 6, 10)
    with pytest.raises(budget.BudgetExceeded):
        budget.reserve(conn, "p", 5, 10)
    with pytest.raises(budget.BudgetExceeded):
        budget.reserve(conn, "q", 1, 0)
    assert budget.used(conn, "p") == 6


def test_serper_pages_and_absolute_rank():
    def handler(req):
        body = json.loads(req.content)
        assert req.headers["x-api-key"] == "k" and body["num"] == 10 and body["gl"] == "fr"
        page = body["page"]
        n = 10 if page < 3 else 4
        return httpx.Response(200, json={"organic": [
            {"position": i + 1, "link": f"https://site{page}-{i}.com/p", "title": "t"} for i in range(n)]})
    p = SerperProvider("k", http=httpx.Client(transport=httpx.MockTransport(handler)))
    out = p.fetch("vps pas cher", "fra", "desktop", 100)
    assert len(out) == 24 and out[0]["rank"] == 1 and out[10]["rank"] == 11 and out[-1]["rank"] == 24
    assert p.units(100) == 10 and p.units(20) == 2


def test_dataforseo_parse_items():
    res = {"items": [{"type": "featured_snippet", "rank_group": 1, "url": "https://a.com"},
                     {"type": "organic", "rank_group": 2, "url": "https://b.com/x", "title": "B"},
                     {"type": "organic", "rank_group": 1, "url": "https://c.co.uk/", "title": "C"}]}
    assert [i["url"] for i in DataForSEOProvider.parse_items(res)] == ["https://c.co.uk/", "https://b.com/x"]


class FakeProvider:
    name, engine, max_depth, transient = "fake", "google", 100, False

    def __init__(self, ranks):
        self.ranks = ranks

    def units(self, depth):
        return 1

    def fetch_many(self, tasks):
        return [(t, [{"rank": i + 1, "url": f"https://{d}/x", "title": d} for i, d in enumerate(self.ranks)], None)
                for t in tasks]


def test_serp_flow_competitors_sov_moves(conn, site):
    from datetime import date
    sid = site["id"]
    conn.execute("INSERT INTO tracked_keywords(site_id, keyword, country) VALUES(?,?,?)", (sid, "bot hosting", "usa"))
    conn.execute("INSERT INTO tracked_keywords(site_id, keyword, country) VALUES(?,?,?)", (sid, "bot hosting", "all"))
    conn.execute("INSERT INTO competitors VALUES(?,?,?)", (sid, "rival.com", None))
    r1 = serp.run_serp(conn, site, FakeProvider(["a.com", "example.com", "rival.com"]), cap=10, today=date(2026, 11, 1))
    assert r1["fetched"] == 1  # 'all' is not a SERP country
    r_skip = serp.run_serp(conn, site, FakeProvider(["x.com"]), cap=10, today=date(2026, 11, 2))
    assert r_skip["due"] == 0  # every 2 days
    serp.run_serp(conn, site, FakeProvider(["rival.com"] + [f"n{i}.com" for i in range(6)] + ["example.com"]),
                  cap=10, today=date(2026, 11, 3))
    rows = serp.serp_table(conn, site)
    assert rows[0]["rank"] == 8 and rows[0]["prev_rank"] == 2 and rows[0]["change"] == 6
    assert rows[0]["best_competitor"] == "rival.com" and rows[0]["best_competitor_rank"] == 1
    alerts = serp.serp_alerts(rows)
    assert alerts and alerts[0]["kind"] == "serp_drop"
    sov = serp.share_of_voice(conn, site)
    assert sov[0]["domain"] == "rival.com" and sov[0]["top3"] == 1
    mv = serp.movements(conn, site)
    assert any(e["domain"] == "n0.com" for e in mv["entrants"])
    assert any(m["domain"] == "example.com" and m["change"] == 6 for m in mv["moves"])
    assert serp.run_serp(conn, site, None, cap=10)["status"] == "no provider configured"


def test_serp_budget_stops(conn, site):
    from datetime import date
    for kw in ("a", "b", "c"):
        conn.execute("INSERT INTO tracked_keywords(site_id, keyword, country) VALUES(?,?,?)", (site["id"], kw, "fra"))
    res = serp.run_serp(conn, site, FakeProvider(["x.com"]), cap=2, today=date(2026, 11, 1))
    assert res["fetched"] == 2 and res["skipped_budget"] == 1


@pytest.mark.skipif(not (shutil.which("mawk") or shutil.which("awk")), reason="awk needed")
def test_commoncrawl_pipeline(conn, site, tmp_path):
    # vertices: id, reversed domain, hosts (ordered by name as in the real files)
    names = ["app.pella", "com.a-blog", "com.example", "com.forum", "com.rival", "net.links", "org.wiki"]
    vertices = "".join(f"{i}\t{n}\t{i + 1}\n" for i, n in enumerate(names))
    ids = {n: i for i, n in enumerate(names)}
    edges = [("com.a-blog", "com.rival"), ("com.a-blog", "app.pella"), ("com.forum", "com.rival"),
             ("com.forum", "com.example"), ("net.links", "com.rival"), ("net.links", "app.pella"),
             ("org.wiki", "com.example"), ("com.rival", "com.rival")]
    edges_txt = "".join(f"{ids[a]}\t{ids[b]}\n" for a, b in sorted(edges, key=lambda e: (ids[e[0]], ids[e[1]])))
    v = tmp_path / "v.txt.gz"
    e = tmp_path / "e.txt.gz"
    v.write_bytes(gzip.compress(vertices.encode()))
    e.write_bytes(gzip.compress(edges_txt.encode()))
    for d in ("rival.com", "pella.app"):
        conn.execute("INSERT INTO competitors VALUES(?,?,?)", (site["id"], d, None))
    stats = backlinks.process_release(conn, "r1", ["example.com", "rival.com", "pella.app", "absent.org"],
                                      workdir=str(tmp_path / "w"), vertices_url=str(v), edges_url=str(e),
                                      stream_cmd=lambda u: f"gzip -dc < '{u}'", released="CC-MAIN-2026-01")
    assert stats["refdomains_total"] == {"example.com": 2, "rival.com": 3, "pella.app": 2}
    assert stats["targets_missing"] == ["absent.org"]
    refs = {r["refdomain"] for r in backlinks.refdomains_of(conn, "rival.com")}
    assert refs == {"a-blog.com", "forum.com", "links.net"}  # self link dropped
    gap = backlinks.link_gap(conn, site, min_competitors=2)
    assert {g["refdomain"] for g in gap} == {"a-blog.com", "links.net"}  # forum.com already links to us
    summ = {r["domain"]: r for r in backlinks.summary(conn, site)}
    assert summ["rival.com"]["shared_with_us"] == 1 and summ["example.com"]["refdomains"] == 2
    assert not os.listdir(tmp_path / "w")  # temp files removed
    # a second release: wiki.org stops linking to us, links.net starts
    edges2 = [("com.forum", "com.example"), ("net.links", "com.example")]
    e.write_bytes(gzip.compress("".join(f"{ids[a]}\t{ids[b]}\n" for a, b in edges2).encode()))
    backlinks.process_release(conn, "r2", ["example.com", "rival.com", "pella.app"], workdir=str(tmp_path / "w"),
                              vertices_url=str(v), edges_url=str(e), stream_cmd=lambda u: f"gzip -dc < '{u}'",
                              released="CC-MAIN-2026-05")
    assert [r["refdomain"] for r in backlinks.changes(conn, site, kind="new")] == ["links.net"]
    assert [r["refdomain"] for r in backlinks.changes(conn, site, kind="lost")] == ["wiki.org"]


def test_run_psi_uses_account_token_and_stops_on_keyless_daily_quota(conn, site):
    conn.execute("INSERT INTO psi_urls VALUES(?,?)", (site["id"], "https://example.com/"))
    seen = []

    def ok(req):
        seen.append(req.headers.get("authorization"))
        return httpx.Response(200, json={"lighthouseResult": {"categories": {"performance": {"score": 0.5}}}})

    class Acc:
        def token(self):
            return "tok"

    n = psi.run_psi(conn, site, http=httpx.Client(transport=httpx.MockTransport(ok)), pause=0, account=Acc(),
                    strategies=("mobile",))
    assert n == 1 and seen == ["Bearer tok"]
    calls = []

    def quota(req):
        calls.append(1)
        return httpx.Response(429, text="Quota exceeded for quota metric 'Queries' and limit 'Queries per day'")

    psi.run_psi(conn, site, http=httpx.Client(transport=httpx.MockTransport(quota)), pause=0, strategies=("mobile",))
    assert len(calls) == 1
    row = conn.execute("SELECT error FROM psi_results ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == "HTTP 429"
