import json
from datetime import date

import httpx

from seo_tracker import analytics, gsc


class FakeAccount:
    def token(self):
        return "t"


def make_client(days_rows):
    calls = []

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        calls.append(body)
        dims = body["dimensions"]
        rows = days_rows.get((body["startDate"], tuple(dims)), [])
        start = body.get("startRow", 0)
        return httpx.Response(200, json={"rows": rows[start:start + body["rowLimit"]]})

    return gsc.GSCClient(FakeAccount(), http=httpx.Client(transport=httpx.MockTransport(handler))), calls


def r(keys, c, i, p):
    return {"keys": keys, "clicks": c, "impressions": i, "ctr": c / i if i else 0, "position": p}


def test_parse_rows_skips_bad_and_rounds():
    out = gsc.parse_rows([r(["a", "b"], 1.0, 10.0, 3.2), {"keys": ["x"]}], ["query", "page"])
    assert out == [{"query": "a", "page": "b", "clicks": 1, "impressions": 10, "position": 3.2}]


def test_days_to_sync_fills_gaps_and_refreshes_recent(conn, site):
    today = date(2026, 11, 28)
    days = gsc.days_to_sync(conn, site["id"], today, history_days=10)
    assert days[0] == "2026-11-25" and days[-1] == "2026-11-18" and len(days) == 8
    gsc.store_day(conn, site["id"], "2026-11-20", [], [], [])
    gsc.store_day(conn, site["id"], "2026-11-25", [], [], [])
    days = gsc.days_to_sync(conn, site["id"], today, history_days=10)
    assert "2026-11-20" not in days
    assert "2026-11-25" in days  # recent days are always refreshed


def test_sync_stores_and_merges_case_variants(conn, site, monkeypatch):
    day = "2026-11-25"
    rows = {
        (day, ("query", "page", "country", "device")): [
            r(["Bot Hosting", "https://example.com/en/bots", "usa", "DESKTOP"], 2, 40, 5.0),
            r(["bot  hosting", "https://example.com/en/bots", "usa", "DESKTOP"], 1, 10, 7.0),
            r(["bot hosting", "https://example.com/en/", "usa", "MOBILE"], 0, 30, 9.0),
        ],
        (day, ("query", "country", "device")): [
            r(["bot hosting", "usa", "DESKTOP"], 3, 45, 5.2),
            r(["bot hosting", "usa", "MOBILE"], 0, 30, 9.0),
        ],
        (day, ("country", "device")): [r(["usa", "DESKTOP"], 3, 60, 5.0), r(["usa", "MOBILE"], 0, 40, 9.0)],
    }
    client, calls = make_client(rows)
    res = gsc.sync_site(conn, client, site, today=date(2026, 11, 28), history_days=3)
    assert res["days"] == 1
    qp = conn.execute("SELECT clicks, impressions, position FROM gsc_qp WHERE device='desktop'").fetchall()
    assert len(qp) == 1 and qp[0]["clicks"] == 3 and qp[0]["impressions"] == 50
    assert abs(qp[0]["position"] - 5.4) < 1e-9  # (5*40 + 7*10) / 50
    # re-sync replaces the day, no duplicates
    gsc.sync_site(conn, client, site, today=date(2026, 11, 28), history_days=3)
    assert conn.execute("SELECT COUNT(*) FROM gsc_qp").fetchone()[0] == 2
    conn.execute("INSERT INTO tracked_keywords(site_id, keyword, country) VALUES(?,?,?)", (site["id"], "bot hosting", "usa"))
    rep = analytics.keyword_report(conn, site["id"], window=7)
    assert rep[0]["clicks"] == 3 and rep[0]["impressions"] == 75
    assert rep[0]["url"] == "https://example.com/en/bots" and rep[0]["urls"] == 2


def test_pagination(conn, site):
    day = "2026-11-25"
    many = [r([f"q{i}", "https://example.com/", "fra", "DESKTOP"], 0, 1, 10) for i in range(gsc.ROW_LIMIT + 5)]
    client, calls = make_client({(day, ("query", "page", "country", "device")): many})
    out = client.query("sc-domain:example.com", day, ["query", "page", "country", "device"])
    assert len(out) == gsc.ROW_LIMIT + 5
    assert [c["startRow"] for c in calls] == [0, gsc.ROW_LIMIT]
