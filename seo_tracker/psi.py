"""PageSpeed Insights (Lighthouse lab data + CrUX field data) for a list of URLs."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

import httpx

log = logging.getLogger(__name__)
API = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"


def parse_psi(data: dict) -> dict:
    lh = data.get("lighthouseResult", {}) or {}
    audits = lh.get("audits", {}) or {}
    perf = (lh.get("categories", {}) or {}).get("performance", {}) or {}

    def num(key):
        v = (audits.get(key) or {}).get("numericValue")
        return float(v) if v is not None else None

    field = (data.get("loadingExperience") or {}).get("metrics") or {}

    def fp(key, scale=1.0):
        v = (field.get(key) or {}).get("percentile")
        return float(v) / scale if v is not None else None

    score = perf.get("score")
    return {
        "score": round(score * 100, 1) if score is not None else None,
        "lcp_ms": num("largest-contentful-paint"), "cls": num("cumulative-layout-shift"),
        "fcp_ms": num("first-contentful-paint"), "tbt_ms": num("total-blocking-time"), "si_ms": num("speed-index"),
        "field_lcp_ms": fp("LARGEST_CONTENTFUL_PAINT_MS"), "field_cls": fp("CUMULATIVE_LAYOUT_SHIFT_SCORE", 100.0),
        "field_inp_ms": fp("INTERACTION_TO_NEXT_PAINT"),
        "field_category": (data.get("loadingExperience") or {}).get("overall_category"),
    }


def run_psi(conn, site, api_key: str = "", http: httpx.Client | None = None, strategies=("mobile", "desktop"),
            pause: float = 20.0, progress=None, account=None) -> int:
    """api_key, or a service account (OAuth scope `openid`, quota of the account's project), or keyless.

    Keyless calls share a global daily quota that is usually exhausted: prefer one of the other two.
    """
    http = http or httpx.Client(timeout=180)
    authed = bool(api_key or account)
    urls = [r[0] for r in conn.execute("SELECT url FROM psi_urls WHERE site_id=? ORDER BY url", (site["id"],))]
    n = 0
    for url in urls:
        for strat in strategies:
            params = {"url": url, "strategy": strat, "category": "performance"}
            if api_key:
                params["key"] = api_key
            row, err = {}, None
            for attempt in range(3):
                headers = {"Authorization": f"Bearer {account.token()}"} if account and not api_key else {}
                try:
                    r = http.get(API, params=params, headers=headers)
                except httpx.HTTPError as e:
                    err = type(e).__name__
                    time.sleep(pause)
                    continue
                if r.status_code == 200:
                    row, err = parse_psi(r.json()), None
                    break
                err = f"HTTP {r.status_code}"
                if r.status_code in (429, 500, 503):
                    if not authed and "per day" in r.text:
                        break  # shared keyless daily quota: retrying today is useless
                    time.sleep(pause * (attempt + 2))
                    continue
                break
            conn.execute(
                "INSERT INTO psi_results(site_id,url,strategy,fetched_at,score,lcp_ms,cls,fcp_ms,tbt_ms,si_ms,"
                "field_lcp_ms,field_cls,field_inp_ms,field_category,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (site["id"], url, strat, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 row.get("score"), row.get("lcp_ms"), row.get("cls"), row.get("fcp_ms"), row.get("tbt_ms"),
                 row.get("si_ms"), row.get("field_lcp_ms"), row.get("field_cls"), row.get("field_inp_ms"),
                 row.get("field_category"), err))
            conn.commit()
            n += 1
            if progress:
                progress(url, strat, row.get("score"), err)
            time.sleep(2 if authed else pause)
    return n


def latest_psi(conn, site_id: int) -> list[dict]:
    rows = conn.execute(
        """SELECT r.* FROM psi_results r JOIN (
             SELECT url, strategy, MAX(id) id FROM psi_results WHERE site_id=? AND error IS NULL GROUP BY url, strategy
           ) m ON m.id=r.id ORDER BY r.url, r.strategy""", (site_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        prev = conn.execute(
            "SELECT score FROM psi_results WHERE site_id=? AND url=? AND strategy=? AND error IS NULL AND id<? "
            "ORDER BY id DESC LIMIT 1", (site_id, r["url"], r["strategy"], r["id"])).fetchone()
        d["prev_score"] = prev[0] if prev else None
        out.append(d)
    return out
