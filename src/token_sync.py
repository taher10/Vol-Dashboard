"""
src/token_sync.py

Persists the local token.json back to the SCHWAB_TOKEN_B64 GitHub Actions
secret after every scheduled run, so the *next* run starts from a live
refresh token instead of the one frozen in the secret whenever it was first
created.

Why this exists -- and what it does NOT do
------------------------------------------
The runner's disk is ephemeral, so whatever token.json schwab-py refreshes
during a run is discarded when the job ends. This writes it back to
SCHWAB_TOKEN_B64 so the next run starts from the newest copy.

It does NOT keep the token alive. This docstring used to say it would --
that Schwab "rotates" the refresh token on every use and that a daily push
keeps it from ever going stale. That was inference, and it was wrong.
Schwab ends the token 7 days after the *browser login*: schwab-py records
that moment as `creation_timestamp`, documents that it "does not change when
the token is updated", and its own easy_client gives up at 6.5 days. No
amount of refreshing or syncing moves it. The weekly login is unavoidable;
`python -m src.reauth` is the one command for it, and `token-age.yml` warns
72 hours before it is due.

Nor does skipping this sync appear to break CI within the week. SECRETS_PAT
expired on 2026-11-19 and every sync failed from then on, yet collection
kept succeeding on 11-19, 11-20 and 11-21 from a secret frozen at its 11-18
contents. So Schwab did not invalidate a used refresh token over at least
those three days. The step stays in place because that is three days of
evidence, not a proof -- but its failure is not, by itself, why a run dies.

GitHub secrets are write-only (there is no "read the current value" API),
so this always re-encrypts and PUTs the current on-disk token rather than
diffing against what's already stored -- an unconditional PUT of unchanged
content is a harmless no-op.

Requires a GitHub PAT with permission to manage this repo's Actions secrets
(classic PAT: 'repo' scope; fine-grained PAT: 'Secrets' repository
permission set to Read and write) stored as the SECRETS_PAT repo secret --
the default GITHUB_TOKEN cannot manage Actions secrets.

Outside CI (no GITHUB_ACTIONS env var) this stays a harmless no-op when
SECRETS_PAT/GITHUB_REPOSITORY aren't set, so it's safe to call locally.
*Inside* CI the same situation is fatal instead -- see
TokenSyncMisconfiguredError for why a quiet skip there proved actively
harmful. It also refuses to push a token file that isn't valid JSON, so a
failed auth can't corrupt a recoverable secret into an unrecoverable one.

Usage:
    python -m src.token_sync
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

_PROJECT_ROOT = Path(__file__).parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import httpx
from dotenv import load_dotenv
from nacl import encoding, public

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("token_sync")

SECRET_NAME = "SCHWAB_TOKEN_B64"
API_BASE = "https://api.github.com"


def repo_from_git_remote() -> str | None:
    """Derive "owner/repo" from origin.

    GITHUB_REPOSITORY is set automatically inside Actions and nowhere else,
    so without this a local run has to be told which repo it is talking to --
    which is how `python -m src.token_sync` came to report "not configured"
    on a machine that was perfectly well configured.
    """
    try:
        url = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=_PROJECT_ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    url = url.removesuffix(".git")
    if url.startswith("git@"):  # git@github.com:owner/repo
        url = url.partition(":")[2]
    else:  # https://github.com/owner/repo
        url = urlparse(url).path.lstrip("/")
    return url if url.count("/") == 1 else None


class TokenSyncMisconfiguredError(Exception):
    """Raised when this is running in CI but can't do its job -- either
    SECRETS_PAT isn't configured, or the on-disk token is unusable.

    Deliberately fatal rather than a warning: a step that reports success
    while doing nothing hides a broken credential until something else
    trips over it.

    This docstring once blamed exactly that silent no-op for the refresh
    token expiring five separate times. It wasn't the cause: Schwab ends the
    token 7 days after the browser login no matter what this step does (see
    the module docstring). The pipeline died about a week after each login
    because that is the token's lifetime, not because a sync was skipped."""


def _encrypt_secret(public_key_b64: str, secret_value: str) -> str:
    """Encrypt secret_value per GitHub's 'update a repo secret' API (libsodium sealed box)."""
    public_key = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(public_key)
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def sync_token_to_secret(token_path: Path | None = None) -> bool:
    """
    Push the current on-disk token.json to the SCHWAB_TOKEN_B64 GitHub secret.

    Returns True if the secret was updated, False if skipped (no PAT
    configured, not running against a GitHub repo, or no token file to sync).
    """
    # load_dotenv() never overrides variables already set, so CI keeps its
    # own values; this only fills the gap for a local run. Without it
    # `python -m src.token_sync` could not see the SECRETS_PAT sitting in
    # .env, while the same function called from src.reauth could -- because
    # SchwabAuth.from_env() happened to have loaded .env first. Same command,
    # different answer depending on the caller, which is a bad way for a
    # credential tool to behave.
    load_dotenv(_PROJECT_ROOT / ".env")

    pat = os.environ.get("SECRETS_PAT")
    repo = os.environ.get("GITHUB_REPOSITORY") or repo_from_git_remote()
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    if not pat or not repo:
        if in_ci:
            raise TokenSyncMisconfiguredError(
                "Running in GitHub Actions but SECRETS_PAT isn't configured, so the "
                "refreshed token can't be written back to the SCHWAB_TOKEN_B64 secret. "
                "This does not extend the token's life -- Schwab ends it 7 days after the "
                "browser login regardless (run `python -m src.reauth` weekly). Add a PAT "
                "with Actions 'Secrets: write' permission as the SECRETS_PAT repo secret."
            )
        logger.info(
            "SECRETS_PAT or GITHUB_REPOSITORY not set -- skipping token sync "
            "(expected outside CI)."
        )
        return False

    path = token_path or Path(os.environ.get("TOKEN_PATH", "token.json"))
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    if not path.exists():
        logger.warning("No token file at %s -- nothing to sync.", path)
        return False

    # Validate before pushing. This step runs with `if: always()` so that a
    # genuinely refreshed token still gets saved when the snapshot failed for
    # an unrelated reason -- but that also means it can run right after a
    # failed auth, when whatever is on disk may be truncated or half-written.
    # Pushing that would overwrite a merely-expired secret with an undecodable
    # one, turning a self-healing problem into a deadlock: the next run then
    # fails at "Restore token.json from secret" before the pipeline can run,
    # so this sync never gets another chance to repair it. Refusing to push
    # unusable content is what keeps `if: always()` safe.
    raw = path.read_bytes()
    try:
        json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        message = (
            f"Refusing to sync {path}: it is {len(raw)} bytes that aren't valid JSON ({exc}). "
            "Pushing this would replace a recoverable SCHWAB_TOKEN_B64 with an undecodable one."
        )
        if in_ci:
            raise TokenSyncMisconfiguredError(message) from exc
        logger.warning(message)
        return False

    token_b64 = base64.b64encode(raw).decode("utf-8")

    headers = {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(timeout=30.0) as client:
        pk_resp = client.get(f"{API_BASE}/repos/{repo}/actions/secrets/public-key", headers=headers)
        pk_resp.raise_for_status()
        pk = pk_resp.json()

        encrypted_value = _encrypt_secret(pk["key"], token_b64)

        put_resp = client.put(
            f"{API_BASE}/repos/{repo}/actions/secrets/{SECRET_NAME}",
            headers=headers,
            json={"encrypted_value": encrypted_value, "key_id": pk["key_id"]},
        )
        put_resp.raise_for_status()

    logger.info("Synced token.json back to the %s secret.", SECRET_NAME)
    return True


if __name__ == "__main__":
    sync_token_to_secret()
