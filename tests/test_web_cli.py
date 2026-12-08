import json

from fastapi.testclient import TestClient


def test_web_views_and_exports(conn, site, monkeypatch):
    monkeypatch.setenv("SEO_SCHEDULER", "0")
    from seo_tracker import web
    web._conn = conn
    conn.execute("INSERT INTO tracked_keywords(site_id, keyword, country) VALUES(?,?,?)", (site["id"], "vps", "fra"))
    conn.commit()
    with TestClient(web.app) as c:
        assert c.get("/healthz").json()["ok"]
        for view, _ in web.NAV:
            r = c.get(f"/s/example.com/{view}")
            assert r.status_code == 200, view
            assert c.get(f"/api/s/example.com/{view}").status_code == 200
        r = c.get("/s/example.com/keywords?format=csv")
        assert r.text.splitlines()[0].startswith("keyword,country")
        r = c.post("/s/example.com/keywords", data={"keyword": "Bot Hosting", "country": "usa,gbr"},
                   follow_redirects=False)
        assert r.status_code == 303
        assert conn.execute("SELECT COUNT(*) FROM tracked_keywords WHERE keyword='bot hosting'").fetchone()[0] == 2
        assert c.get("/s/nope.com/overview").status_code == 404
    web._conn = None


def test_cli_seed_and_reports(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SEO_DB_PATH", str(tmp_path / "c.db"))
    monkeypatch.setenv("SEO_DATA_DIR", str(tmp_path))
    from seo_tracker import cli
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"sites": [{"domain": "ex.org", "keywords": [{"keyword": "A B", "countries": ["fra", "all"]}],
                                        "competitors": ["rival.org"], "psi_urls": ["https://ex.org/"]}]}))
    cli.main(["seed", "--file", str(f)])
    assert "2 tracked keywords" in capsys.readouterr().out
    for cmd in (["report"], ["keywords", "--all"], ["cannibal"], ["opps"], ["audit"], ["psi"], ["serp"], ["serp", "--sov"],
                ["backlinks"], ["backlinks", "--gap"], ["competitors"], ["alerts"], ["status"], ["sites"]):
        cli.main(cmd)
        assert capsys.readouterr().out
    cli.main(["keywords", "--all", "--json"])
    assert json.loads(capsys.readouterr().out)[0]["keyword"] == "a b"
