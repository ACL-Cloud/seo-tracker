import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from seo_tracker.db import add_site, connect  # noqa: E402


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("SEO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SEO_DB_PATH", str(tmp_path / "t.db"))
    c = connect(str(tmp_path / "t.db"))
    yield c
    c.close()


@pytest.fixture
def site(conn):
    sid = add_site(conn, "example.com", sitemap_url="https://example.com/sitemap.xml")
    return conn.execute("SELECT * FROM sites WHERE id=?", (sid,)).fetchone()
