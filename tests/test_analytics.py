from seo_tracker import analytics
from seo_tracker.db import DimCache


def seed(conn, site_id, rows):
    q, p = DimCache(conn, "queries", "text"), DimCache(conn, "pages", "url")
    for day, query, page, country, clicks, impr, pos in rows:
        conn.execute("INSERT OR REPLACE INTO gsc_qp VALUES(?,?,?,?,?,?,?,?,?)",
                     (site_id, day, q.id(query), p.id(page), country, "desktop", clicks, impr, pos))
        cur = conn.execute("SELECT clicks, impressions, position FROM gsc_q WHERE site_id=? AND date=? AND query_id=? "
                           "AND country=? AND device='desktop'", (site_id, day, q.id(query), country)).fetchone()
        if cur:
            conn.execute("UPDATE gsc_q SET clicks=clicks+?, impressions=impressions+?, position=MIN(position, ?) "
                         "WHERE site_id=? AND date=? AND query_id=? AND country=?",
                         (clicks, impr, pos, site_id, day, q.id(query), country))
        else:
            conn.execute("INSERT INTO gsc_q VALUES(?,?,?,?,?,?,?,?)", (site_id, day, q.id(query), country, "desktop",
                                                                       clicks, impr, pos))
        conn.execute("INSERT OR IGNORE INTO gsc_daily VALUES(?,?,?,?,0,0,0)", (site_id, day, country, "desktop"))
    conn.commit()


def test_detect_cannibalization_merges_fragments_and_scores():
    rows = [
        {"query": "bot hosting", "url": "https://x.com/en/bots", "c": 5, "i": 600, "pw": 600 * 8},
        {"query": "bot hosting", "url": "https://x.com/en/bots#faq", "c": 0, "i": 100, "pw": 100 * 8},
        {"query": "bot hosting", "url": "https://x.com/en/", "c": 1, "i": 300, "pw": 300 * 12},
        {"query": "solo", "url": "https://x.com/a", "c": 1, "i": 100, "pw": 100},
        {"query": "solo", "url": "https://x.com/a#b", "c": 0, "i": 10, "pw": 10},
        {"query": "tiny", "url": "https://x.com/a", "c": 0, "i": 990, "pw": 990},
        {"query": "tiny", "url": "https://x.com/b", "c": 0, "i": 10, "pw": 10},
    ]
    out = analytics.detect_cannibalization(rows)
    assert [o["query"] for o in out] == ["bot hosting"]
    o = out[0]
    assert o["urls"] == 2 and o["top_url"] == "https://x.com/en/bots"
    assert o["top_share"] == 0.7 and o["second_share"] == 0.3
    assert o["severity"] == "high" and o["score"] == 300.0


def test_cannibalization_from_db(conn, site):
    seed(conn, site["id"], [
        ("2026-11-20", "free discord bot hosting", "https://example.com/en/bots", "usa", 3, 200, 9),
        ("2026-11-20", "free discord bot hosting", "https://example.com/en/bots/free", "usa", 1, 150, 11),
        ("2026-11-21", "other", "https://example.com/en/", "usa", 1, 50, 3),
    ])
    out = analytics.cannibalization(conn, site["id"], days=28)
    assert len(out) == 1 and out[0]["query"] == "free discord bot hosting"
    assert analytics.cannibalization(conn, site["id"], days=28, country="fra") == []


def test_score_opportunities_filters_and_orders():
    rows = [
        {"query": "a", "clicks": 1, "impressions": 1000, "position": 6.0},
        {"query": "b", "clicks": 0, "impressions": 200, "position": 12.0},
        {"query": "top", "clicks": 50, "impressions": 100, "position": 1.5},
        {"query": "far", "clicks": 0, "impressions": 5000, "position": 35.0},
        {"query": "good ctr", "clicks": 30, "impressions": 100, "position": 8.0},
    ]
    out = analytics.score_opportunities(rows)
    assert [o["query"] for o in out] == ["a", "b"]
    assert out[0]["potential_top3"] == 109.0


def test_compare_pages_reports_losers_only():
    cur = {"https://x/a": [5, 100, 500.0], "https://x/b": [20, 100, 300.0]}
    prev = {"https://x/a": [15, 120, 480.0], "https://x/b": [10, 90, 300.0], "https://x/gone": [4, 50, 400.0]}
    out = analytics.compare_pages(cur, prev)
    assert [o["url"] for o in out] == ["https://x/a", "https://x/gone"]
    assert out[0]["delta_clicks"] == -10 and out[0]["delta_pct"] == -66.7


def test_keyword_alert_on_drop(conn, site):
    rows = []
    for d in range(1, 8):
        rows.append((f"2026-11-{d:02d}", "vps pas cher", "https://example.com/fr/vps/pas-cher", "fra", 1, 20, 4.0))
    for d in range(8, 15):
        rows.append((f"2026-11-{d:02d}", "vps pas cher", "https://example.com/fr/vps", "fra", 0, 20, 9.0))
    seed(conn, site["id"], rows)
    conn.execute("INSERT INTO tracked_keywords(site_id, keyword, country) VALUES(?,?,?)", (site["id"], "vps pas cher", "fra"))
    rep = analytics.keyword_report(conn, site["id"], window=7)
    assert rep[0]["position"] == 9.0 and rep[0]["change_7d"] == 5.0
    kinds = {a["kind"] for a in analytics.keyword_alerts(rep)}
    assert kinds == {"rank_drop", "url_change"}


def test_brand_terms_excluded(conn, site):
    from seo_tracker.db import brand_terms, is_brand
    conn.execute("UPDATE sites SET brand_terms='ex ample' WHERE id=?", (site["id"],))
    row = conn.execute("SELECT * FROM sites WHERE id=?", (site["id"],)).fetchone()
    terms = brand_terms(row)
    assert terms == ["ex ample", "example"]
    assert is_brand("example minecraft", terms) and is_brand("exam ple", ["ex ample"]) and not is_brand("vps", terms)
    seed(conn, site["id"], [
        ("2026-11-20", "example hosting", "https://example.com/a", "usa", 3, 200, 2),
        ("2026-11-20", "example hosting", "https://example.com/b", "usa", 1, 150, 3),
    ])
    assert analytics.cannibalization(conn, site["id"], exclude=terms) == []
    assert len(analytics.cannibalization(conn, site["id"])) == 1
