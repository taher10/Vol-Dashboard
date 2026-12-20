"""
src/token_age.py

How long the Schwab token in SCHWAB_TOKEN_B64 has left -- read from the
token itself, with no call to Schwab.

Why this exists
---------------
Schwab's refresh token dies 7 days after the *browser* login, and nothing
extends it. schwab-py stores that moment as `creation_timestamp` and its own
docstring says it "does not change when the token is updated", so a token
that is refreshed successfully every day still dies on day 7. Its
`easy_client` gives up at 6.5 days for the same reason.

Every other check in this repo finds out on the day the token is already
dead: preflight_check makes a real request, and a real request only fails
once Schwab has expired the grant. By then that day's session is usually
lost -- and the cron schedules have been observed running 4-8 hours late, so
"preflight at 15:00 UTC" in practice fired after the close.

The expiry, though, is known to the second from the day of the login. So
this reads it and warns while there is still time to act:

    remaining > 72h            ok        nothing to do
    24h < remaining <= 72h     warn      re-auth this week; 72h covers a weekend
    0  < remaining <= 24h      critical  re-auth today, or tonight's run is lost
    remaining <= 0             expired   collection is already failing

Nothing here makes a network call, and nothing prints any part of the token:
only the creation time is ever read out of it.

Usage:
    python -m src.token_age --file token.json
    python -m src.token_age --b64-env SCHWAB_TOKEN_B64 --github-output "$GITHUB_OUTPUT"

Exit code is 0 for ok and warn, 1 for critical, expired, or an unreadable
token -- so a workflow run goes red only when action is due within a day.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

TOKEN_LIFETIME = timedelta(days=7)
WARN_WITHIN = timedelta(hours=72)
CRITICAL_WITHIN = timedelta(hours=24)

REAUTH_COMMAND = "python -m src.reauth"


class TokenAgeError(ValueError):
    """The token could not be read well enough to know when it expires."""


@dataclass(frozen=True)
class TokenAge:
    created_at: datetime
    expires_at: datetime
    remaining: timedelta
    status: str  # "ok" | "warn" | "critical" | "expired"

    @property
    def urgent(self) -> bool:
        return self.status in {"critical", "expired"}


def created_at_from_bytes(raw: bytes) -> datetime:
    """The token's original login time, from token.json's bytes."""
    try:
        token = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TokenAgeError(f"token is {len(raw)} bytes that aren't valid JSON") from exc
    stamp = token.get("creation_timestamp") if isinstance(token, dict) else None
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or stamp <= 0:
        raise TokenAgeError(
            "token has no usable creation_timestamp -- it predates schwab-py's "
            "metadata format, or is not a schwab-py token at all"
        )
    return datetime.fromtimestamp(stamp, UTC)


def created_at_from_b64(value: str) -> datetime:
    """The token's original login time, from SCHWAB_TOKEN_B64's value."""
    if not value or not value.strip():
        raise TokenAgeError("SCHWAB_TOKEN_B64 is empty")
    try:
        raw = base64.b64decode(value, validate=True)
    except binascii.Error as exc:
        raise TokenAgeError("SCHWAB_TOKEN_B64 is not valid base64") from exc
    return created_at_from_bytes(raw)


def assess(created_at: datetime, now: datetime | None = None) -> TokenAge:
    now = now or datetime.now(UTC)
    expires_at = created_at + TOKEN_LIFETIME
    remaining = expires_at - now
    if remaining <= timedelta(0):
        status = "expired"
    elif remaining <= CRITICAL_WITHIN:
        status = "critical"
    elif remaining <= WARN_WITHIN:
        status = "warn"
    else:
        status = "ok"
    return TokenAge(created_at, expires_at, remaining, status)


def _span(delta: timedelta) -> str:
    seconds = int(abs(delta).total_seconds())
    days, rest = divmod(seconds, 86400)
    hours = rest // 3600
    return f"{days}d {hours}h" if days else f"{hours}h"


def describe(age: TokenAge) -> str:
    """One line a person can act on from a phone notification."""
    expiry = f"{age.expires_at:%a %d %b %H:%M} UTC"
    if age.status == "expired":
        return (
            f"Schwab token EXPIRED {_span(age.remaining)} ago ({expiry}). Daily collection is "
            f"failing and every missed session is permanent. Run `{REAUTH_COMMAND}` now."
        )
    if age.status == "critical":
        return (
            f"Schwab token expires in {_span(age.remaining)} ({expiry}). Run `{REAUTH_COMMAND}` "
            "today, or the next collection run fails."
        )
    if age.status == "warn":
        return (
            f"Schwab token expires in {_span(age.remaining)} ({expiry}). "
            f"Run `{REAUTH_COMMAND}` before then."
        )
    return f"Schwab token OK: expires in {_span(age.remaining)} ({expiry})."


def _write_github_output(path: str, **values: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            # Values here are single lines we built ourselves, never token
            # content, so the simple key=value form is safe.
            fh.write(f"{key}={value.replace(chr(10), ' ')}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report how long the Schwab token has left.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="Path to a token.json.")
    source.add_argument("--b64-env", metavar="NAME", help="Env var holding base64 token.json.")
    parser.add_argument("--github-output", metavar="PATH", help="Append status/message/expires_at here.")
    args = parser.parse_args(argv)

    try:
        if args.file:
            created = created_at_from_bytes(args.file.read_bytes())
        else:
            created = created_at_from_b64(os.environ.get(args.b64_env, ""))
    except (TokenAgeError, OSError) as exc:
        message = (
            f"Cannot tell when the Schwab token expires: {exc}. Collection will fail too. "
            f"Run `{REAUTH_COMMAND}`."
        )
        print(message)
        if args.github_output:
            _write_github_output(args.github_output, status="error", message=message, expires_at="")
        return 1

    age = assess(created)
    message = describe(age)
    print(message)
    if args.github_output:
        _write_github_output(
            args.github_output,
            status=age.status,
            message=message,
            expires_at=age.expires_at.isoformat(timespec="minutes"),
        )
    return 1 if age.urgent else 0


if __name__ == "__main__":
    sys.exit(main())
