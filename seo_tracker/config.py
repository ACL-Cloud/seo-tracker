"""Runtime configuration, read from environment variables only."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: os.environ.get("SEO_DB_PATH", "/data/seo.db"))
    data_dir: str = field(default_factory=lambda: os.environ.get("SEO_DATA_DIR", "/data"))
    gsc_json_b64: str = field(default_factory=lambda: os.environ.get("GSC_SERVICE_ACCOUNT_JSON_B64", ""))
    psi_api_key: str = field(default_factory=lambda: os.environ.get("PSI_API_KEY", ""))
    user_agent: str = field(default_factory=lambda: os.environ.get(
        "SEO_USER_AGENT", "Mozilla/5.0 (compatible; seo-tracker/0.1; self-hosted site audit)"))
    alert_webhook_url: str = field(default_factory=lambda: os.environ.get("ALERT_WEBHOOK_URL", ""))
    # SERP providers (all optional)
    serper_api_key: str = field(default_factory=lambda: os.environ.get("SERPER_API_KEY", ""))
    dataforseo_login: str = field(default_factory=lambda: os.environ.get("DATAFORSEO_LOGIN", ""))
    dataforseo_password: str = field(default_factory=lambda: os.environ.get("DATAFORSEO_PASSWORD", ""))
    brave_api_key: str = field(default_factory=lambda: os.environ.get("BRAVE_API_KEY", ""))
    google_cse_key: str = field(default_factory=lambda: os.environ.get("GOOGLE_CSE_KEY", ""))
    google_cse_cx: str = field(default_factory=lambda: os.environ.get("GOOGLE_CSE_CX", ""))
    serp_provider: str = field(default_factory=lambda: os.environ.get("SERP_PROVIDER", ""))
    serp_monthly_cap: int = field(default_factory=lambda: _int("SERP_MONTHLY_CAP", 0))
    serp_depth: int = field(default_factory=lambda: _int("SERP_DEPTH", 100))
    serp_every_days: int = field(default_factory=lambda: _int("SERP_EVERY_DAYS", 2))
    # Backlink providers (optional, paid)
    moz_access_id: str = field(default_factory=lambda: os.environ.get("MOZ_ACCESS_ID", ""))
    moz_secret_key: str = field(default_factory=lambda: os.environ.get("MOZ_SECRET_KEY", ""))
    serp_devices: str = field(default_factory=lambda: os.environ.get("SERP_DEVICES", "desktop"))
    backlinks_monthly_cap: int = field(default_factory=lambda: _int("BACKLINKS_MONTHLY_CAP", 0))
    # Common Crawl
    cc_base_url: str = field(default_factory=lambda: os.environ.get("CC_BASE_URL", "https://data.commoncrawl.org"))


def settings() -> Settings:
    return Settings()
