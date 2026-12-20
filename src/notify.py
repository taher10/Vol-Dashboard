"""
src/notify.py

Optional webhook notification helper for pipeline problems (auth failures,
per-symbol errors, a Schwab token about to expire).

NOTIFY_WEBHOOK_URL may point at any of:

  * an ntfy topic (https://ntfy.sh/<topic>, or a self-hosted ntfy) -- the
    message arrives as a push notification from the ntfy phone app. ntfy
    takes a plain-text body with the title and priority in headers, so it
    gets its own request shape.
  * a Discord webhook -- reads the "content" key.
  * a Slack incoming webhook -- reads the "text" key.

Discord and Slack both get one JSON payload carrying both keys; each ignores
the one it doesn't recognise, so the secret works without saying which
service it is.

No-op if NOTIFY_WEBHOOK_URL isn't set, so this is always safe to call --
locally, in tests, or from any environment that hasn't configured it. It
was never configured for this repo's first five months, which is why every
webhook-based alert here was silent: see daily-snapshot.yml's issue step.

Usage:
    from src.notify import notify
    notify("SPX: failed -- invalid_grant", title="Vol Dashboard", urgent=True)

    python -m src.notify --title "Vol Dashboard" --urgent "message"
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("notify")


def _is_ntfy(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "ntfy.sh" or host.startswith("ntfy.")


def _request(url: str, message: str, title: str | None, urgent: bool) -> dict:
    """The httpx.post keyword arguments for this kind of webhook."""
    if _is_ntfy(url):
        headers = {"Priority": "urgent" if urgent else "default"}
        if title:
            # HTTP header values must be latin-1; drop anything that isn't
            # rather than fail to send the alert over a title.
            headers["Title"] = title.encode("latin-1", "ignore").decode("latin-1")
        return {"content": message.encode("utf-8"), "headers": headers}
    text = f"{title}: {message}" if title else message
    return {"json": {"text": text, "content": text}}


def notify(message: str, *, title: str | None = None, urgent: bool = False) -> bool:
    """POST `message` to NOTIFY_WEBHOOK_URL if configured. Returns True if it was sent."""
    url = os.environ.get("NOTIFY_WEBHOOK_URL")
    if not url:
        return False
    try:
        resp = httpx.post(url, timeout=15.0, **_request(url, message, title, urgent))
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.warning("Failed to send notification: %s", exc)
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Send a notification to NOTIFY_WEBHOOK_URL.")
    parser.add_argument("message")
    parser.add_argument("--title")
    parser.add_argument("--urgent", action="store_true")
    args = parser.parse_args(argv)
    if not os.environ.get("NOTIFY_WEBHOOK_URL"):
        print("NOTIFY_WEBHOOK_URL is not set -- nothing sent.")
        return 0
    sent = notify(args.message, title=args.title, urgent=args.urgent)
    print("sent" if sent else "FAILED to send")
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
