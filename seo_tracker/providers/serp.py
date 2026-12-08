"""Pluggable SERP providers. Each returns organic results as [{rank, url, title}] for one query.

Only official APIs are used (no scraping of search engine HTML). `units(depth)` is what one query
costs in the provider's own billing unit; the budget guard counts those per calendar month.
"""
from __future__ import annotations

import base64
import logging
import time

import httpx

from ..geo import LOCATION_CODE, a2, lang_for

log = logging.getLogger(__name__)


class ProviderError(RuntimeError):
    pass


class SerpProvider:
    name = "base"
    engine = "google"
    max_depth = 100
    transient = False  # True: keep only the latest snapshot (provider terms forbid storing history)

    def units(self, depth: int) -> float:
        return 1.0

    def fetch(self, keyword: str, country: str, device: str, depth: int) -> list[dict]:
        raise NotImplementedError

    def fetch_many(self, tasks: list[dict]) -> list[tuple[dict, list[dict] | None, str | None]]:
        out = []
        for t in tasks:
            try:
                out.append((t, self.fetch(t["keyword"], t["country"], t["device"], t["depth"]), None))
            except Exception as e:  # one failing query never stops the batch
                out.append((t, None, str(e)[:300]))
        return out


class SerperProvider(SerpProvider):
    """serper.dev Google Search API. POST /search, header X-API-KEY."""
    name, engine = "serper", "google"
    URL = "https://google.serper.dev/search"

    def __init__(self, api_key: str, http: httpx.Client | None = None):
        self.key = api_key
        self.http = http or httpx.Client(timeout=60)

    def units(self, depth: int) -> float:
        # one credit per 10 results requested (serper bills num>10 as several credits)
        return max(1, -(-min(depth, self.max_depth) // 10))

    def fetch(self, keyword, country, device, depth):
        # Google serves 10 results per page since 2025: top-N = ceil(N/10) requests of num=10.
        gl = a2(country) or "us"
        out: list[dict] = []
        for page in range(1, -(-min(depth, self.max_depth) // 10) + 1):
            r = self.http.post(self.URL, headers={"X-API-KEY": self.key, "Content-Type": "application/json"},
                               json={"q": keyword, "gl": gl, "hl": lang_for(gl), "num": 10, "page": page})
            if r.status_code != 200:
                raise ProviderError(f"serper HTTP {r.status_code}: {r.text[:200]}")
            items = r.json().get("organic", [])
            for it in sorted(items, key=lambda i: i.get("position") or 0):
                out.append({"rank": (page - 1) * 10 + int(it.get("position") or len(out) % 10 + 1),
                            "url": it.get("link", ""), "title": it.get("title", "")})
            if len(items) < 10:
                break
        return out[:depth]


class BraveProvider(SerpProvider):
    """Brave Search API: Brave's own index, NOT Google. 20 results per call, offset in pages.

    Brave's standard terms forbid building a database of results: only the latest snapshot per
    keyword is kept (`transient = True`), no history.
    """
    name, engine = "brave", "brave"
    transient = True
    URL = "https://api.search.brave.com/res/v1/web/search"
    max_depth = 200

    def __init__(self, api_key: str, http: httpx.Client | None = None):
        self.key = api_key
        self.http = http or httpx.Client(timeout=60)

    def units(self, depth: int) -> float:
        return max(1, -(-min(depth, self.max_depth) // 20))

    def fetch(self, keyword, country, device, depth):
        gl = a2(country) or "us"
        out: list[dict] = []
        for offset in range(0, 10):
            r = self.http.get(self.URL, headers={"X-Subscription-Token": self.key, "Accept": "application/json"},
                              params={"q": keyword, "country": gl.upper(), "search_lang": lang_for(gl),
                                      "count": 20, "offset": offset, "result_filter": "web"})
            if r.status_code == 429:
                time.sleep(1.5)
                continue
            if r.status_code != 200:
                raise ProviderError(f"brave HTTP {r.status_code}: {r.text[:200]}")
            items = (r.json().get("web") or {}).get("results", [])
            for it in items:
                out.append({"rank": len(out) + 1, "url": it.get("url", ""), "title": it.get("title", "")})
            if len(items) < 20 or len(out) >= depth:
                break
            time.sleep(1.1)  # free plan: 1 query per second
        return out[:depth]


class GoogleCSEProvider(SerpProvider):
    """Google Custom Search JSON API (10 results per call, 100 max). Closed to new customers, shut down on
    2027-01-01; kept for existing keys only. Results of a CSE can differ from google.com."""
    name, engine = "google_cse", "google-cse"
    URL = "https://www.googleapis.com/customsearch/v1"

    def __init__(self, key: str, cx: str, http: httpx.Client | None = None):
        self.key, self.cx = key, cx
        self.http = http or httpx.Client(timeout=60)

    def units(self, depth: int) -> float:
        return max(1, -(-min(depth, 100) // 10))

    def fetch(self, keyword, country, device, depth):
        gl = a2(country) or "us"
        out: list[dict] = []
        for start in range(1, min(depth, 100) + 1, 10):
            r = self.http.get(self.URL, params={"key": self.key, "cx": self.cx, "q": keyword, "gl": gl,
                                                "hl": lang_for(gl), "num": 10, "start": start})
            if r.status_code != 200:
                raise ProviderError(f"google_cse HTTP {r.status_code}: {r.text[:200]}")
            items = r.json().get("items", [])
            for it in items:
                out.append({"rank": len(out) + 1, "url": it.get("link", ""), "title": it.get("title", "")})
            if len(items) < 10:
                break
        return out[:depth]


class DataForSEOProvider(SerpProvider):
    """DataForSEO Google Organic SERP, standard queue (task_post + task_get). Basic auth."""
    name, engine = "dataforseo", "google"
    BASE = "https://api.dataforseo.com/v3/serp/google/organic"
    max_depth = 100

    def __init__(self, login: str, password: str, http: httpx.Client | None = None, poll_seconds: int = 30,
                 timeout_minutes: int = 60):
        token = base64.b64encode(f"{login}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
        self.http = http or httpx.Client(timeout=120)
        self.poll_seconds, self.timeout_minutes = poll_seconds, timeout_minutes

    def units(self, depth: int) -> float:
        # billed per SERP page of 10 results in the standard queue
        return max(1, -(-min(depth, self.max_depth) // 10))

    def _task(self, t: dict) -> dict:
        gl = a2(t["country"]) or "us"
        body = {"keyword": t["keyword"], "language_code": lang_for(gl), "device": t["device"],
                "depth": min(t["depth"], self.max_depth), "tag": t.get("tag", "")}
        if gl in LOCATION_CODE:
            body["location_code"] = LOCATION_CODE[gl]
        else:
            body["location_name"] = gl.upper()
        return body

    @staticmethod
    def parse_items(result: dict) -> list[dict]:
        items = [i for i in (result.get("items") or []) if i.get("type") == "organic"]
        items.sort(key=lambda i: i.get("rank_group") or 0)
        return [{"rank": i.get("rank_group"), "url": i.get("url", ""), "title": i.get("title", "")} for i in items]

    def fetch(self, keyword, country, device, depth):
        r = self.http.post(f"{self.BASE}/live/regular", headers=self.headers,
                           json=[self._task({"keyword": keyword, "country": country, "device": device, "depth": depth})])
        data = r.json()
        task = (data.get("tasks") or [{}])[0]
        if task.get("status_code") != 20000:
            raise ProviderError(f"dataforseo {task.get('status_code')}: {task.get('status_message')}")
        return self.parse_items((task.get("result") or [{}])[0])

    def fetch_many(self, tasks):
        pending: dict[str, dict] = {}
        out = []
        for i in range(0, len(tasks), 100):
            chunk = tasks[i:i + 100]
            for n, t in enumerate(chunk):
                t["tag"] = str(i + n)
            r = self.http.post(f"{self.BASE}/task_post", headers=self.headers, json=[self._task(t) for t in chunk])
            if r.status_code != 200:
                raise ProviderError(f"dataforseo task_post HTTP {r.status_code}")
            for task in r.json().get("tasks", []):
                tag = (task.get("data") or {}).get("tag")
                t = tasks[int(tag)] if tag is not None and tag.isdigit() else None
                if t is None:
                    continue
                if task.get("status_code") == 20100:
                    pending[task["id"]] = t
                else:
                    out.append((t, None, f"{task.get('status_code')}: {task.get('status_message')}"))
        deadline = time.time() + self.timeout_minutes * 60
        while pending and time.time() < deadline:
            time.sleep(self.poll_seconds)
            for tid in list(pending):
                r = self.http.get(f"{self.BASE}/task_get/regular/{tid}", headers=self.headers)
                task = (r.json().get("tasks") or [{}])[0]
                code = task.get("status_code")
                if code == 20000:
                    out.append((pending.pop(tid), self.parse_items((task.get("result") or [{}])[0]), None))
                elif code not in (40601, 40602, 20100):  # task handed / in queue
                    out.append((pending.pop(tid), None, f"{code}: {task.get('status_message')}"))
        for tid, t in pending.items():
            out.append((t, None, "timeout waiting for task"))
        return out


def available_providers(s) -> dict[str, SerpProvider]:
    p: dict[str, SerpProvider] = {}
    if s.serper_api_key:
        p["serper"] = SerperProvider(s.serper_api_key)
    if s.dataforseo_login and s.dataforseo_password:
        p["dataforseo"] = DataForSEOProvider(s.dataforseo_login, s.dataforseo_password)
    if s.brave_api_key:
        p["brave"] = BraveProvider(s.brave_api_key)
    if s.google_cse_key and s.google_cse_cx:
        p["google_cse"] = GoogleCSEProvider(s.google_cse_key, s.google_cse_cx)
    return p


def choose_provider(s) -> SerpProvider | None:
    provs = available_providers(s)
    if s.serp_provider:
        return provs.get(s.serp_provider)
    for name in ("dataforseo", "serper", "google_cse", "brave"):
        if name in provs:
            return provs[name]
    return None
