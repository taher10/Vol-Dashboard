"""
IV Rank's sample size, shown against the weekdays the sample spans.

The Overview card said "n=54" -- true, and read as a full sample, while the
window had spanned 104 weekdays with collection dead for weeks at a time.
What is pinned here is that the denominator counts through the latest
completed session rather than the last observation, so a stale tail shows
up as missing days instead of quietly shrinking the window.
"""

import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.dashboard.data_trust import weekdays_spanned
from src.history_store import HistoryStore

ET = ZoneInfo("America/New_York")


class TestWeekdaysSpanned:
    def test_counts_weekdays_inclusive(self):
        # Mon 2026-12-07 through Fri 2026-12-11, asked on Fri after the close.
        friday_evening = datetime(2026, 12, 11, 17, 0, tzinfo=ET)
        assert weekdays_spanned(date(2026, 12, 7), friday_evening) == 5

    def test_today_counts_only_after_the_close(self):
        monday_noon = datetime(2026, 12, 14, 12, 0, tzinfo=ET)
        monday_evening = datetime(2026, 12, 14, 16, 30, tzinfo=ET)
        assert weekdays_spanned(date(2026, 12, 7), monday_noon) == 5
        assert weekdays_spanned(date(2026, 12, 7), monday_evening) == 6

    def test_weekends_are_not_counted(self):
        sunday = datetime(2026, 12, 13, 12, 0, tzinfo=ET)
        assert weekdays_spanned(date(2026, 12, 11), sunday) == 1

    def test_the_real_archive(self):
        """The figure quoted in the card's comment: 2026-07-22 to Monday
        2026-12-14 after the close is 104 weekdays (101 sessions plus Labor
        Day, Thanksgiving and 12-14 itself)."""
        assert weekdays_spanned(date(2026, 7, 22), datetime(2026, 12, 14, 17, 0, tzinfo=ET)) == 104

    def test_a_start_after_the_latest_session_is_zero(self):
        assert weekdays_spanned(date(2026, 12, 20), datetime(2026, 12, 14, 17, 0, tzinfo=ET)) == 0


def _seed(store: HistoryStore, symbol: str, days: list[date]) -> None:
    with sqlite3.connect(store.db_path) as conn:
        conn.executemany(
            "INSERT INTO metric_history (symbol, snapshot_date, expiration, dte, atm_iv) VALUES (?, ?, ?, ?, ?)",
            [(symbol, d.isoformat(), (d + timedelta(days=30)).isoformat(), 30, 20.0 + i) for i, d in enumerate(days)],
        )


@pytest.fixture
def store(tmp_path):
    return HistoryStore(tmp_path / "history.db")


class TestIvRankReportsWhereItsSampleStarts:
    def test_first_observation_is_the_oldest_date(self, store):
        today = date.today()
        days = [today - timedelta(days=n) for n in (40, 20, 10, 3)]
        _seed(store, "SPX", days)
        result = store.iv_rank("SPX")
        assert result["n_observations"] == 4
        assert result["first_observation"] == min(days).isoformat()

    def test_dates_outside_the_lookback_are_not_the_start(self, store):
        today = date.today()
        _seed(store, "SPX", [today - timedelta(days=400), today - timedelta(days=30), today - timedelta(days=2)])
        assert store.iv_rank("SPX")["first_observation"] == (today - timedelta(days=30)).isoformat()


class TestEndpoint:
    def test_iv_rank_carries_weekdays_spanned(self, store, monkeypatch):
        from fastapi.testclient import TestClient

        from src.api import routes
        from src.api.main import app

        today = date.today()
        start = today - timedelta(days=60)
        _seed(store, "SPX", [start, today - timedelta(days=30), today - timedelta(days=5)])
        monkeypatch.setattr(routes, "_history_store", store)

        body = TestClient(app).get("/api/history/SPX/iv-rank").json()
        assert body["n_observations"] == 3
        assert body["first_observation"] == start.isoformat()
        assert body["weekdays_spanned"] == weekdays_spanned(start)
        assert body["weekdays_spanned"] > body["n_observations"]

    def test_no_history_is_still_null(self, store, monkeypatch):
        from fastapi.testclient import TestClient

        from src.api import routes
        from src.api.main import app

        monkeypatch.setattr(routes, "_history_store", store)
        assert TestClient(app).get("/api/history/SPX/iv-rank").json() is None
