"""Site audit crawler: sitemap(s) -> fetch each URL (manual redirects) -> on-page checks -> cross-page checks."""
from __future__ import annotations

import gzip
import json
import logging
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from .util import norm_url

log = logging.getLogger(__name__)

TITLE_MAX, TITLE_MIN = 60, 15
DESC_MAX, DESC_MIN = 160, 70
MAX_HOPS = 10

SEVERITY = {
    "status_error": "error", "redirect_loop": "error", "noindex_in_sitemap": "error",
    "broken_internal_link": "error", "canonical_target_broken": "error", "jsonld_invalid": "error",
    "title_missing": "error", "hreflang_target_broken": "error",
    "redirect_in_sitemap": "warning", "redirect_chain": "warning", "title_too_long": "warning",
    "title_duplicate": "warning", "meta_missing": "warning", "meta_duplicate": "warning", "h1_missing": "warning",
    "h1_multiple": "warning", "canonical_missing": "warning", "canonical_not_self": "warning",
    "hreflang_not_reciprocal": "warning", "hreflang_no_self": "notice", "title_too_short": "notice",
    "meta_too_long": "notice", "meta_too_short": "notice", "jsonld_missing": "notice",
    "internal_link_redirect": "notice", "hreflang_target_not_crawled": "notice",
}


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title: str | None = None
        self.meta_description: str | None = None
        self.robots: list[str] = []
        self.canonical: str | None = None
        self.hreflang: list[tuple[str, str]] = []
        self.h1_count = 0
        self.links: list[str] = []
        self.jsonld: list[str] = []
        self._in_title = False
        self._title_buf: list[str] = []
        self._in_ld = False
        self._ld_buf: list[str] = []
        self._in_svg = 0

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "svg":
            self._in_svg += 1
        if tag == "title" and self.title is None and not self._in_svg:
            self._in_title = True
        elif tag == "meta":
            name = a.get("name", "").lower()
            if name == "description" and self.meta_description is None:
                self.meta_description = a.get("content", "").strip()
            elif name in ("robots", "googlebot"):
                self.robots += [x.strip().lower() for x in a.get("content", "").split(",") if x.strip()]
        elif tag == "link":
            rel = {x.lower() for x in a.get("rel", "").split()}
            if "canonical" in rel and self.canonical is None:
                self.canonical = a.get("href", "").strip()
            if "alternate" in rel and a.get("hreflang"):
                self.hreflang.append((a["hreflang"].strip().lower(), a.get("href", "").strip()))
        elif tag == "h1":
            self.h1_count += 1
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"].strip())
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_ld = True
            self._ld_buf = []

    def handle_endtag(self, tag):
        if tag == "svg" and self._in_svg:
            self._in_svg -= 1
        if tag == "title" and self._in_title:
            self._in_title = False
            self.title = " ".join("".join(self._title_buf).split())
        elif tag == "script" and self._in_ld:
            self._in_ld = False
            self.jsonld.append("".join(self._ld_buf))

    def handle_data(self, data):
        if self._in_title:
            self._title_buf.append(data)
        elif self._in_ld:
            self._ld_buf.append(data)


def parse_page(html: str) -> PageParser:
    p = PageParser()
    try:
        p.feed(html)
        p.close()
    except Exception as e:  # malformed html never stops a crawl
        log.debug("parse error: %s", e)
    return p


def parse_sitemap(content: bytes) -> tuple[list[str], list[str]]:
    """Return (page urls, child sitemap urls). Accepts gzip."""
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    root = ET.fromstring(content)
    tag = root.tag.split("}")[-1]
    locs = [el.text.strip() for el in root.iter() if el.tag.split("}")[-1] == "loc" and el.text]
    if tag == "sitemapindex":
        return [], locs
    return locs, []


@dataclass
class PageResult:
    url: str
    status: int = 0
    final_url: str = ""
    hops: int = 0
    chain: list = field(default_factory=list)
    loop: bool = False
    x_robots: str = ""
    title: str | None = None
    meta_description: str | None = None
    h1_count: int = 0
    canonical: str | None = None
    robots: list = field(default_factory=list)
    hreflang: list = field(default_factory=list)
    jsonld_count: int = 0
    jsonld_errors: int = 0
    links: list = field(default_factory=list)
    in_sitemap: bool = True
    error: str = ""


class Crawler:
    def __init__(self, http: httpx.Client, workers: int = 3, max_pages: int = 5000, max_link_checks: int = 3000):
        self.http = http
        self.workers = workers
        self.max_pages = max_pages
        self.max_link_checks = max_link_checks

    def sitemap_urls(self, sitemap_url: str) -> list[str]:
        seen, todo, pages = set(), [sitemap_url], []
        while todo and len(seen) < 200:
            sm = todo.pop()
            if sm in seen:
                continue
            seen.add(sm)
            r = self.http.get(sm, follow_redirects=True)
            if r.status_code != 200:
                log.warning("sitemap %s: HTTP %s", sm, r.status_code)
                continue
            urls, children = parse_sitemap(r.content)
            pages += urls
            todo += children
        out, dedup = [], set()
        for u in pages:
            n = norm_url(u)
            if n not in dedup:
                dedup.add(n)
                out.append(u)
        return out[: self.max_pages]

    def fetch(self, url: str, parse: bool = True) -> PageResult:
        res = PageResult(url=url)
        cur, seen = url, set()
        try:
            for _ in range(MAX_HOPS + 1):
                if cur in seen:
                    res.loop = True
                    break
                seen.add(cur)
                r = self.http.get(cur, follow_redirects=False)
                res.status = r.status_code
                if r.is_redirect and r.headers.get("location"):
                    nxt = urljoin(cur, r.headers["location"])
                    res.chain.append([cur, r.status_code])
                    cur = nxt
                    continue
                res.final_url = cur
                res.x_robots = r.headers.get("x-robots-tag", "").lower()
                ctype = r.headers.get("content-type", "")
                if parse and r.status_code == 200 and "html" in ctype:
                    self._fill(res, r.text, cur)
                break
        except httpx.HTTPError as e:
            res.error = type(e).__name__
            res.status = 0
        res.hops = len(res.chain)
        if not res.final_url:
            res.final_url = cur
        return res

    @staticmethod
    def _fill(res: PageResult, html: str, base: str):
        p = parse_page(html)
        res.title, res.meta_description, res.h1_count = p.title, p.meta_description, p.h1_count
        res.canonical = urljoin(base, p.canonical) if p.canonical else None
        res.robots = p.robots
        res.hreflang = [[lang, urljoin(base, href)] for lang, href in p.hreflang]
        res.jsonld_count = len(p.jsonld)
        for block in p.jsonld:
            try:
                json.loads(block)
            except ValueError:
                res.jsonld_errors += 1
        host = urlsplit(base).hostname
        links = set()
        for href in p.links:
            if href.startswith(("mailto:", "tel:", "javascript:", "#", "data:")):
                continue
            absu = urljoin(base, href)
            s = urlsplit(absu)
            if s.scheme in ("http", "https") and s.hostname == host:
                links.add(norm_url(absu))
        res.links = sorted(links)

    def crawl(self, sitemap_url: str, progress=None) -> tuple[list[PageResult], dict[str, PageResult]]:
        urls = self.sitemap_urls(sitemap_url)
        pages: list[PageResult] = []
        with ThreadPoolExecutor(self.workers) as ex:
            for n, res in enumerate(ex.map(self.fetch, urls), 1):
                pages.append(res)
                if progress and n % 100 == 0:
                    progress(n, len(urls))
        known = {norm_url(p.url) for p in pages} | {norm_url(p.final_url) for p in pages if p.status == 200}
        targets = set()
        for p in pages:
            targets.update(p.links)
            targets.update(norm_url(h) for _, h in p.hreflang)
            if p.canonical:
                targets.add(norm_url(p.canonical))
        extra_urls = sorted(t for t in targets if t not in known)[: self.max_link_checks]
        with ThreadPoolExecutor(self.workers) as ex:
            extra = {u: r for u, r in zip(extra_urls, ex.map(lambda u: self.fetch(u, parse=False), extra_urls))}
        for r in extra.values():
            r.in_sitemap = False
        return pages, extra


def analyze(pages: list[PageResult], extra: dict[str, PageResult]) -> list[dict]:
    """Return issues [{url, code, severity, detail}] for a finished crawl."""
    issues: list[dict] = []

    def add(url, code, detail=""):
        issues.append({"url": url, "code": code, "severity": SEVERITY[code], "detail": detail})

    status_of: dict[str, int] = {}
    redirected: dict[str, str] = {}
    by_url: dict[str, PageResult] = {}
    for p in list(pages) + list(extra.values()):
        n = norm_url(p.url)
        status_of[n] = p.status
        if p.hops:
            redirected[n] = norm_url(p.final_url)
            status_of.setdefault(norm_url(p.final_url), p.status)
        if p.in_sitemap:
            by_url[n] = p
            if p.status == 200:
                by_url.setdefault(norm_url(p.final_url), p)

    def final_status(u: str) -> int | None:
        u = norm_url(u)
        return status_of.get(u)

    titles, descs = defaultdict(list), defaultdict(list)
    for p in pages:
        if p.loop:
            add(p.url, "redirect_loop", " -> ".join(c[0] for c in p.chain))
            continue
        if p.status != 200:
            add(p.url, "status_error", f"HTTP {p.status or p.error}" + (f" after {p.hops} redirect(s)" if p.hops else ""))
            continue
        if p.hops:
            add(p.url, "redirect_in_sitemap", f"-> {p.final_url} ({p.hops} hop)")
            if p.hops >= 2:
                add(p.url, "redirect_chain", " -> ".join(f"{u} [{s}]" for u, s in p.chain) + f" -> {p.final_url}")
        noindex = "noindex" in p.robots or "noindex" in p.x_robots
        if noindex:
            add(p.url, "noindex_in_sitemap", ",".join(p.robots) or p.x_robots)
        if not p.title:
            add(p.url, "title_missing")
        else:
            if len(p.title) > TITLE_MAX:
                add(p.url, "title_too_long", f"{len(p.title)} chars: {p.title}")
            elif len(p.title) < TITLE_MIN:
                add(p.url, "title_too_short", f"{len(p.title)} chars: {p.title}")
            if not noindex:
                titles[p.title].append(p.url)
        if not p.meta_description:
            add(p.url, "meta_missing")
        else:
            if len(p.meta_description) > DESC_MAX:
                add(p.url, "meta_too_long", f"{len(p.meta_description)} chars")
            elif len(p.meta_description) < DESC_MIN:
                add(p.url, "meta_too_short", f"{len(p.meta_description)} chars")
            if not noindex:
                descs[p.meta_description].append(p.url)
        if p.h1_count == 0:
            add(p.url, "h1_missing")
        elif p.h1_count > 1:
            add(p.url, "h1_multiple", f"{p.h1_count} h1")
        if p.jsonld_count == 0:
            add(p.url, "jsonld_missing")
        if p.jsonld_errors:
            add(p.url, "jsonld_invalid", f"{p.jsonld_errors} invalid block(s)")
        me = norm_url(p.final_url)
        if not p.canonical:
            add(p.url, "canonical_missing")
        else:
            c = norm_url(p.canonical)
            if c != me and not noindex:
                add(p.url, "canonical_not_self", f"-> {p.canonical}")
            st = final_status(c)
            if c != me and st is not None and (st >= 400 or st == 0):
                add(p.url, "canonical_target_broken", f"{p.canonical} HTTP {st}")
        # hreflang
        if p.hreflang:
            targets = {norm_url(h) for _, h in p.hreflang}
            if me not in targets:
                add(p.url, "hreflang_no_self")
            for lang, href in p.hreflang:
                t = norm_url(href)
                if t == me:
                    continue
                st = final_status(t)
                if st is not None and (st >= 400 or st == 0):
                    add(p.url, "hreflang_target_broken", f"{lang} -> {href} HTTP {st}")
                    continue
                other = by_url.get(redirected.get(t, t))
                if other is None or other.status != 200:
                    if st is None or t not in by_url:
                        add(p.url, "hreflang_target_not_crawled", f"{lang} -> {href}")
                    continue
                back = {norm_url(h) for _, h in other.hreflang}
                if me not in back:
                    add(p.url, "hreflang_not_reciprocal", f"{lang} -> {href} does not link back")
    for title, urls in titles.items():
        if len(urls) > 1:
            for u in urls:
                add(u, "title_duplicate", f"{len(urls)} pages share: {title}")
    for d, urls in descs.items():
        if len(urls) > 1:
            for u in urls:
                add(u, "meta_duplicate", f"{len(urls)} pages share this description")
    # internal links
    sources: dict[str, list[str]] = defaultdict(list)
    for p in pages:
        for l in p.links:
            sources[l].append(p.url)
    for target, srcs in sources.items():
        st = final_status(target)
        if st is None:
            continue
        if st >= 400 or st == 0:
            add(target, "broken_internal_link", f"HTTP {st}, linked from {len(srcs)} page(s): " + ", ".join(srcs[:5]))
        elif target in redirected:
            add(target, "internal_link_redirect", f"-> {redirected[target]}, linked from {len(srcs)} page(s): "
                + ", ".join(srcs[:3]))
    return issues


def summarize(issues: list[dict]) -> dict:
    by_code: dict[str, int] = defaultdict(int)
    by_sev: dict[str, int] = defaultdict(int)
    for i in issues:
        by_code[i["code"]] += 1
        by_sev[i["severity"]] += 1
    return {"by_code": dict(sorted(by_code.items(), key=lambda kv: -kv[1])), "by_severity": dict(by_sev)}


def diff_issues(prev: list[dict], cur: list[dict]) -> dict:
    pk = {(i["code"], i["url"]) for i in prev}
    ck = {(i["code"], i["url"]) for i in cur}
    new = [i for i in cur if (i["code"], i["url"]) not in pk]
    fixed = [i for i in prev if (i["code"], i["url"]) not in ck]
    return {"new": new, "fixed": fixed}


def run_audit(conn, site, http: httpx.Client | None = None, workers: int = 3, max_pages: int = 5000,
              progress=None) -> int:
    from .config import settings
    own = http is None
    http = http or httpx.Client(timeout=30, headers={"User-Agent": settings().user_agent})
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    run_id = conn.execute("INSERT INTO audit_runs(site_id, started_at, status) VALUES(?,?,?)",
                          (site["id"], started, "running")).lastrowid
    conn.commit()
    try:
        crawler = Crawler(http, workers=workers, max_pages=max_pages)
        pages, extra = crawler.crawl(site["sitemap_url"], progress=progress)
        issues = analyze(pages, extra)
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO audit_pages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(run_id, p.url, p.status, p.final_url, p.hops, p.title, p.meta_description, p.h1_count, p.canonical,
                  ",".join(p.robots) or p.x_robots, json.dumps(p.hreflang), p.jsonld_count, len(p.links),
                  1 if p.in_sitemap else 0) for p in list(pages) + list(extra.values())])
            conn.executemany("INSERT INTO audit_issues VALUES(?,?,?,?,?)",
                             [(run_id, i["url"], i["code"], i["severity"], i["detail"]) for i in issues])
            summ = summarize(issues)
            summ["pages"] = len(pages)
            summ["extra_checked"] = len(extra)
            conn.execute("UPDATE audit_runs SET finished_at=?, status='done', pages=?, issues=?, summary_json=? WHERE id=?",
                         (datetime.now(timezone.utc).isoformat(timespec="seconds"), len(pages), len(issues),
                          json.dumps(summ), run_id))
    except Exception as e:
        conn.execute("UPDATE audit_runs SET status=?, finished_at=? WHERE id=?",
                     (f"failed: {e}"[:300], datetime.now(timezone.utc).isoformat(timespec="seconds"), run_id))
        conn.commit()
        raise
    finally:
        if own:
            http.close()
    return run_id


def load_issues(conn, run_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT url, code, severity, detail FROM audit_issues WHERE run_id=?", (run_id,))]


def latest_runs(conn, site_id: int, n: int = 2) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM audit_runs WHERE site_id=? AND status='done' ORDER BY id DESC LIMIT ?", (site_id, n))]


__all__ = ["Crawler", "analyze", "diff_issues", "parse_page", "parse_sitemap", "run_audit", "summarize",
           "PageResult", "asdict"]
