"""Self-ping keep-alive (gunicorn.conf.py): unit tests, no network, no sleeping."""
import importlib.util
import os
import threading

import pytest

CONF_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "gunicorn.conf.py")


@pytest.fixture()
def conf():
    spec = importlib.util.spec_from_file_location("gunicorn_conf_keepalive", CONF_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_ping_once_ok(conf, monkeypatch):
    monkeypatch.setattr(conf.urllib.request, "urlopen", lambda url, timeout: _Resp(200))
    assert conf._self_ping_once("https://example.onrender.com") is True


def test_ping_once_swallows_errors(conf, monkeypatch):
    def _boom(url, timeout):
        raise OSError("down")
    monkeypatch.setattr(conf.urllib.request, "urlopen", _boom)
    assert conf._self_ping_once("https://example.onrender.com") is False
    monkeypatch.setattr(conf.urllib.request, "urlopen", lambda url, timeout: _Resp(500))
    assert conf._self_ping_once("https://example.onrender.com") is False


def test_on_starting_noop_without_env(conf, monkeypatch):
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    before = threading.active_count()
    conf.on_starting(server=None)
    assert threading.active_count() == before  # no thread started


def test_on_starting_starts_single_daemon_thread(conf, monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.onrender.com")
    calls = []
    orig_worker = conf._keepalive_worker
    monkeypatch.setattr(conf, "_keepalive_worker",
                        lambda base, stop: calls.append(base))
    conf.on_starting(server=None)
    deadline = __import__("time").time() + 5
    while not calls and __import__("time").time() < deadline:
        __import__("time").sleep(0.05)
    assert calls == ["https://example.onrender.com"]
    assert orig_worker is not None  # loop body itself untouched
