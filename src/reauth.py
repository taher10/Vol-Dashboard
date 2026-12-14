"""
src/reauth.py

The once-a-week button: re-authorise with Schwab and push the new token
straight to the GitHub secret, in one command.

Why this exists
---------------
Schwab's refresh token dies exactly 7 days after the *browser* authorisation
and nothing can extend it. schwab-py's own `easy_client` default says the
same thing in code -- `max_token_age=60*60*24*6.5`, after which it discards
the token and forces a fresh login flow rather than a refresh. The
`creation_timestamp` it stores "does not change when the token is updated"
(schwab/auth.py), which is precisely how a token that is refreshed
successfully every single day still dies on day 7.

src/token_sync.py does something different: it copies whatever token the
runner refreshed back into the secret, because the runner's disk is
ephemeral. It cannot move the 7-day wall, and this project spent a week
treating each scheduled death as a fresh incident because that distinction
wasn't drawn. (It was also believed that skipping the sync would leave CI
on an invalidated token. Collection kept working for days in November with
every sync failing, so that is not what kills the pipeline -- the wall is.)

So the browser step is unavoidable. What was avoidable is everything that
used to surround it: run the flow, find token.json, base64 it, strip the
newline, open the repo settings, paste into SCHWAB_TOKEN_B64 -- six steps
with an ordering trap in the middle. Encoding the secret *before* a later
local run rotates the token leaves the secret holding an already-invalidated
token, which fails identically to an expired one and is indistinguishable
from it in the logs.

This collapses that to: run this, log in, done. The secret is written from
the same bytes that were just created, so the ordering trap cannot happen.

Two flows, picked automatically from the configured callback URL:

  * A loopback callback (127.0.0.1 / localhost) uses client_from_login_flow:
    schwab-py runs a throwaway local HTTPS server, catches the redirect, and
    there is nothing to copy or paste.
  * Anything else -- e.g. the https://oauth.pstmn.io/v1/callback many people
    start with -- must use the manual flow, where Schwab redirects to a page
    whose URL you paste back once.

Changing the Schwab app's callback URL to https://127.0.0.1:8182 upgrades
this to the zero-paste flow with no change here.

Writing the secret goes through the GitHub CLI when `gh` is logged in, and
falls back to SECRETS_PAT only if it isn't. A PAT is a second credential
with its own expiry -- this repo's lapsed on 2026-11-19 -- so `gh auth login`
once is what takes it out of the weekly path.

src/token_age.py warns 72 hours before the token ends. Inside that window
this always does a fresh login rather than re-uploading, so following the
warning is always what clears it.

Usage:
    python -m src.reauth              # re-auth, then update the GitHub secret
    python -m src.reauth --local-only # re-auth only, leave the secret alone
"""

from __future__ import annotations

import argparse
import base64
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

_PROJECT_ROOT = Path(__file__).parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import schwab

from src.auth import SchwabAuth
from src.token_age import TOKEN_LIFETIME, WARN_WITHIN, TokenAgeError, created_at_from_bytes
from src.token_sync import SECRET_NAME, repo_from_git_remote, sync_token_to_secret

# Schwab invalidates the refresh token 7 days after the browser authorisation.
# Reported here so the next re-auth is a calendar entry rather than a surprise.
TOKEN_LIFETIME_DAYS = TOKEN_LIFETIME.days


def _is_loopback(callback_url: str) -> bool:
    """True when schwab-py can catch the redirect itself with a local server."""
    host = (urlparse(callback_url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _token_created_at(token_path: Path) -> datetime | None:
    try:
        return created_at_from_bytes(token_path.read_bytes())
    except (OSError, TokenAgeError):
        return None


def reauth(local_only: bool = False, force: bool = False) -> int:
    """Returns a process exit code: 0 the pipeline is good to go, 1 it isn't."""
    auth = SchwabAuth.from_env()
    token_path = Path(auth.token_path)
    before = _token_created_at(token_path)

    # A still-valid token doesn't need a new browser login -- it needs to
    # reach the secret. That was the actual failure on 2026-09-23: the
    # browser flow was completed at 05:48 UTC and token.json was good for a
    # week, but the upload never happened, so every workflow kept failing on
    # the Sep 10 token while a working one sat on disk. Logging in again to
    # fix an upload problem is wasted effort, so check before asking.
    #
    # But only while the token has more than WARN_WITHIN left -- the same
    # threshold at which src/token_age.py starts telling you to run this
    # command. Below it, re-uploading would just push the same dying token,
    # the alert would fire again tomorrow, and running the command it
    # recommends would never make it stop. Inside the warning window the
    # answer is always a fresh login, which buys a full week.
    if before is not None and not force and not local_only:
        remaining = (before + TOKEN_LIFETIME) - datetime.now(UTC)
        if remaining > WARN_WITHIN:
            print(
                f"Your token is still valid -- created {before:%Y-%m-%d %H:%M UTC}, "
                f"{remaining.days}d {remaining.seconds // 3600}h left.\n"
                "No browser login needed; uploading it to GitHub instead.\n"
                "(Use --force to log in again anyway.)\n"
            )
            return _push_to_secret(token_path, before)

    loopback = _is_loopback(auth.callback_url)
    print(f"Callback: {auth.callback_url}")
    if loopback:
        print("A browser window will open. Log in to Schwab and approve; nothing to paste.\n")
    else:
        print(
            "A browser window will open. Log in to Schwab and approve, then copy the\n"
            "FULL URL of the page you land on and paste it back here when prompted.\n"
        )

    try:
        if loopback:
            client = schwab.auth.client_from_login_flow(
                api_key=auth.api_key,
                app_secret=auth.app_secret,
                callback_url=auth.callback_url,
                token_path=str(token_path),
            )
        else:
            client = schwab.auth.client_from_manual_flow(
                api_key=auth.api_key,
                app_secret=auth.app_secret,
                callback_url=auth.callback_url,
                token_path=str(token_path),
            )
        client.session.timeout = auth.timeout  # plain number -- see src/auth.py
    except Exception as exc:  # noqa: BLE001 -- any failure here is the answer
        print(f"\nERROR: the Schwab login flow did not complete: {type(exc).__name__}: {exc}")
        print("Nothing was changed. The old token is still in place.")
        return 1

    # The flow can appear to succeed without replacing the token -- the exact
    # failure that kept this pipeline down for a week, when an old token.json
    # was re-encoded and re-uploaded. Verify against the file rather than
    # trusting that a client object came back.
    after = _token_created_at(token_path)
    if after is None:
        print(f"\nERROR: no readable token at {token_path} after the flow.")
        return 1
    if before is not None and after <= before:
        print(
            f"\nERROR: {token_path} was not replaced -- creation_timestamp is still "
            f"{after:%Y-%m-%d %H:%M UTC}.\nThe login flow did not complete. The secret "
            "was left alone, because uploading this token would fail exactly as before."
        )
        return 1

    print(f"\nNew token created {after:%Y-%m-%d %H:%M UTC}")

    if local_only:
        print(f"\n--local-only: {SECRET_NAME} was NOT updated, so GitHub Actions still "
              "has the old token and the daily collection will keep failing.")
        return 0

    return _push_to_secret(token_path, after)


def _gh_ready() -> bool:
    """True when the GitHub CLI is installed and logged in on this machine."""
    if not shutil.which("gh"):
        return False
    try:
        return subprocess.run(
            ["gh", "auth", "status"], capture_output=True, text=True, timeout=30,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _push_with_gh(token_b64: str, repo: str) -> tuple[bool, str]:
    """`gh secret set`, with the value on stdin.

    Never on argv: a command line is visible to every process on the
    machine for as long as it runs, and lands in shell history if anyone
    copies it. `gh secret set NAME` with no --body reads the value from
    stdin, which is neither.
    """
    try:
        result = subprocess.run(
            ["gh", "secret", "set", SECRET_NAME, "--repo", repo],
            input=token_b64, capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
    return True, ""


def _push_to_secret(token_path: Path, created_at: datetime) -> int:
    """Upload token_path's current bytes to SCHWAB_TOKEN_B64.

    Always reads the file rather than taking the token in memory, so the
    secret holds exactly what is on disk -- the ordering trap this module's
    docstring describes cannot occur.

    Tries the GitHub CLI first and SECRETS_PAT second. The order is the
    point. A PAT is a second credential with its own expiry date, and on
    2026-11-19 this repo's expired: from then on every attempt to write
    SCHWAB_TOKEN_B64 failed. Pushing through `gh` uses your own GitHub
    login instead, which does not lapse on a schedule, so the weekly
    re-auth stops depending on a credential that can quietly die
    alongside the one it is renewing.
    """
    import os

    expires = created_at + TOKEN_LIFETIME
    repo = os.environ.get("GITHUB_REPOSITORY") or repo_from_git_remote()
    if not repo:
        print(f"ERROR: {SECRET_NAME} was not updated -- can't tell which GitHub repo this is.")
        return 1
    os.environ.setdefault("GITHUB_REPOSITORY", repo)

    pushed_by = None
    gh_error = None
    if _gh_ready():
        token_b64 = base64.b64encode(token_path.read_bytes()).decode("ascii")
        ok, gh_error = _push_with_gh(token_b64, repo)
        if ok:
            pushed_by = "the GitHub CLI"

    if pushed_by is None and os.environ.get("SECRETS_PAT"):
        try:
            if sync_token_to_secret(token_path):
                pushed_by = "SECRETS_PAT"
        except Exception as exc:  # noqa: BLE001
            print(f"SECRETS_PAT could not write {SECRET_NAME}: {type(exc).__name__}: {exc}")
            print("(A 401 means the PAT expired; a 403 means it lost 'Secrets: write'.)\n")

    if pushed_by is None:
        if gh_error:
            print(f"The GitHub CLI could not write {SECRET_NAME}: {gh_error}\n")
        print(
            f"{SECRET_NAME} was NOT updated, so GitHub Actions still has the old token and\n"
            "daily collection will keep failing. This machine's token.json is good; it just\n"
            "has to reach GitHub. Either, once:\n\n"
            "    gh auth login          # then re-run: python -m src.reauth\n\n"
            "or put a PAT with Actions 'Secrets: write' on this repo in .env (gitignored):\n\n"
            "    SECRETS_PAT=github_pat_...\n\n"
            "The CLI is the better choice: a PAT expires on its own schedule, and this\n"
            "repo's did on 2026-11-19."
        )
        return 1

    print(f"{SECRET_NAME} updated via {pushed_by} -- GitHub Actions will use this token.")
    print(f"Valid until {expires:%Y-%m-%d %H:%M UTC}.")
    print(f"\nDone. Next re-auth due by {(expires - WARN_WITHIN):%a %d %b}; "
          "you'll be warned from then on.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Re-authorise with Schwab and update the GitHub secret.")
    parser.add_argument(
        "--local-only", action="store_true",
        help="Refresh token.json but don't touch the GitHub secret.",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Run the browser login even if the current token is still valid.",
    )
    args = parser.parse_args()
    return reauth(local_only=args.local_only, force=args.force)


if __name__ == "__main__":
    sys.exit(main())
