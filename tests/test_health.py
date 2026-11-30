"""Uptime-monitor probe: GET /health is public, tiny, and uncached."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec


def test_health_ok_without_login():
    rec.app.config.update(TESTING=True)
    c = rec.app.test_client()
    r = c.get("/health")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok"}
    assert r.headers.get("Cache-Control") == "no-store"
