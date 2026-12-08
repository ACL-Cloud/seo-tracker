"""Small helpers shared by the modules: normalisation, CTR curve, text tables, dates."""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from urllib.parse import urlsplit, urlunsplit

# Average organic CTR by position (rounded blend of public CTR studies, desktop+mobile).
_CTR_CURVE = {1: 0.28, 2: 0.157, 3: 0.11, 4: 0.08, 5: 0.072, 6: 0.051, 7: 0.04, 8: 0.032, 9: 0.028, 10: 0.025}


def expected_ctr(position: float) -> float:
    if position <= 0:
        return 0.0
    p = max(1, round(position))
    if p in _CTR_CURVE:
        return _CTR_CURVE[p]
    if p <= 20:
        return 0.01
    return 0.003


def norm_query(text: str) -> str:
    return " ".join((text or "").lower().split())


def strip_fragment(url: str) -> str:
    return url.split("#", 1)[0]


def norm_url(url: str) -> str:
    """Lower-case scheme/host, drop fragment and default ports; keep path and query exactly."""
    url = strip_fragment(url.strip())
    try:
        s = urlsplit(url)
    except ValueError:
        return url
    host = (s.hostname or "").lower()
    if s.port and not ((s.scheme == "http" and s.port == 80) or (s.scheme == "https" and s.port == 443)):
        host = f"{host}:{s.port}"
    return urlunsplit((s.scheme.lower(), host, s.path or "/", s.query, ""))


def registrable_domain(host: str) -> str:
    """Cheap eTLD+1: good enough for competitor grouping (handles co.uk-like suffixes)."""
    host = (host or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    two = ".".join(parts[-2:])
    if parts[-2] in {"co", "com", "net", "org", "gov", "ac", "edu"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return two


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def days_ago(n: int, ref: date | None = None) -> date:
    return (ref or date.today()) - timedelta(days=n)


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def fmt_pos(p) -> str:
    return "-" if p is None else f"{p:.1f}"


def fmt_delta(d, invert: bool = False) -> str:
    """For positions a negative delta is an improvement; show arrows that read naturally."""
    if d is None:
        return "-"
    if abs(d) < 0.05:
        return "="
    better = d < 0 if not invert else d > 0
    return f"{'+' if better else '-'}{abs(d):.1f}"


def text_table(rows: list[dict], cols: list[tuple[str, str]], max_width: int = 60) -> str:
    """Render rows as a compact fixed-width table. cols = [(key, header)]."""
    if not rows:
        return "(no rows)"
    cells = [[str(h) for _, h in cols]]
    for r in rows:
        line = []
        for k, _ in cols:
            v = r.get(k)
            if isinstance(v, float):
                v = f"{v:.1f}" if abs(v) >= 1 or v == 0 else f"{v:.3f}"
            s = "" if v is None else str(v)
            if len(s) > max_width:
                s = s[: max_width - 1] + "~"
            line.append(s)
        cells.append(line)
    widths = [max(len(c[i]) for c in cells) for i in range(len(cols))]
    out = []
    for n, c in enumerate(cells):
        out.append("  ".join(v.ljust(widths[i]) for i, v in enumerate(c)).rstrip())
        if n == 0:
            out.append("  ".join("-" * w for w in widths))
    return "\n".join(out)


def to_csv(rows: list[dict], cols: list[str] | None = None) -> str:
    buf = io.StringIO()
    if not rows:
        return ""
    cols = cols or list(rows[0].keys())
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()
