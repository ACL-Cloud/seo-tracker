"""Web UI (server-rendered) + JSON API + CSV export. Bind it to localhost; there is no login."""
from __future__ import annotations

import contextlib
import json
import threading
from datetime import date, timedelta
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__, analytics, audit, backlinks, budget, jobs, psi, scheduler, serp
from .config import settings
from .db import brand_terms, connect, latest_gsc_date
from .util import to_csv

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))


@contextlib.asynccontextmanager
async def lifespan(app):
    jobs.mark_interrupted(conn())
    sched = scheduler.start()
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="seo-tracker", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
_conn_lock = threading.Lock()
_conn = None


def conn():
    global _conn
    with _conn_lock:
        if _conn is None:
            _conn = connect(settings().db_path)
        return _conn


def site_or_404(domain: str):
    row = conn().execute("SELECT * FROM sites WHERE domain=?", (domain,)).fetchone()
    if not row:
        raise HTTPException(404, "unknown site")
    return row


def _i(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# Each view returns {"title", "note", "tables": [{"name", "rows", "cols": [(key, label, kind)]}]}
# kind: "" text, "n" number, "pos" position, "pct" ratio shown as %, "url" link, "delta" position delta

def v_overview(c, site, q):
    days = _i(q.get("days"), 28)
    ov = analytics.overview(c, site["id"], days, q.get("country"), limit=25)
    cur, prev = ov["current"], ov["prev"]
    return {"title": "Overview", "note": f"{ov['period'][0]} to {ov['period'][1]}, compared with the previous {days} days",
            "kpis": [("Clicks", cur["clicks"], prev["clicks"], "n"), ("Impressions", cur["impressions"], prev["impressions"], "n"),
                     ("CTR", cur["ctr"], prev["ctr"], "pct"), ("Avg position", cur["position"], prev["position"], "pos")],
            "tables": [
                {"name": "Top queries", "rows": ov["top_queries"], "cols": [("query", "Query", ""), ("clicks", "Clicks", "n"),
                 ("impressions", "Impr.", "n"), ("ctr", "CTR", "pct"), ("position", "Pos.", "pos")]},
                {"name": "Top pages", "rows": ov["top_pages"], "cols": [("page", "Page", "url"), ("clicks", "Clicks", "n"),
                 ("impressions", "Impr.", "n"), ("ctr", "CTR", "pct"), ("position", "Pos.", "pos")]},
                {"name": "Countries", "rows": ov["countries"], "cols": [("country", "Country", ""), ("clicks", "Clicks", "n"),
                 ("impressions", "Impr.", "n"), ("ctr", "CTR", "pct"), ("position", "Pos.", "pos")]},
            ]}


def v_keywords(c, site, q):
    window = _i(q.get("window"), 7)
    rows = analytics.keyword_report(c, site["id"], window=window)
    rows.sort(key=lambda r: (r["position"] is None, r["position"] or 0))
    return {"title": "Tracked keywords", "form": "keyword",
            "note": f"Search Console, {window}-day window; change: negative = moved up. Ranking URL = most clicks/impressions.",
            "tables": [{"name": "Keywords", "rows": rows, "cols": [
                ("keyword", "Keyword", ""), ("country", "Country", ""), ("position", "Pos.", "pos"),
                ("change_7d", "vs 7 d", "delta"), ("change_28d", "vs 28 d", "delta"), ("clicks", "Clicks", "n"),
                ("impressions", "Impr.", "n"), ("ctr", "CTR", "pct"), ("url", "Ranking URL", "url"), ("urls", "URLs", "n"),
                ("tags", "Tags", "")]}]}


def v_cannibal(c, site, q):
    days = _i(q.get("days"), 28)
    rows = analytics.cannibalization(c, site["id"], days, q.get("country"), min_impressions=_i(q.get("min"), 20), limit=200,
                                     exclude=None if q.get("brand") == "1" else brand_terms(site))
    detail = [dict(p, query=r["query"]) for r in rows for p in r["pages"]]
    return {"title": "Cannibalization", "note": f"Queries where at least two URLs each took >= 5% of impressions, last {days} days."
            " Score = impressions not captured by the main URL. Brand queries hidden (add ?brand=1 to show them).",
            "tables": [
                {"name": "Queries", "rows": rows, "cols": [
                    ("query", "Query", ""), ("impressions", "Impr.", "n"), ("clicks", "Clicks", "n"), ("urls", "URLs", "n"),
                    ("severity", "Severity", ""), ("score", "Score", "n"), ("top_url", "Main URL", "url"),
                    ("top_share", "Share", "pct"), ("top_position", "Pos.", "pos"), ("second_url", "Second URL", "url"),
                    ("second_share", "Share", "pct"), ("second_position", "Pos.", "pos")]},
                {"name": "All competing URLs", "rows": detail, "cols": [
                    ("query", "Query", ""), ("url", "URL", "url"), ("impressions", "Impr.", "n"), ("clicks", "Clicks", "n"),
                    ("share", "Share", "pct"), ("position", "Pos.", "pos")]},
            ]}


def v_opps(c, site, q):
    days = _i(q.get("days"), 28)
    sd = analytics.striking_distance(c, site["id"], days, q.get("country"), _i(q.get("min"), 50), 100,
                                     exclude=None if q.get("brand") == "1" else brand_terms(site))
    lp = analytics.losing_pages(c, site["id"], days, q.get("country"), 100)
    return {"title": "Opportunities", "note": f"Last {days} days vs the {days} days before.",
            "tables": [
                {"name": "Striking distance (positions 4-20, CTR under the curve)", "rows": sd, "cols": [
                    ("query", "Query", ""), ("position", "Pos.", "pos"), ("impressions", "Impr.", "n"), ("clicks", "Clicks", "n"),
                    ("ctr", "CTR", "pct"), ("expected_ctr", "Expected", "pct"), ("potential_top3", "+clicks in top 3", "n"),
                    ("url", "URL", "url")]},
                {"name": "Pages losing clicks", "rows": lp, "cols": [
                    ("url", "URL", "url"), ("prev_clicks", "Before", "n"), ("clicks", "Now", "n"), ("delta_clicks", "Delta", "n"),
                    ("delta_pct", "%", "n"), ("prev_position", "Pos. before", "pos"), ("position", "Pos. now", "pos")]},
            ]}


def v_audit(c, site, q):
    runs = audit.latest_runs(c, site["id"], 2)
    if not runs:
        return {"title": "Site audit", "note": "No audit yet: `seo-tracker audit --run`.", "tables": []}
    cur = runs[0]
    issues = audit.load_issues(c, cur["id"])
    d = audit.diff_issues(audit.load_issues(c, runs[1]["id"]), issues) if len(runs) > 1 else {"new": [], "fixed": []}
    summ = json.loads(cur["summary_json"] or "{}")
    code = q.get("code")
    sel = [i for i in issues if not code or i["code"] == code]
    order = {"error": 0, "warning": 1, "notice": 2}
    sel.sort(key=lambda i: (order.get(i["severity"], 3), i["code"], i["url"]))
    by = [{"code": k, "severity": audit.SEVERITY.get(k, ""), "count": v,
           "new": sum(1 for i in d["new"] if i["code"] == k), "fixed": sum(1 for i in d["fixed"] if i["code"] == k)}
          for k, v in summ.get("by_code", {}).items()]
    by.sort(key=lambda r: (order.get(r["severity"], 3), -r["count"]))
    return {"title": "Site audit", "note": f"Run #{cur['id']} {cur['started_at']}: {cur['pages']} sitemap URLs, "
            f"{summ.get('extra_checked', 0)} linked URLs checked, {cur['issues']} issues"
            + (f"; vs run #{runs[1]['id']}: {len(d['new'])} new, {len(d['fixed'])} fixed" if len(runs) > 1 else ""),
            "tables": [
                {"name": "Issues by type", "rows": by, "cols": [("severity", "Severity", ""), ("code", "Issue", "code"),
                 ("count", "Count", "n"), ("new", "New", "n"), ("fixed", "Fixed", "n")]},
                {"name": f"Issues{' - ' + code if code else ''}", "rows": sel[:2000], "cols": [
                    ("severity", "Severity", ""), ("code", "Issue", ""), ("url", "URL", "url"), ("detail", "Detail", "")]},
                {"name": "New since previous run", "rows": d["new"][:500], "cols": [
                    ("code", "Issue", ""), ("url", "URL", "url"), ("detail", "Detail", "")]},
                {"name": "Fixed since previous run", "rows": d["fixed"][:500], "cols": [
                    ("code", "Issue", ""), ("url", "URL", "url")]},
            ]}


def v_psi(c, site, q):
    rows = psi.latest_psi(c, site["id"])
    return {"title": "Core Web Vitals", "note": "PageSpeed Insights, weekly. Lab = Lighthouse run; field = Chrome UX Report p75.",
            "tables": [{"name": "Latest", "rows": rows, "cols": [
                ("url", "URL", "url"), ("strategy", "Device", ""), ("score", "Score", "n"), ("prev_score", "Prev.", "n"),
                ("lcp_ms", "Lab LCP ms", "n"), ("cls", "Lab CLS", ""), ("tbt_ms", "TBT ms", "n"),
                ("field_lcp_ms", "Field LCP ms", "n"), ("field_cls", "Field CLS", ""), ("field_inp_ms", "Field INP ms", "n"),
                ("field_category", "CrUX", ""), ("fetched_at", "Measured", "")]}]}


def v_serp(c, site, q):
    from .providers.serp import choose_provider
    s = settings()
    prov = choose_provider(s)
    rows = serp.serp_table(c, site)
    sov = serp.share_of_voice(c, site)
    mv = serp.movements(c, site)
    note = (f"Provider {prov.name} ({prov.engine}), depth {min(s.serp_depth, prov.max_depth)}, every {s.serp_every_days} days; "
            f"budget {budget.used(c, prov.name):g} / {s.serp_monthly_cap or serp.DEFAULT_CAP_UNITS} units this month."
            if prov else "No SERP provider configured. Set SERPER_API_KEY or DATAFORSEO_LOGIN/DATAFORSEO_PASSWORD "
                         "in .env and restart. Positions from Search Console stay available in Keywords.")
    return {"title": "SERP & competitors", "note": note, "tables": [
        {"name": "Rankings (latest snapshot)", "rows": rows, "cols": [
            ("keyword", "Keyword", ""), ("country", "Country", ""), ("device", "Device", ""), ("date", "Date", ""),
            ("rank", "Our rank", "n"), ("change", "Change", "delta"), ("url", "Our URL", "url"),
            ("best_competitor", "Best competitor", ""), ("best_competitor_rank", "Its rank", "n"),
            ("competitors", "Competitors (domain:rank)", "")]},
        {"name": "Share of voice", "rows": sov, "cols": [("domain", "Domain", ""), ("sov_pct", "SoV %", "n"),
                                                        ("top3", "Top 3", "n"), ("top10", "Top 10", "n"),
                                                        ("is_competitor", "Tracked", "")]},
        {"name": "New in top 10", "rows": mv["entrants"], "cols": [
            ("keyword", "Keyword", ""), ("country", "Country", ""), ("domain", "Domain", ""), ("prev_rank", "Was", "n"),
            ("rank", "Now", "n"), ("url", "URL", "url")]},
        {"name": "Big moves", "rows": mv["moves"], "cols": [
            ("keyword", "Keyword", ""), ("country", "Country", ""), ("domain", "Domain", ""), ("prev_rank", "Was", "n"),
            ("rank", "Now", "n"), ("change", "Change", "delta")]},
    ]}


def v_backlinks(c, site, q):
    summ = backlinks.summary(c, site)
    gap = backlinks.link_gap(c, site, _i(q.get("min"), 2), 500)
    new = backlinks.changes(c, site, None, "new", 200)
    lost = backlinks.changes(c, site, None, "lost", 200)
    src = backlinks.sources(c)
    return {"title": "Backlinks", "note": "Referring domains from the Common Crawl domain graph (free, quarterly; a sample "
            "of the web, so counts are lower than commercial indexes). Sources: "
            + (", ".join(x["name"] for x in src) or "none yet: `seo-tracker backlinks --run` (30-60 min)."),
            "tables": [
                {"name": "Referring domains", "rows": summ, "cols": [
                    ("domain", "Domain", ""), ("refdomains", "Ref. domains", "n"), ("stored", "Stored", "n"),
                    ("new", "New", "n"), ("lost", "Lost", "n"),
                    ("shared_with_us", "Shared with us", "n")]},
                {"name": "Link gap: linking to competitors, not to us", "rows": gap, "cols": [
                    ("refdomain", "Referring domain", "domain"), ("competitors", "Competitors", "n"),
                    ("hosts", "Hosts", "n"), ("links_to", "Links to", "")]},
                {"name": "New referring domains (us)", "rows": new, "cols": [("refdomain", "Domain", "domain"), ("hosts", "Hosts", "n")]},
                {"name": "Lost referring domains (us)", "rows": lost, "cols": [("refdomain", "Domain", "domain"), ("hosts", "Hosts", "n")]},
            ]}


def v_competitors(c, site, q):
    dom = q.get("domain")
    comps = [dict(r) for r in c.execute("SELECT domain, label FROM competitors WHERE site_id=? ORDER BY domain", (site["id"],))]
    tables = [{"name": "Competitor set", "rows": comps, "cols": [("domain", "Domain", "comp"), ("label", "Label", "")]}]
    if dom:
        tables.insert(0, {"name": f"{dom}: tracked SERPs", "rows": serp.domain_view(c, site, dom), "cols": [
            ("keyword", "Keyword", ""), ("country", "Country", ""), ("rank", "Its rank", "n"), ("our_rank", "Our rank", "n"),
            ("url", "URL", "url")]})
        tables.insert(1, {"name": f"{dom}: top referring domains", "rows": backlinks.refdomains_of(c, dom, 200), "cols": [
            ("refdomain", "Domain", "domain"), ("hosts", "Hosts", "n")]})
    return {"title": "Competitors", "form": "competitor", "note": "Click a domain for its SERP and backlink view.",
            "tables": tables}


def v_alerts(c, site, q):
    since = (date.today() - timedelta(days=_i(q.get("days"), 30))).isoformat()
    rows = [dict(r) for r in c.execute("SELECT date, kind, subject, detail FROM alerts WHERE site_id=? AND date>=? "
                                       "ORDER BY date DESC, id DESC", (site["id"], since))]
    jobs_ = [dict(r) for r in c.execute("SELECT job, started_at, finished_at, status, detail FROM job_runs ORDER BY id DESC LIMIT 30")]
    return {"title": "Alerts & jobs", "note": "Rank drops > 3 positions, ranking URL changes, SERP drops.",
            "tables": [{"name": "Alerts", "rows": rows, "cols": [("date", "Date", ""), ("kind", "Kind", ""),
                                                                 ("subject", "Subject", ""), ("detail", "Detail", "")]},
                       {"name": "Jobs", "rows": jobs_, "cols": [("job", "Job", ""), ("started_at", "Started", ""),
                                                                ("finished_at", "Finished", ""), ("status", "Status", ""),
                                                                ("detail", "Detail", "")]}]}


VIEWS = {"overview": v_overview, "keywords": v_keywords, "cannibal": v_cannibal, "opps": v_opps, "serp": v_serp,
         "competitors": v_competitors, "backlinks": v_backlinks, "audit": v_audit, "psi": v_psi, "alerts": v_alerts}
NAV = [("overview", "Overview"), ("keywords", "Keywords"), ("cannibal", "Cannibalization"), ("opps", "Opportunities"),
       ("serp", "SERP"), ("competitors", "Competitors"), ("backlinks", "Backlinks"), ("audit", "Audit"),
       ("psi", "Web Vitals"), ("alerts", "Alerts")]


@app.get("/healthz")
def healthz():
    c = conn()
    c.execute("SELECT 1").fetchone()
    return {"ok": True, "version": __version__}


@app.get("/")
def index():
    row = conn().execute("SELECT domain FROM sites ORDER BY id LIMIT 1").fetchone()
    if not row:
        return PlainTextResponse("no site configured: run `seo-tracker seed --file ...` or `seo-tracker site-add`")
    return RedirectResponse(f"/s/{row[0]}/overview")


@app.get("/api/sites")
def api_sites():
    c = conn()
    return [dict(r) | {"latest_gsc": latest_gsc_date(c, r["id"])} for r in c.execute("SELECT * FROM sites")]


@app.get("/api/s/{domain}/{view}")
def api_view(domain: str, view: str, request: Request):
    if view not in VIEWS:
        raise HTTPException(404)
    data = VIEWS[view](conn(), site_or_404(domain), dict(request.query_params))
    return JSONResponse(json.loads(json.dumps({k: v for k, v in data.items() if k != "form"}, default=str)))


@app.get("/s/{domain}/{view}")
def page(domain: str, view: str, request: Request):
    if view not in VIEWS:
        raise HTTPException(404)
    c = conn()
    site = site_or_404(domain)
    q = dict(request.query_params)
    data = VIEWS[view](c, site, q)
    fmt = q.get("format")
    if fmt == "csv":
        t = data["tables"][_i(q.get("t"), 0)] if data["tables"] else {"rows": [], "cols": []}
        body = to_csv([{k: r.get(k) for k, _, _ in t["cols"]} for r in t["rows"]], [k for k, _, _ in t["cols"]])
        return PlainTextResponse(body, media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{domain}-{view}.csv"'})
    if fmt == "json":
        return api_view(domain, view, request)
    sites = [r[0] for r in c.execute("SELECT domain FROM sites ORDER BY domain")]
    qs = "&".join(f"{k}={v}" for k, v in q.items() if k not in ("format", "t"))
    return templates.TemplateResponse(request, "view.html", {
        "site": site, "sites": sites, "view": view, "nav": NAV, "data": data, "qs": qs, "q": q,
        "latest": latest_gsc_date(c, site["id"]), "version": __version__})


@app.post("/s/{domain}/keywords")
def add_keyword(domain: str, keyword: str = Form(...), country: str = Form("all"), tags: str = Form("")):
    c = conn()
    site = site_or_404(domain)
    for cc in country.split(","):
        c.execute("INSERT OR IGNORE INTO tracked_keywords(site_id, keyword, country, tags) VALUES(?,?,?,?)",
                  (site["id"], keyword.lower().strip(), cc.strip().lower() or "all", tags))
    c.commit()
    return RedirectResponse(f"/s/{domain}/keywords", status_code=303)


@app.post("/s/{domain}/competitors")
def add_competitor(domain: str, competitor: str = Form(...), label: str = Form("")):
    c = conn()
    site = site_or_404(domain)
    c.execute("INSERT OR IGNORE INTO competitors VALUES(?,?,?)", (site["id"], competitor.lower().strip(), label or None))
    c.commit()
    return RedirectResponse(f"/s/{domain}/competitors", status_code=303)
