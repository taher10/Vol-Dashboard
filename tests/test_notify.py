"""
Tests for src/notify.py.

httpx.post is replaced in every test, so nothing is ever sent. What is
pinned is the request each kind of webhook receives -- an alert in a shape
the service silently drops is the same as no alert, and this repo has
already lived through five months of alerts that went nowhere.
"""

import pytest

from src import notify as notify_module
from src.notify import _is_ntfy, notify


class _Resp:
    def raise_for_status(self):
        return None


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return _Resp()

    monkeypatch.setattr(notify_module.httpx, "post", fake_post)
    return calls


class TestRouting:
    @pytest.mark.parametrize("url", [
        "https://ntfy.sh/vol-dashboard-x7",
        "https://NTFY.SH/topic",
        "https://ntfy.example.com/topic",
    ])
    def test_ntfy_hosts(self, url):
        assert _is_ntfy(url)

    @pytest.mark.parametrize("url", [
        "https://discord.com/api/webhooks/1/abc",
        "https://hooks.slack.com/services/T/B/x",
        "https://example.com/ntfy.sh",          # path, not host
        "https://notntfy.sh/topic",
    ])
    def test_everything_else(self, url):
        assert not _is_ntfy(url)


class TestPayloads:
    def test_unset_webhook_sends_nothing(self, monkeypatch, sent):
        monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
        assert notify("hello") is False
        assert sent == []

    def test_ntfy_gets_plain_text_with_headers(self, monkeypatch, sent):
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://ntfy.sh/topic")
        assert notify("token expires in 2d", title="Vol Dashboard", urgent=True)
        (url, kwargs), = sent
        assert kwargs["content"] == b"token expires in 2d"
        assert kwargs["headers"]["Title"] == "Vol Dashboard"
        assert kwargs["headers"]["Priority"] == "urgent"
        assert "json" not in kwargs

    def test_ntfy_non_urgent_is_default_priority(self, monkeypatch, sent):
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://ntfy.sh/topic")
        notify("fyi")
        assert sent[0][1]["headers"]["Priority"] == "default"
        assert "Title" not in sent[0][1]["headers"]

    def test_ntfy_title_that_isnt_latin1_still_sends(self, monkeypatch, sent):
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://ntfy.sh/topic")
        assert notify("body", title="Vol — Dashboard ⚠")
        sent[0][1]["headers"]["Title"].encode("latin-1")  # must not raise

    def test_discord_and_slack_get_both_keys(self, monkeypatch, sent):
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
        notify("collection failed", title="Vol Dashboard")
        payload = sent[0][1]["json"]
        assert payload["content"] == payload["text"] == "Vol Dashboard: collection failed"

    def test_existing_callers_still_work(self, monkeypatch, sent):
        """notify(message) with no keywords is how daily_snapshot calls it."""
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/x")
        assert notify("SPX: failed")
        assert sent[0][1]["json"] == {"text": "SPX: failed", "content": "SPX: failed"}

    def test_a_failing_webhook_reports_false_not_raise(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("connection refused")
        monkeypatch.setattr(notify_module.httpx, "post", boom)
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://ntfy.sh/topic")
        assert notify("x") is False


class TestCommandLine:
    def test_unset_webhook_is_not_a_failure(self, monkeypatch, sent, capsys):
        monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)
        assert notify_module.main(["hello"]) == 0
        assert "not set" in capsys.readouterr().out
        assert sent == []

    def test_sends_with_flags(self, monkeypatch, sent):
        monkeypatch.setenv("NOTIFY_WEBHOOK_URL", "https://ntfy.sh/topic")
        assert notify_module.main(["--title", "T", "--urgent", "msg"]) == 0
        assert sent[0][1]["headers"] == {"Priority": "urgent", "Title": "T"}
