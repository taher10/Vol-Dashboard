"""
Tests for src/token_age.py.

What has to stay true:

  * The thresholds land where the docstring says. A warning that arrives
    after the token is dead is the failure this module exists to replace.
  * A token it can't read is an error, never "ok". Reporting a healthy
    token when it couldn't find the timestamp would be a silent pass on
    exactly the check meant to be loud.
  * Nothing printed or written to GITHUB_OUTPUT contains token material.
    Workflow logs are public on this repo.
"""

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest

from src import token_age
from src.token_age import (
    CRITICAL_WITHIN,
    TOKEN_LIFETIME,
    WARN_WITHIN,
    TokenAgeError,
    assess,
    created_at_from_b64,
    created_at_from_bytes,
)

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
SECRET_MARKERS = ("REFRESH-SENTINEL-abc123", "ACCESS-SENTINEL-xyz789")


def _token_bytes(created: datetime) -> bytes:
    return json.dumps({
        "creation_timestamp": int(created.timestamp()),
        "token": {
            "refresh_token": SECRET_MARKERS[0],
            "access_token": SECRET_MARKERS[1],
            "expires_at": 0,
        },
    }).encode()


def _created_with(remaining: timedelta) -> datetime:
    return NOW + remaining - TOKEN_LIFETIME


class TestThresholds:
    @pytest.mark.parametrize("remaining, status", [
        (timedelta(days=6), "ok"),
        (WARN_WITHIN + timedelta(minutes=1), "ok"),
        (WARN_WITHIN, "warn"),
        (timedelta(hours=48), "warn"),
        (CRITICAL_WITHIN + timedelta(minutes=1), "warn"),
        (CRITICAL_WITHIN, "critical"),
        (timedelta(hours=1), "critical"),
        (timedelta(seconds=1), "critical"),
        (timedelta(0), "expired"),
        (-timedelta(days=21), "expired"),
    ])
    def test_status(self, remaining, status):
        assert assess(_created_with(remaining), NOW).status == status

    def test_a_fresh_login_is_ok_for_four_days(self):
        """The warning should not start the moment you log in -- a week
        that opens with an alert teaches you to ignore the alert."""
        for days in range(0, 4):
            assert assess(NOW - timedelta(days=days), NOW).status == "ok", days

    def test_expiry_is_seven_days_after_login(self):
        age = assess(NOW, NOW)
        assert age.expires_at == NOW + timedelta(days=7)

    def test_only_critical_and_expired_are_urgent(self):
        assert not assess(_created_with(timedelta(days=5)), NOW).urgent
        assert not assess(_created_with(timedelta(hours=48)), NOW).urgent
        assert assess(_created_with(timedelta(hours=2)), NOW).urgent
        assert assess(_created_with(-timedelta(hours=2)), NOW).urgent

    def test_a_friday_check_catches_a_monday_expiry(self):
        """Schedules here have run 4-8 hours late, and a weekday-only check
        sees nothing between Friday and Monday. 72h of warning means a token
        dying on Monday morning is flagged on Friday."""
        friday_noon = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
        dies_monday_9am = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
        created = dies_monday_9am - TOKEN_LIFETIME
        assert assess(created, friday_noon).status == "warn"


class TestReadingTheToken:
    def test_reads_creation_timestamp(self):
        created = datetime(2026, 12, 10, 8, 30, tzinfo=UTC)
        assert created_at_from_bytes(_token_bytes(created)) == created

    def test_reads_from_base64(self):
        created = datetime(2026, 12, 10, 8, 30, tzinfo=UTC)
        b64 = base64.b64encode(_token_bytes(created)).decode()
        assert created_at_from_b64(b64) == created

    @pytest.mark.parametrize("value", ["", "   ", "not base64!!", base64.b64encode(b"not json").decode()])
    def test_unreadable_secret_raises(self, value):
        with pytest.raises(TokenAgeError):
            created_at_from_b64(value)

    @pytest.mark.parametrize("payload", [
        {"token": {"refresh_token": "x"}},          # legacy format, no metadata
        {"creation_timestamp": None, "token": {}},
        {"creation_timestamp": "yesterday", "token": {}},
        {"creation_timestamp": 0, "token": {}},
        {"creation_timestamp": True, "token": {}},  # bool is an int in Python
        ["not", "a", "dict"],
    ])
    def test_missing_or_bogus_timestamp_raises(self, payload):
        with pytest.raises(TokenAgeError):
            created_at_from_bytes(json.dumps(payload).encode())


class TestCommandLine:
    def _run(self, monkeypatch, tmp_path, b64, capsys):
        monkeypatch.setenv("SCHWAB_TOKEN_B64", b64)
        out = tmp_path / "github_output"
        code = token_age.main(["--b64-env", "SCHWAB_TOKEN_B64", "--github-output", str(out)])
        printed = capsys.readouterr().out
        outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
        return code, printed, outputs

    def test_healthy_token_exits_zero(self, monkeypatch, tmp_path, capsys):
        b64 = base64.b64encode(_token_bytes(datetime.now(UTC) - timedelta(days=1))).decode()
        code, printed, outputs = self._run(monkeypatch, tmp_path, b64, capsys)
        assert code == 0
        assert outputs["status"] == "ok"
        assert "OK" in printed

    def test_warning_exits_zero_but_says_so(self, monkeypatch, tmp_path, capsys):
        b64 = base64.b64encode(_token_bytes(datetime.now(UTC) - timedelta(days=5))).decode()
        code, printed, outputs = self._run(monkeypatch, tmp_path, b64, capsys)
        assert code == 0
        assert outputs["status"] == "warn"
        assert "python -m src.reauth" in outputs["message"]

    def test_expired_token_exits_nonzero(self, monkeypatch, tmp_path, capsys):
        b64 = base64.b64encode(_token_bytes(datetime.now(UTC) - timedelta(days=21))).decode()
        code, printed, outputs = self._run(monkeypatch, tmp_path, b64, capsys)
        assert code == 1
        assert outputs["status"] == "expired"
        assert "EXPIRED" in printed

    def test_unreadable_secret_is_an_error_not_ok(self, monkeypatch, tmp_path, capsys):
        code, printed, outputs = self._run(monkeypatch, tmp_path, "garbage!!", capsys)
        assert code == 1
        assert outputs["status"] == "error"

    def test_nothing_printed_or_written_contains_token_material(self, monkeypatch, tmp_path, capsys):
        for days in (1, 5, 6.5, 30):
            b64 = base64.b64encode(_token_bytes(datetime.now(UTC) - timedelta(days=days))).decode()
            _, printed, outputs = self._run(monkeypatch, tmp_path, b64, capsys)
            blob = printed + json.dumps(outputs)
            for marker in SECRET_MARKERS:
                assert marker not in blob
            assert b64 not in blob
