"""SQLite storage. One file, WAL mode, dimension tables for queries and pages to keep rows small."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites(
  id INTEGER PRIMARY KEY,
  domain TEXT UNIQUE NOT NULL,
  gsc_property TEXT,
  base_url TEXT,
  sitemap_url TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS queries(id INTEGER PRIMARY KEY, text TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS pages(id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL);

-- query x page x country x device x date (page-level aggregation in GSC)
CREATE TABLE IF NOT EXISTS gsc_qp(
  site_id INTEGER NOT NULL, date TEXT NOT NULL, query_id INTEGER NOT NULL, page_id INTEGER NOT NULL,
  country TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL, position REAL NOT NULL,
  PRIMARY KEY(site_id, date, query_id, page_id, country, device)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gsc_qp_query ON gsc_qp(site_id, query_id, date);
CREATE INDEX IF NOT EXISTS gsc_qp_page ON gsc_qp(site_id, page_id, date);

-- query x country x device x date (property-level aggregation: correct totals per query)
CREATE TABLE IF NOT EXISTS gsc_q(
  site_id INTEGER NOT NULL, date TEXT NOT NULL, query_id INTEGER NOT NULL,
  country TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL, position REAL NOT NULL,
  PRIMARY KEY(site_id, date, query_id, country, device)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS gsc_q_query ON gsc_q(site_id, query_id, date);

-- site totals per day (includes anonymised queries that the query dimension drops)
CREATE TABLE IF NOT EXISTS gsc_daily(
  site_id INTEGER NOT NULL, date TEXT NOT NULL, country TEXT NOT NULL, device TEXT NOT NULL,
  clicks INTEGER NOT NULL, impressions INTEGER NOT NULL, position REAL NOT NULL,
  PRIMARY KEY(site_id, date, country, device)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS gsc_sync_days(
  site_id INTEGER NOT NULL, date TEXT NOT NULL, rows_qp INTEGER, rows_q INTEGER, fetched_at TEXT,
  PRIMARY KEY(site_id, date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS tracked_keywords(
  id INTEGER PRIMARY KEY,
  site_id INTEGER NOT NULL,
  keyword TEXT NOT NULL,
  country TEXT NOT NULL DEFAULT 'all',
  match TEXT NOT NULL DEFAULT 'exact',
  tags TEXT DEFAULT '',
  serp INTEGER NOT NULL DEFAULT 1,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(site_id, keyword, country)
);

CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY,
  site_id INTEGER NOT NULL,
  date TEXT NOT NULL,
  kind TEXT NOT NULL,
  subject TEXT NOT NULL,
  detail TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(site_id, date, kind, subject)
);

CREATE TABLE IF NOT EXISTS audit_runs(
  id INTEGER PRIMARY KEY,
  site_id INTEGER NOT NULL,
  started_at TEXT, finished_at TEXT, status TEXT,
  pages INTEGER DEFAULT 0, issues INTEGER DEFAULT 0, summary_json TEXT
);
CREATE TABLE IF NOT EXISTS audit_pages(
  run_id INTEGER NOT NULL, url TEXT NOT NULL, status INTEGER, final_url TEXT, hops INTEGER,
  title TEXT, meta_description TEXT, h1_count INTEGER, canonical TEXT, robots TEXT,
  hreflang_json TEXT, jsonld_count INTEGER, internal_links INTEGER, in_sitemap INTEGER,
  PRIMARY KEY(run_id, url)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS audit_issues(
  run_id INTEGER NOT NULL, url TEXT NOT NULL, code TEXT NOT NULL, severity TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS audit_issues_run ON audit_issues(run_id, code);

CREATE TABLE IF NOT EXISTS psi_urls(site_id INTEGER NOT NULL, url TEXT NOT NULL, UNIQUE(site_id, url));
CREATE TABLE IF NOT EXISTS psi_results(
  id INTEGER PRIMARY KEY, site_id INTEGER NOT NULL, url TEXT NOT NULL, strategy TEXT NOT NULL,
  fetched_at TEXT NOT NULL, score REAL, lcp_ms REAL, cls REAL, fcp_ms REAL, tbt_ms REAL, si_ms REAL,
  field_lcp_ms REAL, field_cls REAL, field_inp_ms REAL, field_category TEXT, error TEXT
);

CREATE TABLE IF NOT EXISTS competitors(
  site_id INTEGER NOT NULL, domain TEXT NOT NULL, label TEXT, UNIQUE(site_id, domain)
);

CREATE TABLE IF NOT EXISTS serp_snapshots(
  id INTEGER PRIMARY KEY, site_id INTEGER NOT NULL, keyword TEXT NOT NULL, country TEXT NOT NULL,
  device TEXT NOT NULL, provider TEXT NOT NULL, engine TEXT NOT NULL, date TEXT NOT NULL,
  fetched_at TEXT NOT NULL, results INTEGER DEFAULT 0, error TEXT
);
CREATE INDEX IF NOT EXISTS serp_snap_kw ON serp_snapshots(site_id, keyword, country, device, date);
CREATE TABLE IF NOT EXISTS serp_results(
  snapshot_id INTEGER NOT NULL, rank INTEGER NOT NULL, url TEXT NOT NULL, domain TEXT NOT NULL, title TEXT,
  PRIMARY KEY(snapshot_id, rank)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS serp_results_domain ON serp_results(domain);

CREATE TABLE IF NOT EXISTS api_usage(
  provider TEXT NOT NULL, month TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0, units REAL NOT NULL DEFAULT 0,
  PRIMARY KEY(provider, month)
) WITHOUT ROWID;

-- referring domains per target domain, one row per (source of data, target, referring domain)
CREATE TABLE IF NOT EXISTS backlink_sources(
  name TEXT PRIMARY KEY, kind TEXT NOT NULL, released TEXT, processed_at TEXT, status TEXT, stats_json TEXT
);
CREATE TABLE IF NOT EXISTS refdomains(
  source TEXT NOT NULL, target TEXT NOT NULL, refdomain TEXT NOT NULL, weight INTEGER DEFAULT 1,
  PRIMARY KEY(source, target, refdomain)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS refdomains_ref ON refdomains(source, refdomain);

CREATE TABLE IF NOT EXISTS job_runs(
  id INTEGER PRIMARY KEY, job TEXT NOT NULL, started_at TEXT, finished_at TEXT, status TEXT, detail TEXT
);
"""

_local = threading.local()


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=60, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA cache_size=-16000")  # ~16 MB page cache, keeps RSS low
    conn.execute("PRAGMA temp_store=FILE")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sites)")}
    if "brand_terms" not in cols:
        conn.execute("ALTER TABLE sites ADD COLUMN brand_terms TEXT DEFAULT ''")
        conn.commit()


def brand_terms(site) -> list[str]:
    """Brand words for a site: the configured list plus the domain label (e.g. 'example' for example.com)."""
    terms = [t.strip().lower() for t in ((site["brand_terms"] if "brand_terms" in site.keys() else "") or "").split(",")]
    label = site["domain"].split(".")[0].lower()
    return sorted({t for t in terms + [label] if t})


def is_brand(query: str, terms: list[str]) -> bool:
    q = query.replace(" ", "")
    return any(t.replace(" ", "") in q for t in terms)


def get_site(conn: sqlite3.Connection, domain: str | None) -> sqlite3.Row:
    if domain:
        row = conn.execute("SELECT * FROM sites WHERE domain=?", (domain,)).fetchone()
        if not row:
            raise SystemExit(f"unknown site: {domain} (add it with `seo-tracker site-add`)")
        return row
    rows = conn.execute("SELECT * FROM sites ORDER BY id").fetchall()
    if len(rows) == 1:
        return rows[0]
    if not rows:
        raise SystemExit("no site configured (add one with `seo-tracker site-add` or `seed`)")
    raise SystemExit("several sites configured, pass --site")


def add_site(conn, domain: str, gsc_property: str | None = None, base_url: str | None = None,
             sitemap_url: str | None = None) -> int:
    base_url = base_url or f"https://{domain}/"
    sitemap_url = sitemap_url or base_url.rstrip("/") + "/sitemap.xml"
    gsc_property = gsc_property or f"sc-domain:{domain}"
    conn.execute(
        "INSERT INTO sites(domain, gsc_property, base_url, sitemap_url) VALUES(?,?,?,?) "
        "ON CONFLICT(domain) DO UPDATE SET gsc_property=excluded.gsc_property, base_url=excluded.base_url, "
        "sitemap_url=excluded.sitemap_url",
        (domain, gsc_property, base_url, sitemap_url),
    )
    conn.commit()
    return conn.execute("SELECT id FROM sites WHERE domain=?", (domain,)).fetchone()[0]


class DimCache:
    """id lookup/insert cache for the queries and pages dimension tables."""

    def __init__(self, conn, table: str, column: str):
        self.conn, self.table, self.column = conn, table, column
        self.cache: dict[str, int] = {}

    def id(self, value: str) -> int:
        v = self.cache.get(value)
        if v is not None:
            return v
        row = self.conn.execute(f"SELECT id FROM {self.table} WHERE {self.column}=?", (value,)).fetchone()
        if row:
            v = row[0]
        else:
            v = self.conn.execute(f"INSERT INTO {self.table}({self.column}) VALUES(?)", (value,)).lastrowid
        if len(self.cache) > 200_000:
            self.cache.clear()
        self.cache[value] = v
        return v


def latest_gsc_date(conn, site_id: int) -> str | None:
    row = conn.execute("SELECT MAX(date) FROM gsc_daily WHERE site_id=?", (site_id,)).fetchone()
    return row[0] if row and row[0] else None
