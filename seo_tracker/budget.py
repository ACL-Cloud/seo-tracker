"""Hard monthly cap on paid API usage, per provider (units = the provider's billing unit)."""
from __future__ import annotations

from datetime import date


class BudgetExceeded(RuntimeError):
    pass


def month() -> str:
    return date.today().strftime("%Y-%m")


def used(conn, provider: str, m: str | None = None) -> float:
    r = conn.execute("SELECT units FROM api_usage WHERE provider=? AND month=?", (provider, m or month())).fetchone()
    return float(r[0]) if r else 0.0


def reserve(conn, provider: str, units: float, cap: float) -> None:
    """Record usage before the call; refuse if it would cross the cap. cap <= 0 refuses everything."""
    cur = used(conn, provider)
    if cap <= 0 or cur + units > cap:
        raise BudgetExceeded(f"{provider}: monthly cap {cap:g} units, used {cur:g}, need {units:g}")
    conn.execute(
        "INSERT INTO api_usage(provider, month, calls, units) VALUES(?,?,1,?) "
        "ON CONFLICT(provider, month) DO UPDATE SET calls=calls+1, units=units+excluded.units",
        (provider, month(), units))
    conn.commit()


def usage(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM api_usage ORDER BY month DESC, provider")]
