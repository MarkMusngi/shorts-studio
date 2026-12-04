"""Google sign-in for a desktop app, with the saved token encrypted by Windows.

The browser is used once. After that the stored refresh token gets new access
tokens until Google stops accepting it.
"""

from __future__ import annotations

import json
import logging
import os
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from oauthlib.oauth2 import OAuth2Error

from src import dpapi

log = logging.getLogger(__name__)

SCOPES = ("https://www.googleapis.com/auth/youtube.upload",)
TOKEN_FILE = "token.dpapi"
SIGN_IN_TIMEOUT_SECONDS = 300
AUTH_COMMAND = r".venv\Scripts\python.exe -m src.main auth --channel <name>"

_AUTH_HOSTS = {"accounts.google.com"}
_TOKEN_HOSTS = {"oauth2.googleapis.com", "accounts.google.com", "www.googleapis.com"}
_TEMPORARY_CODES = {"temporarily_unavailable", "server_error", "internal_failure"}
_CLIENT_CODES = {"invalid_client", "unauthorized_client", "deleted_client",
                 "disabled_client"}


class AuthError(Exception):
    """Signing in or using the sign-in did not work."""


class ClientFileError(AuthError):
    """The OAuth client JSON file is missing or unusable."""


class AuthRequiredError(AuthError):
    """Only a new browser sign-in can fix this."""


class AuthTemporaryError(AuthError):
    """A network or server problem; trying again later may work."""


def find_client_file(directory: Path, shared: Path | None = None) -> Path:
    """The channel's own client file if it has one, otherwise the shared one.

    Accepts client_secret.json or the long name Google gives the download.
    """
    for folder in (directory, shared):
        if folder is None:
            continue
        found = sorted(folder.glob("client_secret*.json"))
        if len(found) > 1:
            names = ", ".join(path.name for path in found)
            raise ClientFileError(f"Keep only one client file in {folder}: found {names}")
        if found:
            return found[0]
    raise ClientFileError(
        f"No OAuth client file. Save the Desktop app JSON from Google as "
        f"{(shared or directory) / 'client_secret.json'}"
    )


def load_client(path: Path) -> dict:
    # error messages name the file and the problem, never its contents
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ClientFileError(f"Cannot read {path.name} as JSON.") from None
    if isinstance(data, dict) and "web" in data:
        raise ClientFileError(
            f"{path.name} is a Web application client. Create a Desktop app client."
        )
    client = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(client, dict):
        raise ClientFileError(f"{path.name} is not a Desktop app client file.")
    required = ("client_id", "client_secret", "auth_uri", "token_uri")
    missing = [key for key in required if not isinstance(client.get(key), str)]
    if missing:
        raise ClientFileError(f"{path.name} lacks: {', '.join(missing)}")
    # an altered file must not be able to send the sign-in somewhere else
    for key, hosts in (("auth_uri", _AUTH_HOSTS), ("token_uri", _TOKEN_HOSTS)):
        address = urlsplit(client[key])
        if address.scheme != "https" or address.hostname not in hosts:
            raise ClientFileError(f"{path.name}: {key} is not a Google address.")
    return client


GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"


def _env_names(channel: str | None) -> tuple[str, str]:
    prefix = f"AIYT_{channel.upper().replace('-', '_')}_" if channel else "AIYT_"
    return f"{prefix}CLIENT_ID", f"{prefix}CLIENT_SECRET"


def _client_from_env(channel: str | None) -> dict | None:
    id_name, secret_name = _env_names(channel)
    client_id, secret = os.environ.get(id_name, ""), os.environ.get(secret_name, "")
    if not client_id and not secret:
        return None
    if not (client_id and secret):
        raise ClientFileError(f"Set both {id_name} and {secret_name} in .env.")
    return {"client_id": client_id, "client_secret": secret,
            "auth_uri": GOOGLE_AUTH_URI, "token_uri": GOOGLE_TOKEN_URI}


def client_config(directory: Path, shared: Path | None = None) -> dict:
    """The Desktop OAuth client for a channel.

    Looked for in this order: the channel's client_secret*.json, the channel's
    AIYT_<CHANNEL>_CLIENT_ID/_SECRET in .env, the shared client_secret*.json,
    then AIYT_CLIENT_ID/AIYT_CLIENT_SECRET in .env.
    """
    sources = [(directory, directory.name)]
    if shared is not None:
        sources.append((shared, None))
    for folder, channel in sources:
        found = sorted(folder.glob("client_secret*.json")) if folder.is_dir() else []
        if len(found) > 1:
            names = ", ".join(path.name for path in found)
            raise ClientFileError(f"Keep only one client file in {folder}: found {names}")
        if found:
            return load_client(found[0])
        from_env = _client_from_env(channel)
        if from_env:
            return from_env
    raise ClientFileError(
        "No OAuth client file. Put AIYT_CLIENT_ID and AIYT_CLIENT_SECRET in .env (see "
        f".env.example), or save the Desktop app JSON as "
        f"{(shared or directory) / 'client_secret.json'}")


class TokenStore:
    """The saved sign-in: JSON, encrypted before it touches the disk."""

    def __init__(self, path: Path, encrypt=dpapi.protect, decrypt=dpapi.unprotect):
        self.path = path
        self._encrypt = encrypt
        self._decrypt = decrypt

    def save(self, record: dict) -> None:
        sealed = self._encrypt(json.dumps(record).encode("utf-8"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # replace in one step so a crash cannot leave half a token file
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_bytes(sealed)
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def load(self) -> dict:
        try:
            sealed = self.path.read_bytes()
        except FileNotFoundError:
            raise AuthRequiredError(f"Not signed in. Run: {AUTH_COMMAND}") from None
        try:
            record = json.loads(self._decrypt(sealed))
            if not (record["refresh_token"] and record["client_id"]):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise AuthRequiredError(
                "The saved sign-in cannot be read. It is damaged or belongs to "
                f"another Windows user. Run: {AUTH_COMMAND}"
            ) from None
        return record


def token_store(credentials_directory: Path) -> TokenStore:
    return TokenStore(credentials_directory / TOKEN_FILE)


def sign_in(directory: Path, store: TokenStore | None = None,
            flow_factory=InstalledAppFlow.from_client_config,
            timeout: int = SIGN_IN_TIMEOUT_SECONDS,
            shared: Path | None = None) -> dict:
    """Open the browser, receive the answer on localhost and save the token.

    The old saved sign-in is replaced only if the new one succeeds.
    """
    store = store or token_store(directory)
    client = client_config(directory, shared)
    flow = flow_factory({"installed": client}, scopes=list(SCOPES))
    try:
        credentials = flow.run_local_server(
            host="localhost", port=0, open_browser=True, timeout_seconds=timeout,
            authorization_prompt_message=(
                "Sign in in the browser window. If none opened, visit:\n{url}"),
            success_message="Sign-in received. You can close this tab.",
            access_type="offline", prompt="consent",
        )
    except WSGITimeoutError:
        raise AuthError(
            "No answer from the browser in time. If Google showed "
            "client_user_mismatch, you chose an account other than the one that "
            "created the Personal mode app."
        ) from None
    except OAuth2Error as error:
        raise AuthError(f"Google refused the sign-in: {error.error}") from None
    except Warning:
        # oauthlib raises this when the granted permissions differ from the request
        raise AuthError("The upload permission was not granted. Sign in again "
                        "and allow it.") from None
    except webbrowser.Error:
        raise AuthError("No web browser could be opened.") from None
    except OSError as error:
        raise AuthTemporaryError(
            f"Sign-in failed because of a network problem ({type(error).__name__})."
        ) from None

    granted = credentials.granted_scopes or credentials.scopes or []
    if not set(SCOPES) <= set(granted):
        raise AuthError("The upload permission was not granted. Sign in again "
                        "and allow it.")
    if not credentials.refresh_token:
        raise AuthError("Google sent no refresh token, so the sign-in was not saved.")

    record = _record(credentials, client["client_id"], _now())
    store.save(record)
    log.info("Signed in and saved the encrypted token")
    return record


def get_credentials(directory: Path, store: TokenStore | None = None,
                    request_factory=Request, force_refresh: bool = False,
                    shared: Path | None = None) -> Credentials:
    """Usable credentials without a browser, refreshing the access token if needed."""
    store = store or token_store(directory)
    record = store.load()
    client = client_config(directory, shared)
    if record["client_id"] != client["client_id"]:
        raise AuthRequiredError(
            f"The client file changed since you signed in. Run: {AUTH_COMMAND}")
    if not set(SCOPES) <= set(record.get("scopes", [])):
        raise AuthRequiredError(
            f"The saved sign-in lacks the upload permission. Run: {AUTH_COMMAND}")

    expiry = record.get("expiry")
    credentials = Credentials(
        token=record.get("access_token") if expiry else None,
        refresh_token=record["refresh_token"],
        token_uri=client["token_uri"],
        client_id=client["client_id"],
        client_secret=client["client_secret"],
        scopes=list(SCOPES),
        # google-auth expects UTC without a timezone attached
        expiry=datetime.fromisoformat(expiry) if expiry else None,
    )
    if force_refresh or not credentials.valid:
        try:
            credentials.refresh(request_factory())
        except RefreshError as error:
            raise explain_refresh_error(error) from None
        except TransportError:
            raise AuthTemporaryError(
                "Could not reach Google to refresh the sign-in.") from None
        store.save(_record(credentials, client["client_id"], record.get("authorized_at")))
        log.info("Refreshed the access token")
    return credentials


def explain_refresh_error(error: RefreshError) -> AuthError:
    """Sort a failed token refresh into 'try later' or 'sign in again'."""
    details = next((item for item in error.args if isinstance(item, dict)), {})
    code = details.get("error")
    code = code if isinstance(code, str) else "unknown error"
    if error.retryable or code in _TEMPORARY_CODES:
        return AuthTemporaryError(f"Google could not refresh the sign-in ({code}).")
    if code == "invalid_grant":
        return AuthRequiredError(
            "Google no longer accepts the saved sign-in (invalid_grant): it was "
            f"revoked or has expired. Run: {AUTH_COMMAND}")
    if code in _CLIENT_CODES:
        return AuthRequiredError(
            f"Google rejected the OAuth client ({code}). Check the client file in "
            f"Google Cloud, then run: {AUTH_COMMAND}")
    return AuthRequiredError(
        f"The sign-in could not be refreshed ({code}). Run: {AUTH_COMMAND}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(credentials, client_id: str, authorized_at: str | None) -> dict:
    expiry = credentials.expiry
    return {
        "version": 1,
        "client_id": client_id,
        "refresh_token": credentials.refresh_token,
        "access_token": credentials.token,
        "expiry": expiry.isoformat() if expiry else None,
        "scopes": list(SCOPES),
        "authorized_at": authorized_at,
    }
