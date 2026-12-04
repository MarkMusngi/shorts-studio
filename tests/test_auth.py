"""Sign-in tests. Google is never contacted and all values are made up."""

import json
import logging
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import requests
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import WSGITimeoutError
from oauthlib.oauth2 import AccessDeniedError
from requests_oauthlib import OAuth2Session

from src import auth

CLIENT = {
    "client_id": "123-test.apps.googleusercontent.com",
    "client_secret": "test-client-secret",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "redirect_uris": ["http://localhost"],
}
SCOPE = auth.SCOPES[0]


def write_client(folder, content=None, name="client_secret.json"):
    path = folder / name
    path.write_text(json.dumps({"installed": CLIENT} if content is None else content),
                    encoding="utf-8")
    return path


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def record(**changes):
    values = {
        "version": 1,
        "client_id": CLIENT["client_id"],
        "refresh_token": "test-refresh",
        "access_token": "test-access",
        "expiry": (utc_now() + timedelta(hours=1)).isoformat(),
        "scopes": [SCOPE],
        "authorized_at": "2026-11-30T05:00:00+00:00",
    }
    values.update(changes)
    return values


@pytest.fixture
def folder(tmp_path):
    write_client(tmp_path)
    return tmp_path


@pytest.fixture
def store(folder):
    return auth.token_store(folder)


# --- client file -----------------------------------------------------------

def test_missing_client_file_says_where_to_put_it(tmp_path):
    with pytest.raises(auth.ClientFileError, match="client_secret.json"):
        auth.find_client_file(tmp_path)


def test_google_download_name_is_accepted(tmp_path):
    path = write_client(tmp_path, name="client_secret_123.apps.googleusercontent.com.json")
    assert auth.find_client_file(tmp_path) == path


def test_two_client_files_are_ambiguous(folder):
    write_client(folder, name="client_secret_other.json")
    with pytest.raises(auth.ClientFileError, match="only one"):
        auth.find_client_file(folder)


def test_valid_desktop_client_loads(folder):
    assert auth.load_client(auth.find_client_file(folder))["client_id"] == CLIENT["client_id"]


@pytest.mark.parametrize("content, message", [
    ({"web": CLIENT}, "Web application"),
    ({}, "not a Desktop app"),
    ([], "not a Desktop app"),
    ({"installed": {"client_id": "x"}}, "lacks"),
    ({"installed": {**CLIENT, "token_uri": "https://example.com/token"}}, "token_uri"),
    ({"installed": {**CLIENT, "auth_uri": "http://accounts.google.com/a"}}, "auth_uri"),
])
def test_unusable_client_files_are_rejected(tmp_path, content, message):
    path = write_client(tmp_path, content)
    with pytest.raises(auth.ClientFileError, match=message):
        auth.load_client(path)


def test_broken_client_file_does_not_echo_contents(tmp_path):
    path = tmp_path / "client_secret.json"
    path.write_text('{"installed": {"client_secret": "test-client-secret"', encoding="utf-8")
    with pytest.raises(auth.ClientFileError) as caught:
        auth.load_client(path)
    assert "test-client-secret" not in str(caught.value)


# --- token storage ---------------------------------------------------------

def test_token_is_saved_encrypted(store):
    store.save(record())
    raw = store.path.read_bytes()
    assert b"test-refresh" not in raw and b"test-access" not in raw
    assert store.load() == record(expiry=store.load()["expiry"])
    assert list(store.path.parent.glob("*.tmp")) == []


def test_missing_token_asks_for_sign_in(store):
    with pytest.raises(auth.AuthRequiredError, match="Not signed in"):
        store.load()


@pytest.mark.parametrize("content", [b"", b"not encrypted"])
def test_damaged_token_asks_for_sign_in(store, content):
    store.path.write_bytes(content)
    with pytest.raises(auth.AuthRequiredError, match="cannot be read"):
        store.load()


def test_failed_save_keeps_the_old_token(store, monkeypatch):
    store.save(record())
    before = store.path.read_bytes()

    def fail(*_):
        raise PermissionError("locked")

    monkeypatch.setattr(auth.os, "replace", fail)
    with pytest.raises(PermissionError):
        store.save(record(refresh_token="new"))
    assert store.path.read_bytes() == before
    assert list(store.path.parent.glob("*.tmp")) == []


# --- first sign-in ---------------------------------------------------------

class FakeFlow:
    def __init__(self, outcome):
        self.outcome = outcome
        self.options = None

    def __call__(self, config, scopes):
        self.config, self.scopes = config, scopes
        return self

    def run_local_server(self, **options):
        self.options = options
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def signed_in(**changes):
    values = {
        "token": "test-access", "refresh_token": "test-refresh",
        "expiry": utc_now() + timedelta(hours=1),
        "scopes": [SCOPE], "granted_scopes": [SCOPE],
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_sign_in_asks_for_offline_access_on_loopback(folder, store):
    flow = FakeFlow(signed_in())
    auth.sign_in(folder, store, flow_factory=flow)
    assert flow.scopes == [SCOPE]
    assert flow.options["host"] == "localhost"
    assert flow.options["port"] == 0
    assert flow.options["access_type"] == "offline"
    assert flow.options["prompt"] == "consent"
    assert flow.options["timeout_seconds"] > 0
    assert store.load()["refresh_token"] == "test-refresh"


@pytest.mark.parametrize("outcome, error, message", [
    (WSGITimeoutError("late"), auth.AuthError, "client_user_mismatch"),
    (AccessDeniedError(), auth.AuthError, "access_denied"),
    (Warning("Scope has changed"), auth.AuthError, "permission"),
    (requests.ConnectionError("offline"), auth.AuthTemporaryError, "network"),
    (signed_in(refresh_token=None), auth.AuthError, "refresh token"),
    (signed_in(granted_scopes=["other"]), auth.AuthError, "permission"),
])
def test_failed_sign_in_keeps_the_old_token(folder, store, outcome, error, message):
    store.save(record(refresh_token="old"))
    with pytest.raises(error, match=message):
        auth.sign_in(folder, store, flow_factory=FakeFlow(outcome))
    assert store.load()["refresh_token"] == "old"


def test_real_loopback_flow_end_to_end(folder, store, monkeypatch, capsys, caplog):
    """The library's own local server, with a pretend browser and token endpoint."""
    seen = {}

    class Browser:
        def open(self, url, **_):
            query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            seen.update(query)
            answer = urlencode({"code": "test-code", "state": query["state"],
                                "scope": SCOPE})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            threading.Thread(
                target=lambda: opener.open(f"{query['redirect_uri']}?{answer}",
                                           timeout=10).read(),
                daemon=True,
            ).start()
            return True

    def token_endpoint(session, method, url, **kwargs):
        seen["token_url"], seen["body"] = url, kwargs.get("data")
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps({
            "access_token": "test-access", "refresh_token": "test-refresh",
            "expires_in": 3600, "token_type": "Bearer", "scope": SCOPE,
        }).encode()
        response.request = requests.Request(method, url).prepare()
        return response

    monkeypatch.setattr(auth.webbrowser, "get", lambda *_: Browser())
    monkeypatch.setattr(OAuth2Session, "request", token_endpoint)

    auth.sign_in(folder, store, timeout=15)

    assert seen["redirect_uri"].startswith("http://localhost:")
    assert seen["scope"] == SCOPE
    assert seen["access_type"] == "offline"
    assert seen["code_challenge_method"] == "S256"
    assert seen["token_url"] == CLIENT["token_uri"]
    assert seen["body"]["code"] == "test-code"
    assert seen["body"]["code_verifier"]
    assert store.load()["refresh_token"] == "test-refresh"
    printed = capsys.readouterr().out
    assert "test-refresh" not in printed and CLIENT["client_secret"] not in printed


# --- later use without a browser -------------------------------------------

def refresh_with(monkeypatch, outcome=None):
    calls = []

    def refresh(credentials, request):
        calls.append(request)
        if outcome is not None:
            raise outcome
        credentials.token = "fresh-access"
        credentials.expiry = utc_now() + timedelta(hours=1)

    monkeypatch.setattr(Credentials, "refresh", refresh)
    return calls


def get(folder, store, **options):
    return auth.get_credentials(folder, store, request_factory=object, **options)


def test_unexpired_token_is_used_without_refreshing(folder, store, monkeypatch):
    store.save(record())
    calls = refresh_with(monkeypatch)
    assert get(folder, store).token == "test-access"
    assert calls == []


@pytest.mark.parametrize("changes", [
    {"expiry": (utc_now() - timedelta(minutes=1)).isoformat()},
    {"expiry": None},
    {"access_token": None},
])
def test_stale_token_is_refreshed_and_saved(folder, store, monkeypatch, changes):
    store.save(record(**changes))
    calls = refresh_with(monkeypatch)
    assert get(folder, store).token == "fresh-access"
    assert len(calls) == 1
    saved = store.load()
    assert saved["access_token"] == "fresh-access"
    assert saved["refresh_token"] == "test-refresh"
    assert saved["authorized_at"] == record()["authorized_at"]


def test_check_can_force_a_refresh(folder, store, monkeypatch):
    store.save(record())
    calls = refresh_with(monkeypatch)
    get(folder, store, force_refresh=True)
    assert len(calls) == 1


@pytest.mark.parametrize("failure, expected, message", [
    (RefreshError("invalid_grant: revoked", {"error": "invalid_grant"}),
     auth.AuthRequiredError, "invalid_grant"),
    (RefreshError("invalid_client", {"error": "invalid_client"}),
     auth.AuthRequiredError, "OAuth client"),
    (RefreshError("odd", "<html>"), auth.AuthRequiredError, "could not be refreshed"),
    (RefreshError("busy", {"error": "server_error"}), auth.AuthTemporaryError, "server_error"),
    (RefreshError("busy", "<html>", retryable=True), auth.AuthTemporaryError, "refresh"),
    (TransportError("offline"), auth.AuthTemporaryError, "reach Google"),
])
def test_refresh_failures_are_explained(folder, store, monkeypatch,
                                        failure, expected, message):
    store.save(record(expiry=None))
    before = store.path.read_bytes()
    refresh_with(monkeypatch, failure)
    with pytest.raises(expected, match=message):
        get(folder, store)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("changes, message", [
    ({"client_id": "another-client"}, "client file changed"),
    ({"scopes": []}, "permission"),
])
def test_mismatched_token_asks_for_sign_in(folder, store, changes, message):
    store.save(record(**changes))
    with pytest.raises(auth.AuthRequiredError, match=message):
        get(folder, store)


def test_tokens_never_reach_the_log(folder, store, monkeypatch, caplog):
    store.save(record(expiry=None))
    refresh_with(monkeypatch)
    with caplog.at_level(logging.DEBUG):
        get(folder, store)
    for secret in ("test-refresh", "fresh-access", CLIENT["client_secret"]):
        assert secret not in caplog.text


def test_client_can_come_from_env(tmp_path, monkeypatch):
    channel_folder = tmp_path / "cartoons"
    channel_folder.mkdir()
    with pytest.raises(auth.ClientFileError, match="AIYT_CLIENT_ID"):
        auth.client_config(channel_folder, tmp_path)
    monkeypatch.setenv("AIYT_CLIENT_ID", "shared.apps.googleusercontent.com")
    monkeypatch.setenv("AIYT_CLIENT_SECRET", "s1")
    assert auth.client_config(channel_folder, tmp_path)["client_id"].startswith("shared")
    monkeypatch.setenv("AIYT_CARTOONS_CLIENT_ID", "own.apps.googleusercontent.com")
    with pytest.raises(auth.ClientFileError, match="AIYT_CARTOONS_CLIENT_SECRET"):
        auth.client_config(channel_folder, tmp_path)
    monkeypatch.setenv("AIYT_CARTOONS_CLIENT_SECRET", "s2")
    client = auth.client_config(channel_folder, tmp_path)
    assert client["client_id"].startswith("own") and client["token_uri"] == auth.GOOGLE_TOKEN_URI


def test_a_client_file_wins_over_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AIYT_CLIENT_ID", "env.apps.googleusercontent.com")
    monkeypatch.setenv("AIYT_CLIENT_SECRET", "s")
    (tmp_path / "client_secret.json").write_text(json.dumps({"installed": CLIENT}))
    assert auth.client_config(tmp_path / "missing", tmp_path)["client_id"] == CLIENT["client_id"]
