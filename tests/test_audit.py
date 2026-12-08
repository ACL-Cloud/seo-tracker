import gzip
import json

import httpx

from seo_tracker import audit


def page(title, desc="A description that is long enough to pass the minimum length check for a meta tag.",
         canonical=None, hreflang=(), h1=1, robots=None, links=(), ld=True):
    head = [f"<title>{title}</title>"] if title is not None else []
    if desc is not None:
        head.append(f'<meta name="description" content="{desc}">')
    if canonical:
        head.append(f'<link rel="canonical" href="{canonical}">')
    for lang, href in hreflang:
        head.append(f'<link rel="alternate" hreflang="{lang}" href="{href}">')
    if robots:
        head.append(f'<meta name="robots" content="{robots}">')
    if ld:
        head.append('<script type="application/ld+json">{"@type": "Organization"}</script>')
    body = "".join("<h1>Heading</h1>" for _ in range(h1)) + "".join(f'<a href="{l}">x</a>' for l in links)
    return f"<html><head>{''.join(head)}</head><body><svg><title>icon</title></svg>{body}</body></html>"


B = "https://example.com"
SITEMAP_INDEX = f"""<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>{B}/sitemap-1.xml.gz</loc></sitemap></sitemapindex>"""
URLSET = f"""<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>{B}/en/</loc></url><url><loc>{B}/fr/</loc></url><url><loc>{B}/en/old</loc></url>
<url><loc>{B}/en/chain</loc></url><url><loc>{B}/en/hidden</loc></url><url><loc>{B}/en/dup</loc></url>
<url><loc>{B}/en/gone</loc></url><url><loc>{B}/en/</loc></url></urlset>"""

PAGES = {
    "/en/": page("Home EN", canonical=f"{B}/en/", hreflang=[("en", f"{B}/en/"), ("fr", f"{B}/fr/")],
                 links=["/en/dup", "/en/missing", "/en/old", "mailto:x@y.z", "https://other.com/"]),
    "/fr/": page("Accueil FR", canonical=f"{B}/fr/", hreflang=[("fr", f"{B}/fr/")]),  # does not link back to /en/
    "/en/new": page("A page that moved here", canonical=f"{B}/en/new"),
    "/en/final": page("Final destination page", canonical=f"{B}/en/final"),
    "/en/hidden": page("Hidden page title", robots="noindex, follow", canonical=f"{B}/en/hidden"),
    "/en/dup": page("Home EN", desc=None, h1=0, canonical=f"{B}/en/", ld=False),
}
REDIRECTS = {"/en/old": "/en/new", "/en/chain": "/en/step", "/en/step": "/en/final"}


def handler(request: httpx.Request):
    path = request.url.path
    if path == "/sitemap.xml":
        return httpx.Response(200, content=SITEMAP_INDEX.encode())
    if path == "/sitemap-1.xml.gz":
        return httpx.Response(200, content=gzip.compress(URLSET.encode()))
    if path in REDIRECTS:
        return httpx.Response(301, headers={"location": REDIRECTS[path]})
    if path in PAGES:
        return httpx.Response(200, text=PAGES[path], headers={"content-type": "text/html; charset=utf-8"})
    return httpx.Response(404, text="nope")


def crawl():
    c = audit.Crawler(httpx.Client(transport=httpx.MockTransport(handler)), workers=2)
    return c.crawl(f"{B}/sitemap.xml")


def test_parse_page_ignores_svg_title_and_reads_tags():
    p = audit.parse_page(PAGES["/en/"])
    assert p.title == "Home EN"
    assert p.canonical == f"{B}/en/"
    assert ("fr", f"{B}/fr/") in p.hreflang
    assert p.h1_count == 1 and len(p.jsonld) == 1
    assert json.loads(p.jsonld[0])["@type"] == "Organization"


def test_parse_sitemap_index_and_gzip():
    urls, children = audit.parse_sitemap(SITEMAP_INDEX.encode())
    assert urls == [] and children == [f"{B}/sitemap-1.xml.gz"]
    urls, children = audit.parse_sitemap(gzip.compress(URLSET.encode()))
    assert len(urls) == 8 and children == []


def test_crawl_and_analyze():
    pages, extra = crawl()
    assert len(pages) == 7  # duplicate /en/ removed
    chain = next(p for p in pages if p.url.endswith("/en/chain"))
    assert chain.hops == 2 and chain.final_url == f"{B}/en/final"
    assert f"{B}/en/missing" in extra and extra[f"{B}/en/missing"].status == 404
    issues = audit.analyze(pages, extra)
    got = {(i["code"], i["url"].replace(B, "")) for i in issues}
    expected = {
        ("status_error", "/en/gone"),
        ("redirect_in_sitemap", "/en/old"),
        ("redirect_in_sitemap", "/en/chain"),
        ("redirect_chain", "/en/chain"),
        ("noindex_in_sitemap", "/en/hidden"),
        ("title_duplicate", "/en/"),
        ("title_duplicate", "/en/dup"),
        ("meta_missing", "/en/dup"),
        ("h1_missing", "/en/dup"),
        ("jsonld_missing", "/en/dup"),
        ("canonical_not_self", "/en/dup"),
        ("hreflang_not_reciprocal", "/en/"),
        ("broken_internal_link", "/en/missing"),
        ("internal_link_redirect", "/en/old"),
        ("title_too_short", "/en/"),
        ("title_too_short", "/fr/"),
    }
    missing = expected - got
    assert not missing, missing
    assert ("hreflang_not_reciprocal", "/fr/") not in got
    assert not any(c == "title_duplicate" and u == "/en/hidden" for c, u in got)


def test_diff_and_summary():
    prev = [{"code": "a", "url": "1"}, {"code": "b", "url": "2"}]
    cur = [{"code": "a", "url": "1", "severity": "error"}, {"code": "c", "url": "3", "severity": "notice"}]
    d = audit.diff_issues(prev, cur)
    assert [i["code"] for i in d["new"]] == ["c"] and [i["code"] for i in d["fixed"]] == ["b"]
    s = audit.summarize(cur)
    assert s["by_severity"] == {"error": 1, "notice": 1}


def test_run_audit_stores_run(conn, site):
    rid = audit.run_audit(conn, site, http=httpx.Client(transport=httpx.MockTransport(handler)), workers=2)
    run = conn.execute("SELECT * FROM audit_runs WHERE id=?", (rid,)).fetchone()
    assert run["status"] == "done" and run["pages"] == 7 and run["issues"] > 10
    assert conn.execute("SELECT COUNT(*) FROM audit_pages WHERE run_id=?", (rid,)).fetchone()[0] >= 7
