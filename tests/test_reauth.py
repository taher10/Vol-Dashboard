"""
Tests for src/reauth.py.

The behaviour worth pinning here is the decision reauth() makes *before*
doing anything: whether a browser login is actually required. On 2026-09-23
the browser flow was completed and token.json was valid for a week, but the
upload to SCHWAB_TOKEN_B64 never happened -- so every workflow kept failing
on a long-dead token while a perfectly good one sat on disk. Asking someone
to log in again to fix an upload problem is how that week was lost, so the
"still valid -> just upload it" path is the one that has to stay correct.

The browser flow itself isn't exercised: it requires a real Schwab login and
rotates a live credential.
"""

import base64
import json
from datetime import UTC, datetime, timedelta

import pytest

from src import reauth as reauth_module
from src.reauth import TOKEN_LIFETIME_DAYS, _is_loopback, _token_created_at, reauth
from src.token_age import TOKEN_LIFETIME


def _write_token(path, created_at: datetime) -> None:
    path.write_text(json.dumps({
        "creation_timestamp": int(created_at.timestamp()),
        "token": {"refresh_token": "x", "access_token": "y", "expires_at": 0},
    }))


class TestLoopbackDetection:
    """Picks the zero-paste local-server flow only when the callback actually
    comes back to this machine."""

    @pytest.mark.parametrize("url", [
        "https://127.0.0.1:8182",
        "https://localhost:8182/callback",
        "http://127.0.0.1",
    ])
    def test_loopback_callbacks(self, url):
        assert _is_loopback(url) is True

    @pytest.mark.parametrize("url", [
        "https://oauth.pstmn.io/v1/callback",  # the default many people start with
        "https://example.com/cb",
    ])
    def test_remote_callbacks(self, url):
        assert _is_loopback(url) is False

    def test_hostname_not_substring(self):
        """A host merely *containing* "localhost" is not loopback -- matching
        on substring would send the flow to a local server that never
        receives the redirect."""
        assert _is_loopback("https://localhost.evil.com/cb") is False


class TestTokenCreatedAt:
    def test_reads_creation_timestamp(self, tmp_path):
        created = datetime(2026, 9, 23, 5, 48, tzinfo=UTC)
        path = tmp_path / "token.json"
        _write_token(path, created)
        assert _token_created_at(path) == created

    def test_missing_file_is_none(self, tmp_path):
        assert _token_created_at(tmp_path / "nope.json") is None

    def test_unparseable_file_is_none(self, tmp_path):
        """A half-written token must not crash the tool -- it should fall
        through to the browser flow, which is the recovery path."""
        path = tmp_path / "token.json"
        path.write_text("{not json")
        assert _token_created_at(path) is None


class _FakeAuth:
    callback_url = "https://oauth.pstmn.io/v1/callback"
    api_key = "k"
    app_secret = "s"
    timeout = 30.0

    def __init__(self, token_path):
        self.token_path = token_path


@pytest.fixture
def no_browser(monkeypatch):
    """Fail loudly if a test ever reaches the browser flow."""
    def _boom(*args, **kwargs):
        raise AssertionError("browser login flow should not have been reached")

    monkeypatch.setattr(reauth_module.schwab.auth, "client_from_manual_flow", _boom)
    monkeypatch.setattr(reauth_module.schwab.auth, "client_from_login_flow", _boom)


class TestSkipsLoginWhenTokenStillValid:
    """The 2026-09-23 failure, encoded: a valid token on disk plus a stale
    secret needs an upload, not a login."""

    @pytest.fixture(autouse=True)
    def _wire(self, tmp_path, monkeypatch, no_browser):
        self.token_path = tmp_path / "token.json"
        monkeypatch.setattr(
            reauth_module.SchwabAuth, "from_env",
            classmethod(lambda cls: _FakeAuth(self.token_path)),
        )
        self.pushed = []
        monkeypatch.setattr(
            reauth_module, "_push_to_secret",
            lambda path, created: (self.pushed.append((path, created)), 0)[1],
        )

    def test_fresh_token_uploads_without_login(self):
        created = datetime.now(UTC) - timedelta(days=1)
        _write_token(self.token_path, created)

        assert reauth() == 0
        assert len(self.pushed) == 1
        assert self.pushed[0][0] == self.token_path

    def test_token_near_the_wall_forces_a_login(self, monkeypatch):
        """Inside the last 12 hours, uploading buys almost nothing -- the
        secret would expire before the next daily run could use it, so a
        real login is worth the interruption."""
        created = datetime.now(UTC) - timedelta(days=TOKEN_LIFETIME_DAYS, hours=-2)
        _write_token(self.token_path, created)

        # Reaching the browser flow raises via the no_browser fixture, which
        # reauth() catches and reports as a failed login -- that's the proof
        # it tried, rather than taking the upload shortcut.
        assert reauth() == 1
        assert self.pushed == []

    def test_force_logs_in_even_when_valid(self):
        _write_token(self.token_path, datetime.now(UTC))

        assert reauth(force=True) == 1  # no_browser makes the login fail
        assert self.pushed == []

    def test_local_only_never_uploads(self):
        _write_token(self.token_path, datetime.now(UTC))

        assert reauth(local_only=True) == 1  # login attempted, then fails
        assert self.pushed == []

    def test_inside_the_warning_window_logs_in_rather_than_reuploads(self):
        """token_age warns at 72h and tells you to run reauth. If reauth then
        re-uploaded the same token, the warning would fire again tomorrow and
        the recommended command could never make it stop."""
        created = datetime.now(UTC) - TOKEN_LIFETIME + timedelta(hours=48)
        _write_token(self.token_path, created)

        assert reauth() == 1  # no_browser: it went for a login
        assert self.pushed == []

    def test_just_outside_the_warning_window_still_uploads(self):
        created = datetime.now(UTC) - TOKEN_LIFETIME + timedelta(hours=80)
        _write_token(self.token_path, created)

        assert reauth() == 0
        assert len(self.pushed) == 1


class TestPushToSecret:
    """Where the token goes once it's good. GitHub CLI first, PAT second --
    the PAT is the credential that expired on 2026-11-19."""

    @pytest.fixture(autouse=True)
    def _wire(self, tmp_path, monkeypatch):
        self.token_path = tmp_path / "token.json"
        self.created = datetime.now(UTC)
        _write_token(self.token_path, self.created)
        monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
        monkeypatch.delenv("SECRETS_PAT", raising=False)

        self.gh_calls = []
        self.gh_result = 0

        class _Done:
            def __init__(inner, rc):
                inner.returncode, inner.stdout, inner.stderr = rc, "", "gh: HTTP 403" if rc else ""

        def fake_run(argv, **kwargs):
            self.gh_calls.append((argv, kwargs.get("input")))
            return _Done(self.gh_result)

        monkeypatch.setattr(reauth_module.subprocess, "run", fake_run)
        self.pat_calls = []
        monkeypatch.setattr(
            reauth_module, "sync_token_to_secret",
            lambda path: (self.pat_calls.append(path), True)[1],
        )

    def _gh(self, monkeypatch, ready):
        monkeypatch.setattr(reauth_module, "_gh_ready", lambda: ready)

    def test_uses_gh_when_logged_in(self, monkeypatch):
        self._gh(monkeypatch, True)
        assert reauth_module._push_to_secret(self.token_path, self.created) == 0
        (argv, stdin), = self.gh_calls
        assert argv == ["gh", "secret", "set", "SCHWAB_TOKEN_B64", "--repo", "owner/repo"]
        assert self.pat_calls == []

    def test_token_goes_over_stdin_never_argv(self, monkeypatch):
        self._gh(monkeypatch, True)
        reauth_module._push_to_secret(self.token_path, self.created)
        (argv, stdin), = self.gh_calls
        expected = base64.b64encode(self.token_path.read_bytes()).decode()
        assert stdin == expected
        assert "\n" not in stdin  # the trailing newline that broke the secret before
        assert all(expected not in part and "refresh_token" not in part for part in argv)

    def test_falls_back_to_the_pat_when_gh_fails(self, monkeypatch):
        self._gh(monkeypatch, True)
        self.gh_result = 1
        monkeypatch.setenv("SECRETS_PAT", "github_pat_test")
        assert reauth_module._push_to_secret(self.token_path, self.created) == 0
        assert self.pat_calls == [self.token_path]

    def test_uses_the_pat_when_gh_is_not_logged_in(self, monkeypatch):
        self._gh(monkeypatch, False)
        monkeypatch.setenv("SECRETS_PAT", "github_pat_test")
        assert reauth_module._push_to_secret(self.token_path, self.created) == 0
        assert self.gh_calls == []
        assert self.pat_calls == [self.token_path]

    def test_neither_route_is_a_failure_with_instructions(self, monkeypatch, capsys):
        self._gh(monkeypatch, False)
        assert reauth_module._push_to_secret(self.token_path, self.created) == 1
        out = capsys.readouterr().out
        assert "was NOT updated" in out
        assert "gh auth login" in out

    def test_an_expired_pat_is_reported_not_raised(self, monkeypatch, capsys):
        self._gh(monkeypatch, False)
        monkeypatch.setenv("SECRETS_PAT", "github_pat_dead")

        def expired(path):
            raise RuntimeError("401 Unauthorized")
        monkeypatch.setattr(reauth_module, "sync_token_to_secret", expired)
        assert reauth_module._push_to_secret(self.token_path, self.created) == 1
        assert "401 means the PAT expired" in capsys.readouterr().out
