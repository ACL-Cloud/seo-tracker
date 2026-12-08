"""Command line interface: compact text reports for terminals and agents (`--json` for machine output)."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, timedelta

from . import analytics, audit, backlinks, budget, jobs, psi, serp
from .config import settings
from .db import add_site, brand_terms, connect, get_site, latest_gsc_date
from .util import fmt_delta, fmt_pos, text_table


def _conn():
    return connect(settings().db_path)


def _out(args, data, text: str):
    if getattr(args, "json", False):
        print(json.dumps(data, indent=1, default=str, ensure_ascii=False))
    else:
        print(text)


def _pct(x):
    return f"{100 * x:.1f}%" if x is not None else "-"


def _chg(cur, prev):
    if not prev:
        return ""
    return f" ({'+' if cur >= prev else ''}{100 * (cur - prev) / prev:.0f}%)"


# ---------------------------------------------------------------- commands

def cmd_seed(args):
    conn = _conn()
    cfg = json.load(open(args.file))
    for s in cfg["sites"]:
        sid = add_site(conn, s["domain"], s.get("gsc_property"), s.get("base_url"), s.get("sitemap_url"))
        if s.get("brand_terms"):
            conn.execute("UPDATE sites SET brand_terms=? WHERE id=?", (",".join(s["brand_terms"]), sid))
        for kw in s.get("keywords", []):
            for c in kw.get("countries", ["all"]):
                conn.execute("INSERT OR IGNORE INTO tracked_keywords(site_id, keyword, country, match, tags) "
                             "VALUES(?,?,?,?,?)", (sid, kw["keyword"].lower().strip(), c, kw.get("match", "exact"),
                                                   kw.get("tags", "")))
        for u in s.get("psi_urls", []):
            conn.execute("INSERT OR IGNORE INTO psi_urls VALUES(?,?)", (sid, u))
        for c in s.get("competitors", []):
            conn.execute("INSERT OR IGNORE INTO competitors VALUES(?,?,?)", (sid, c["domain"] if isinstance(c, dict) else c,
                                                                               c.get("label") if isinstance(c, dict) else None))
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM tracked_keywords WHERE site_id=?", (sid,)).fetchone()[0]
        print(f"{s['domain']}: {n} tracked keywords")


def cmd_sites(args):
    conn = _conn()
    rows = [dict(r) | {"latest_gsc": latest_gsc_date(conn, r["id"])} for r in conn.execute("SELECT * FROM sites")]
    _out(args, rows, text_table(rows, [("domain", "site"), ("gsc_property", "gsc property"),
                                       ("sitemap_url", "sitemap"), ("latest_gsc", "latest gsc day")]))


def cmd_site_add(args):
    conn = _conn()
    add_site(conn, args.domain, args.gsc_property, args.base_url, args.sitemap)
    print(f"site {args.domain} saved")


def cmd_gsc_sites(args):
    from .google_auth import ServiceAccount
    from .gsc import GSCClient
    acc = ServiceAccount.from_b64(settings().gsc_json_b64)
    for s in GSCClient(acc).sites():
        print(s.get("siteUrl"), s.get("permissionLevel"))


def cmd_sync(args):
    def progress(n, total, day, rows):
        if n == 1 or n % 25 == 0 or n == total:
            print(f"  {n}/{total} {day}: {rows} rows", flush=True)
    print(json.dumps(jobs.gsc_sync(args.site, max_days=args.max_days, progress=progress)))


def cmd_report(args):
    conn = _conn()
    site = get_site(conn, args.site)
    ov = analytics.overview(conn, site["id"], args.days, args.country, limit=args.limit)
    kws = analytics.keyword_report(conn, site["id"], window=min(args.days, 7))
    kws_seen = sorted([k for k in kws if k["impressions"]], key=lambda k: (k["position"] or 999))
    cann = analytics.cannibalization(conn, site["id"], args.days, args.country, limit=10, exclude=brand_terms(site))
    al = conn.execute("SELECT date, kind, subject, detail FROM alerts WHERE site_id=? ORDER BY id DESC LIMIT 10",
                      (site["id"],)).fetchall()
    data = {"overview": ov, "keywords": kws_seen, "cannibalization": cann, "alerts": [dict(a) for a in al]}
    c, p = ov["current"], ov["prev"]
    for r in ov["top_queries"] + ov["top_pages"] + ov["countries"]:
        r["ctr"] = _pct(r["ctr"])
    lines = [
        f"{site['domain']}  {ov['period'][0]}..{ov['period'][1]} ({args.days} d, vs previous {args.days} d)"
        + (f"  country={args.country}" if args.country else ""),
        f"clicks {c['clicks']}{_chg(c['clicks'], p['clicks'])}   impressions {c['impressions']}"
        f"{_chg(c['impressions'], p['impressions'])}   ctr {_pct(c['ctr'])} (was {_pct(p['ctr'])})   "
        f"avg pos {fmt_pos(c['position'])} (was {fmt_pos(p['position'])})",
        "", "Top queries", text_table(ov["top_queries"], [("query", "query"), ("clicks", "clk"), ("impressions", "impr"),
                                                          ("ctr", "ctr"), ("position", "pos")]),
        "", "Top pages", text_table(ov["top_pages"], [("page", "page"), ("clicks", "clk"), ("impressions", "impr"),
                                                      ("ctr", "ctr"), ("position", "pos")], max_width=70),
        "", "Countries", text_table(ov["countries"], [("country", "cc"), ("clicks", "clk"), ("impressions", "impr"),
                                                      ("ctr", "ctr"), ("position", "pos")]),
        "", f"Tracked keywords with impressions (7-day window, {len(kws_seen)}/{len(kws)}; 7d/28d: + = moved up)",
        _kw_table(kws_seen[: args.limit * 2]),
        "", "Cannibalization top 10 (brand queries excluded)", _cann_table(cann),
        "", "Latest alerts", text_table([dict(a) for a in al], [("date", "date"), ("kind", "kind"), ("subject", "subject"),
                                                                ("detail", "detail")], max_width=80),
    ]
    _out(args, data, "\n".join(lines))


def _path(url):
    if not url:
        return "-"
    from urllib.parse import urlsplit
    s = urlsplit(url)
    return (s.path or "/") + (f"?{s.query}" if s.query else "")


def _kw_table(rows):
    view = [{**r, "pos": fmt_pos(r["position"]), "d7": fmt_delta(r["change_7d"]), "d28": fmt_delta(r["change_28d"]),
             "ctr_s": _pct(r["ctr"]), "url_s": _path(r["url"])
             + (f" (+{r['urls'] - 1})" if r["urls"] > 1 else "")} for r in rows]
    return text_table(view, [("keyword", "keyword"), ("country", "cc"), ("pos", "pos"), ("d7", "7d"), ("d28", "28d"),
                             ("clicks", "clk"), ("impressions", "impr"), ("ctr_s", "ctr"), ("url_s", "ranking url")],
                      max_width=55)


def _cann_table(rows):
    view = [{**r, "top": f"{_path(r['top_url'])} {100 * r['top_share']:.0f}% p{fmt_pos(r['top_position'])}",
             "second": f"{_path(r['second_url'])} {100 * r['second_share']:.0f}% "
                       f"p{fmt_pos(r['second_position'])}"} for r in rows]
    return text_table(view, [("query", "query"), ("impressions", "impr"), ("urls", "urls"), ("severity", "sev"),
                             ("top", "main url share pos"), ("second", "2nd url share pos")], max_width=58)


def cmd_keywords(args):
    conn = _conn()
    site = get_site(conn, args.site)
    if args.add:
        for c in (args.country or "all").split(","):
            conn.execute("INSERT OR IGNORE INTO tracked_keywords(site_id, keyword, country, match, tags) VALUES(?,?,?,?,?)",
                         (site["id"], args.add.lower().strip(), c.strip(), args.match, args.tags or ""))
        conn.commit()
        print(f"tracking '{args.add}' for {args.country or 'all'}")
        return
    if args.remove:
        q = "DELETE FROM tracked_keywords WHERE site_id=? AND keyword=?"
        a = [site["id"], args.remove.lower().strip()]
        if args.country:
            q += " AND country=?"
            a.append(args.country)
        n = conn.execute(q, a).rowcount
        conn.commit()
        print(f"removed {n}")
        return
    if args.history:
        rows = analytics.keyword_history(conn, site["id"], args.history.lower(), args.country or "all", args.days)
        _out(args, rows, text_table(rows, [("date", "date"), ("position", "pos"), ("clicks", "clk"),
                                           ("impressions", "impr")]))
        return
    rows = analytics.keyword_report(conn, site["id"], window=args.window)
    if args.tag:
        rows = [r for r in rows if args.tag in (r["tags"] or "")]
    if not args.all:
        rows = [r for r in rows if r["impressions"]]
    rows.sort(key=lambda r: (r["position"] is None, r["position"] or 0))
    head = f"{site['domain']} tracked keywords, {args.window}-day window ending {rows[0]['period'][-10:] if rows else '-'}" \
           f" (7d/28d: + better, - worse)"
    _out(args, rows, head + "\n" + _kw_table(rows))


def cmd_cannibal(args):
    conn = _conn()
    site = get_site(conn, args.site)
    rows = analytics.cannibalization(conn, site["id"], args.days, args.country, min_impressions=args.min_impressions,
                                     limit=args.limit, exclude=None if args.include_brand else brand_terms(site))
    if args.query:
        rows = [r for r in rows if args.query in r["query"]]
    if args.json:
        return _out(args, rows, "")
    out = [f"{site['domain']} cannibalization, last {args.days} d (queries where >= 2 URLs share impressions)",
           _cann_table(rows)]
    if args.detail:
        for r in rows:
            out.append(f"\n{r['query']}  ({r['impressions']} impr, {r['clicks']} clk)")
            out.append(text_table(r["pages"], [("url", "url"), ("impressions", "impr"), ("clicks", "clk"),
                                               ("share", "share"), ("position", "pos")], max_width=80))
    print("\n".join(out))


def cmd_opps(args):
    conn = _conn()
    site = get_site(conn, args.site)
    sd = analytics.striking_distance(conn, site["id"], args.days, args.country, args.min_impressions, args.limit,
                                     exclude=None if args.include_brand else brand_terms(site))
    lp = analytics.losing_pages(conn, site["id"], args.days, args.country, args.limit)
    view = [{**r, "ctr_s": _pct(r["ctr"]), "exp": _pct(r["expected_ctr"]),
             "u": _path(r["url"])} for r in sd]
    text = "\n".join([
        f"{site['domain']} opportunities, last {args.days} d",
        "Striking distance (pos 4-20, CTR below curve), sorted by clicks gained if top 3",
        text_table(view, [("query", "query"), ("position", "pos"), ("impressions", "impr"), ("clicks", "clk"),
                          ("ctr_s", "ctr"), ("exp", "exp ctr"), ("potential_top3", "+clk top3"), ("u", "url")],
                   max_width=50),
        "", f"Pages losing clicks vs previous {args.days} d",
        text_table(lp, [("url", "url"), ("prev_clicks", "before"), ("clicks", "now"), ("delta_clicks", "delta"),
                        ("delta_pct", "%"), ("prev_position", "pos before"), ("position", "pos now")], max_width=70),
    ])
    _out(args, {"striking_distance": sd, "losing_pages": lp}, text)


def cmd_audit(args):
    conn = _conn()
    site = get_site(conn, args.site)
    if args.run:
        rid = jobs.audit_run(site["domain"], progress=lambda n, t: print(f"  {n}/{t}", flush=True))
        print(f"audit run done: {rid}")
    runs = audit.latest_runs(conn, site["id"], 2)
    if not runs:
        print("no audit run yet (seo-tracker audit --run)")
        return
    cur = runs[0]
    issues = audit.load_issues(conn, cur["id"])
    summ = json.loads(cur["summary_json"] or "{}")
    d = audit.diff_issues(audit.load_issues(conn, runs[1]["id"]), issues) if len(runs) > 1 else None
    if args.code:
        sel = [i for i in issues if i["code"] == args.code][: args.limit]
        return _out(args, sel, text_table(sel, [("url", "url"), ("detail", "detail")], max_width=110))
    rows = [{"code": k, "severity": audit.SEVERITY.get(k, "?"), "count": v,
             "new": sum(1 for i in d["new"] if i["code"] == k) if d else "-",
             "fixed": sum(1 for i in d["fixed"] if i["code"] == k) if d else "-"} for k, v in summ.get("by_code", {}).items()]
    order = {"error": 0, "warning": 1, "notice": 2}
    rows.sort(key=lambda r: (order.get(r["severity"], 3), -r["count"]))
    text = "\n".join([
        f"{site['domain']} audit #{cur['id']} {cur['started_at']} -> {cur['finished_at']}: {cur['pages']} sitemap URLs, "
        f"{summ.get('extra_checked', 0)} other URLs checked, {cur['issues']} issues {summ.get('by_severity', {})}"
        + (f"; vs run #{runs[1]['id']}: {len(d['new'])} new, {len(d['fixed'])} fixed" if d else ""),
        text_table(rows, [("severity", "sev"), ("code", "issue"), ("count", "count"), ("new", "new"), ("fixed", "fixed")]),
        "", "Examples (errors first; `audit --code <issue>` lists all)",
        text_table(sorted(issues, key=lambda i: order.get(i["severity"], 3))[: args.limit],
                   [("severity", "sev"), ("code", "issue"), ("url", "url"), ("detail", "detail")], max_width=70),
    ])
    _out(args, {"run": cur, "summary": rows, "diff": d}, text)


def cmd_psi(args):
    conn = _conn()
    site = get_site(conn, args.site)
    if args.add_url:
        conn.execute("INSERT OR IGNORE INTO psi_urls VALUES(?,?)", (site["id"], args.add_url))
        conn.commit()
    if args.run:
        jobs.psi_run(site["domain"], progress=lambda u, s, sc, e: print(f"  {s:7} {sc if sc is not None else '-':>5} "
                                                                        f"{e or ''} {u}", flush=True))
    rows = psi.latest_psi(conn, site["id"])
    view = [{**r, "lcp": f"{r['lcp_ms'] / 1000:.1f}s" if r["lcp_ms"] else "-",
             "flcp": f"{r['field_lcp_ms'] / 1000:.1f}s" if r["field_lcp_ms"] else "-",
             "finp": f"{r['field_inp_ms']:.0f}ms" if r["field_inp_ms"] else "-",
             "u": r["url"].replace("https://", "")} for r in rows]
    _out(args, rows, text_table(view, [("u", "url"), ("strategy", "device"), ("score", "score"), ("prev_score", "prev"),
                                       ("lcp", "lab lcp"), ("cls", "lab cls"), ("tbt_ms", "tbt ms"), ("flcp", "field lcp"),
                                       ("field_cls", "field cls"), ("finp", "field inp"), ("field_category", "crux"),
                                       ("fetched_at", "date")]))


def cmd_competitors(args):
    conn = _conn()
    site = get_site(conn, args.site)
    if args.add:
        conn.execute("INSERT OR IGNORE INTO competitors VALUES(?,?,?)", (site["id"], args.add.lower(), args.label))
        conn.commit()
    if args.remove:
        conn.execute("DELETE FROM competitors WHERE site_id=? AND domain=?", (site["id"], args.remove.lower()))
        conn.commit()
    if args.domain:
        rows = serp.domain_view(conn, site, args.domain)
        refs = backlinks.summary(conn, site)
        ref = next((r for r in refs if r["domain"] == args.domain), None)
        text = f"{args.domain}: ranks in {len(rows)} tracked SERPs" + (
            f"; {ref['refdomains']} referring domains ({ref['release']}), {ref['shared_with_us']} shared with us"
            if ref else "") + "\n" + text_table(rows, [("keyword", "keyword"), ("country", "cc"), ("device", "dev"),
                                                       ("rank", "rank"), ("our_rank", "ours"), ("url", "url")], 70)
        return _out(args, {"serp": rows, "backlinks": ref}, text)
    rows = [dict(r) for r in conn.execute("SELECT domain, label FROM competitors WHERE site_id=? ORDER BY domain",
                                          (site["id"],))]
    _out(args, rows, text_table(rows, [("domain", "competitor"), ("label", "label")]))


def cmd_serp(args):
    conn = _conn()
    site = get_site(conn, args.site)
    s = settings()
    if args.run:
        print(json.dumps(jobs.serp_run(site["domain"], limit=args.limit_run)))
    from .providers.serp import available_providers, choose_provider
    prov = choose_provider(s)
    head = (f"SERP provider: {prov.name} ({prov.engine}), depth {min(s.serp_depth, prov.max_depth)}, every "
            f"{s.serp_every_days} d, cap {s.serp_monthly_cap or serp.DEFAULT_CAP_UNITS} units/month, used "
            f"{budget.used(conn, prov.name):g}" if prov else
            "SERP: no provider configured (set SERPER_API_KEY or DATAFORSEO_LOGIN/PASSWORD; see README)")
    if args.sov:
        rows = serp.share_of_voice(conn, site)
        return _out(args, rows, head + "\n" + text_table(rows, [("domain", "domain"), ("sov_pct", "sov %"),
                                                                ("top3", "top3"), ("top10", "top10"),
                                                                ("is_competitor", "tracked comp")]))
    if args.moves:
        m = serp.movements(conn, site)
        return _out(args, m, head + "\nNew in top 10\n" + text_table(
            m["entrants"][:60], [("keyword", "keyword"), ("country", "cc"), ("domain", "domain"), ("prev_rank", "was"),
                                 ("rank", "now"), ("url", "url")], 60) + "\n\nBig moves\n" + text_table(
            m["moves"][:60], [("keyword", "keyword"), ("country", "cc"), ("domain", "domain"), ("prev_rank", "was"),
                              ("rank", "now")]))
    rows = serp.serp_table(conn, site)
    _out(args, rows, head + "\n" + text_table(
        rows, [("keyword", "keyword"), ("country", "cc"), ("device", "dev"), ("date", "date"), ("rank", "ours"),
               ("change", "chg"), ("competitors", "competitors (domain:rank)"), ("url", "our url")], 60))


def cmd_backlinks(args):
    conn = _conn()
    site = get_site(conn, args.site)
    if args.releases:
        for r in backlinks.releases()[:8]:
            print(r["id"], r["released"])
        return
    if args.run:
        print(json.dumps(jobs.backlinks_run(args.release, site["domain"]), default=str))
    if args.paid:
        print(json.dumps(backlinks.fetch_paid(conn, site, args.paid, settings())))
    if args.gap:
        rows = backlinks.link_gap(conn, site, args.min_competitors, args.limit)
        return _out(args, rows, f"Link gap: domains linking to >= {args.min_competitors} competitors, not to "
                                f"{site['domain']}\n" + text_table(rows, [("refdomain", "referring domain"),
                                                                          ("competitors", "n"), ("hosts", "hosts"),
                                                                          ("links_to", "links to")], 90))
    if args.new or args.lost:
        rows = backlinks.changes(conn, site, args.target, "new" if args.new else "lost", args.limit)
        return _out(args, rows, text_table(rows, [("refdomain", "referring domain"), ("hosts", "hosts")]))
    if args.of:
        rows = backlinks.refdomains_of(conn, args.of, args.limit)
        return _out(args, rows, text_table(rows, [("refdomain", "referring domain"), ("hosts", "hosts")]))
    rows = backlinks.summary(conn, site)
    src = backlinks.sources(conn)
    _out(args, rows, "Backlink sources: " + (", ".join(f"{x['name']} ({x['processed_at'][:10]})" for x in src) or
                                             "none yet (seo-tracker backlinks --run)") + "\n" + text_table(
        rows, [("domain", "domain"), ("refdomains", "ref domains"), ("stored", "stored"), ("new", "new"), ("lost", "lost"),
               ("shared_with_us", "shared w/ us")]) + "\n(new/lost left empty when a list was cut at "
        "CC_MAX_REFDOMAINS_PER_TARGET)")


def cmd_alerts(args):
    conn = _conn()
    site = get_site(conn, args.site)
    since = (date.today() - timedelta(days=args.days)).isoformat()
    rows = [dict(r) for r in conn.execute(
        "SELECT date, kind, subject, detail FROM alerts WHERE site_id=? AND date>=? ORDER BY date DESC, id DESC",
        (site["id"], since))]
    _out(args, rows, text_table(rows, [("date", "date"), ("kind", "kind"), ("subject", "subject"), ("detail", "detail")],
                                100))


def cmd_status(args):
    conn = _conn()
    rows = [dict(r) for r in conn.execute("SELECT job, started_at, finished_at, status, detail FROM job_runs "
                                          "ORDER BY id DESC LIMIT ?", (args.limit,))]
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("gsc_qp", "gsc_q", "gsc_sync_days", "tracked_keywords", "audit_runs", "psi_results",
                        "serp_snapshots", "refdomains")}
    print("rows: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    print("api usage: " + (", ".join(f"{u['provider']} {u['month']} {u['units']:g}" for u in budget.usage(conn)) or "none"))
    print(text_table(rows, [("job", "job"), ("started_at", "started"), ("finished_at", "finished"),
                            ("status", "status"), ("detail", "detail")], 70))


def cmd_serve(args):
    import uvicorn
    uvicorn.run("seo_tracker.web:app", host=args.host, port=args.port, log_level="info", workers=1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="seo-tracker", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def sp(name, fn, help_):
        x = sub.add_parser(name, help=help_)
        x.set_defaults(fn=fn)
        x.add_argument("--site")
        x.add_argument("--json", action="store_true")
        return x

    x = sp("seed", cmd_seed, "load sites/keywords/competitors from a JSON file")
    x.add_argument("--file", required=True)
    sp("sites", cmd_sites, "list sites")
    x = sp("site-add", cmd_site_add, "add or update a site")
    x.add_argument("domain")
    x.add_argument("--gsc-property")
    x.add_argument("--base-url")
    x.add_argument("--sitemap")
    sp("gsc-sites", cmd_gsc_sites, "list Search Console properties the service account can read")
    x = sp("sync", cmd_sync, "import Search Console data (fills gaps over 16 months, refreshes the last days)")
    x.add_argument("--max-days", type=int)
    x = sp("report", cmd_report, "overview + tracked keywords + cannibalization + alerts")
    x.add_argument("--days", type=int, default=28)
    x.add_argument("--country")
    x.add_argument("--limit", type=int, default=15)
    x = sp("keywords", cmd_keywords, "tracked keyword positions (GSC); --add/--remove/--history")
    x.add_argument("--add")
    x.add_argument("--remove")
    x.add_argument("--history")
    x.add_argument("--country")
    x.add_argument("--match", default="exact", choices=["exact", "contains"])
    x.add_argument("--tags")
    x.add_argument("--tag")
    x.add_argument("--window", type=int, default=7)
    x.add_argument("--days", type=int, default=90)
    x.add_argument("--all", action="store_true", help="include keywords without impressions")
    x = sp("cannibal", cmd_cannibal, "queries split across several URLs")
    x.add_argument("--days", type=int, default=28)
    x.add_argument("--country")
    x.add_argument("--min-impressions", type=int, default=20)
    x.add_argument("--limit", type=int, default=30)
    x.add_argument("--query")
    x.add_argument("--detail", action="store_true")
    x.add_argument("--include-brand", action="store_true", help="keep brand queries (excluded by default)")
    x = sp("opps", cmd_opps, "striking-distance queries and pages losing clicks")
    x.add_argument("--days", type=int, default=28)
    x.add_argument("--country")
    x.add_argument("--min-impressions", type=int, default=50)
    x.add_argument("--limit", type=int, default=25)
    x.add_argument("--include-brand", action="store_true")
    x = sp("audit", cmd_audit, "latest site audit summary and diff (--run to crawl now)")
    x.add_argument("--run", action="store_true")
    x.add_argument("--code")
    x.add_argument("--limit", type=int, default=25)
    x = sp("psi", cmd_psi, "PageSpeed / Core Web Vitals (--run to measure now)")
    x.add_argument("--run", action="store_true")
    x.add_argument("--add-url")
    x = sp("competitors", cmd_competitors, "competitor set; --domain X for a domain-level view")
    x.add_argument("--add")
    x.add_argument("--label")
    x.add_argument("--remove")
    x.add_argument("--domain")
    x = sp("serp", cmd_serp, "SERP positions with competitors (needs a provider key)")
    x.add_argument("--run", action="store_true")
    x.add_argument("--limit-run", type=int)
    x.add_argument("--sov", action="store_true", help="share of voice")
    x.add_argument("--moves", action="store_true", help="new entrants and big moves")
    x = sp("backlinks", cmd_backlinks, "referring domains from Common Crawl (+ optional paid APIs)")
    x.add_argument("--run", action="store_true", help="process a Common Crawl release (long job)")
    x.add_argument("--release")
    x.add_argument("--releases", action="store_true")
    x.add_argument("--paid", choices=["dataforseo", "moz"])
    x.add_argument("--gap", action="store_true")
    x.add_argument("--min-competitors", type=int, default=2)
    x.add_argument("--new", action="store_true")
    x.add_argument("--lost", action="store_true")
    x.add_argument("--target")
    x.add_argument("--of")
    x.add_argument("--limit", type=int, default=50)
    x = sp("alerts", cmd_alerts, "recent alerts")
    x.add_argument("--days", type=int, default=14)
    x = sp("status", cmd_status, "job history and table sizes")
    x.add_argument("--limit", type=int, default=15)
    x = sp("serve", cmd_serve, "run the web UI + scheduler")
    x.add_argument("--host", default="0.0.0.0")
    x.add_argument("--port", type=int, default=8000)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        args.fn(args)
    except jobs.JobBusy as e:
        print(str(e), file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
