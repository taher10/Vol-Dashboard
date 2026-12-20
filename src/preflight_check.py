"""
src/preflight_check.py

A cheap mid-session smoke test that the Schwab credentials still work, run
hours before the day's real collection window.

Why this exists
---------------
daily-snapshot.yml runs at 21:30 UTC, after the close. If the token is dead
by then, that day's data is already unrecoverable -- Schwab serves current
chains only, so a missed session is a permanent hole in the history, not
something a rerun can fill. Every failure mode this project has hit (an
expired refresh token, an undecodable SCHWAB_TOKEN_B64, a dependency that
broke the HTTP stack) would have been visible hours earlier from a single
authenticated request.

So this authenticates and pulls one expiry for one symbol during market
hours. If it fails there is time to fix it before the collection window;
if it passes, the evening run is very likely to work.

Why the workflow syncs the token afterwards
-------------------------------------------
Any workflow calling this also runs `python -m src.token_sync`, and keeps
that as a separate visible step so it is hard to drop in a later edit.

The reason given here used to be that Schwab rotates the refresh token on
every use, so authenticating and discarding the result would leave the
secret holding an invalidated token. The evidence since says otherwise:
with every sync failing from 2026-11-19, this check and the evening
collection both kept passing for days on a secret frozen at 11-18. The sync
stays because three days is evidence, not proof -- but it is not what keeps
the pipeline alive, and nothing is: the token ends 7 days after the browser
login regardless. src/token_age.py warns before that; this check confirms
Schwab still accepts the token today.

Deliberately cheap: one expiry, few strikes -- about 1 API call against a
768-call daily budget, versus the ~8.5 minutes a full run costs.

Usage:
    python -m src.preflight_check
    python -m src.preflight_check --symbol AAPL
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta

import schwab

from src.auth import SchwabAuth
from src.data_quality import is_chain_usable, is_regular_market_hours
from src.options_fetcher import OptionsFetcher, expiry_dates_for_pull


def _annotate(level: str, message: str) -> None:
    print(f"::{level}::{message}" if os.environ.get("GITHUB_ACTIONS") == "true" else f"[{level.upper()}] {message}")


def preflight(symbol: str = "AAPL", strike_count: int = 6) -> int:
    """Returns a process exit code: 0 credentials work, 1 they don't."""
    try:
        auth = SchwabAuth.from_env()
        client = auth.get_client()
    except Exception as exc:  # noqa: BLE001 -- any failure here is the answer
        _annotate("error", f"Schwab authentication failed: {type(exc).__name__}: {exc}")
        _annotate(
            "error",
            "The evening collection run will fail unless this is fixed. See "
            ".claude/skills/vol-dashboard-development/references/known-issues.md",
        )
        return 1

    upcoming = expiry_dates_for_pull(date.today(), date.today() + timedelta(days=45))
    if not upcoming:
        _annotate("error", "No upcoming expiries resolved -- expiry date logic returned nothing.")
        return 1

    fetcher = OptionsFetcher(client, symbol=symbol)
    try:
        chain = fetcher._fetch_single_expiry(
            schwab.client.Client.Options.ContractType.CALL, upcoming[0], strike_count
        )
    except Exception as exc:  # noqa: BLE001
        # get_client() above only *parses* token.json -- schwab-py builds the
        # OAuth session lazily and makes no network call, so reaching this
        # block does not mean the credentials were ever accepted. A dead
        # refresh token therefore surfaces here, on the first real request,
        # and the old wording ("authenticated but the chain request failed")
        # sent a past debugging session looking at the chain endpoint when
        # the token was the problem. Name the actual cause instead.
        if "invalid_grant" in str(exc):
            _annotate(
                "error",
                f"Schwab rejected the refresh token on the first API call ({symbol}): invalid_grant. "
                "Schwab ends the token 7 days after the browser login, and nothing extends it. "
                "Run `python -m src.reauth` on a machine with this repo: it logs in and writes "
                "SCHWAB_TOKEN_B64 itself. Re-encoding an OLD token.json by hand produces this "
                "exact error again.",
            )
            return 1
        _annotate("error", f"Chain request failed for {symbol}: {type(exc).__name__}: {exc}")
        return 1

    if chain is None or chain.empty:
        _annotate("error", f"Authenticated but Schwab returned an empty chain for {symbol} {upcoming[0]}.")
        return 1

    # A chain full of -999 sentinels parses fine and isn't empty, so check the
    # quotes are real rather than just counting rows. Outside regular hours
    # that's expected and not a credential problem, which is the one thing
    # this check exists to distinguish -- so don't fail the run for it.
    if not is_chain_usable(chain):
        if is_regular_market_hours():
            _annotate(
                "error",
                f"{symbol} {upcoming[0]}: authenticated, but quotes are unusable during regular "
                "market hours -- Schwab is returning -999 sentinels when it shouldn't be.",
            )
            return 1
        _annotate(
            "warning",
            f"{symbol} {upcoming[0]}: quotes unusable, but it's outside regular market hours -- "
            "expected, and not a credential problem. Credentials verified OK.",
        )
        return 0

    print(f"OK -- authenticated and fetched {len(chain)} usable contracts for {symbol} {upcoming[0]}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="AAPL", help="Symbol to smoke-test with (default: AAPL).")
    parser.add_argument("--strike-count", type=int, default=6, help="Strikes around ATM (default: 6).")
    args = parser.parse_args()
    return preflight(symbol=args.symbol, strike_count=args.strike_count)


if __name__ == "__main__":
    sys.exit(main())
