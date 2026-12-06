"""Stoat authentication, message history, and attachment requests."""


from __future__ import annotations


import json
import re
from base64 import b64encode
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


API = "https://api.stoat.chat"
FILE_API = "https://cdn.stoatusercontent.com"
AVATAR_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
MAX_AVATAR_BYTES = 1024 * 1024
ULID = r"[0-7][0-9A-HJKMNP-TV-Z]{25}"
SESSION_TOKEN = "X-Session-Token"
BOT_TOKEN = "X-Bot-Token"
USER_AGENT = "stoat-channel-export/2.2"
MFA_METHODS = {
    "Totp": ("Authenticator app", "totp_code"),
    "Recovery": ("Recovery code", "recovery_code"),
    "Password": ("Password", "password"),
}


@dataclass(frozen=True)
class SignInChallenge:
    ticket: str = field(repr=False)
    methods: tuple[str, ...]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep credentials on the configured Stoat API origin.
        return None


class ExportCancelled(Exception):
    pass


def check_cancelled(cancel):
    if cancel.is_set():
        raise ExportCancelled


def validate_token(value):
    token = value.strip()
    if not token or any(not "!" <= character <= "~" for character in token):
        raise ValueError("Enter a Stoat token with no spaces or line breaks.")
    return token


def session_request(action, payload=None, token=None):
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = Request(f"{API}/auth/session/{action}", data=data, headers=headers, method="POST")
    if token is not None:
        request.add_unredirected_header(SESSION_TOKEN, token)

    try:
        with build_opener(NoRedirect()).open(request, timeout=12) as response:
            if action == "login":
                return json.load(response)
    except HTTPError as error:
        with error:
            if action == "logout" and error.code == 401:
                return None
            if error.code == 429:
                raise RuntimeError("Stoat is rate limiting requests. Try again in a moment.") from None
            if action == "login" and error.code < 500:
                try:
                    body = json.load(error)
                    error_type = body.get("type") if isinstance(body, dict) else None
                except (HTTPException, OSError, ValueError):
                    error_type = None
                if error_type == "UnverifiedAccount":
                    raise RuntimeError("Verify your Stoat email before signing in.") from None
                if error_type == "LockedOut":
                    raise RuntimeError("Stoat has temporarily locked the account. Try again later.") from None
                if error_type == "CompromisedPassword":
                    raise RuntimeError("Stoat requires you to reset this password before signing in.") from None
                if "mfa_ticket" in payload and error.code in (400, 401, 403, 404):
                    raise RuntimeError("Stoat rejected the verification or the sign-in attempt expired.") from None
                if error_type == "InvalidCredentials" or error.code in (401, 403):
                    raise RuntimeError("Stoat rejected the email or password.") from None
            raise RuntimeError(f"Stoat returned HTTP {error.code}.") from None
    except (HTTPException, OSError):
        raise RuntimeError("Could not reach Stoat. Check your connection and try again.") from None
    except ValueError:
        raise RuntimeError("Stoat returned an unreadable sign-in response.") from None


def sign_in_session(credentials, *, session_name):
    result = session_request("login", {**credentials, "friendly_name": session_name})
    if isinstance(result, dict):
        if result.get("result") == "Success" and isinstance(result.get("token"), str):
            try:
                return validate_token(result["token"])
            except ValueError:
                raise RuntimeError("Stoat returned an invalid session token.") from None
        if result.get("result") == "MFA":
            ticket = result.get("ticket")
            offered = result.get("allowed_methods")
            if isinstance(ticket, str) and ticket and isinstance(offered, list):
                methods = tuple(method for method in MFA_METHODS if method in offered)
                if not methods:
                    raise RuntimeError("This Stoat verification method is unavailable in the exporter.")
                return SignInChallenge(ticket, methods)
        if result.get("result") == "Disabled":
            raise RuntimeError("This Stoat account is disabled.")
    raise RuntimeError("Stoat returned an unexpected sign-in response.")


def fetch_json(path, token, token_header, cancel, access_error):
    request = Request(
        f"{API}{path}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    request.add_unredirected_header(token_header, token)
    opener = build_opener(NoRedirect())
    for attempt in range(5):
        check_cancelled(cancel)
        try:
            with opener.open(request, timeout=30) as response:
                data = json.load(response)
            check_cancelled(cancel)
            return data
        except HTTPError as error:
            with error:
                if error.code == 429 and attempt < 4:
                    try:
                        seconds = max(0, float(json.load(error)["retry_after"]) / 1000)
                    except (ValueError, KeyError, TypeError):
                        seconds = 10
                    if cancel.wait(seconds + 0.25):
                        raise ExportCancelled
                    continue
                if error.code == 401:
                    raise RuntimeError("Stoat rejected the token. Sign in again or enter a fresh token.") from error
                if error.code in (403, 404):
                    raise RuntimeError(f"Stoat returned HTTP {error.code}. {access_error}") from error
                raise RuntimeError(f"Stoat returned HTTP {error.code}.") from error


def resolve_dm_channel(recipient, token, cancel):
    access_error = "Sign in with the Stoat account that is part of the DM."
    account = fetch_json("/users/@me", token, SESSION_TOKEN, cancel, access_error)
    account_id = account["_id"]
    if recipient == account_id:
        raise RuntimeError("Enter the other person's Stoat user ID.")

    conversations = fetch_json("/users/dms", token, SESSION_TOKEN, cancel, access_error)
    if not isinstance(conversations, list):
        raise ValueError("Invalid DM list")
    for chat in conversations:
        if chat["channel_type"] != "DirectMessage":
            continue
        if set(chat["recipients"]) == {account_id, recipient}:
            identifier = chat["_id"]
            if not re.fullmatch(ULID, identifier):
                raise ValueError("Invalid DM channel ID")
            return identifier
    raise RuntimeError(
        "No existing one-to-one DM found for this user ID. Check that you copied the other "
        "person's user ID and signed in to the account you chatted with."
    )


def fetch_page(channel, token, token_header, before, after, limit, cancel):
    params = {"limit": limit, "sort": "Latest", "include_users": "true"}
    if before:
        params["before"] = before
    if after:
        params["after"] = after
    return fetch_json(
        f"/channels/{channel}/messages?{urlencode(params)}", token, token_header, cancel,
        "Check that this account can read the chat and that the link or ID is correct. "
        "For a recipient user ID, choose Direct message.",
    )


def fetch_history(channel, token, token_header, selection, report, cancel, *, after=None, profiles=None):
    messages, users, nicknames = {}, {}, {}
    before = selection.stop
    while True:
        limit = 100 if selection.latest is None else min(100, selection.latest - len(messages))
        page = fetch_page(channel, token, token_header, before, after, limit, cancel)
        batch = page["messages"]
        if not batch:
            break

        oldest = min(message["_id"] for message in batch)
        if before is not None and oldest >= before:
            raise RuntimeError("Stoat stopped returning older messages. Export cancelled.")

        for message in sorted(batch, key=lambda item: item["_id"], reverse=True):
            identifier = message["_id"]
            if selection.first is not None and identifier < selection.first:
                break
            if before is None or identifier < before:
                messages.setdefault(identifier, message)
            if len(messages) == selection.latest:
                break
        for user in page.get("users") or []:
            users.setdefault(user["_id"], user.get("display_name") or user["username"])
            if profiles is not None:
                profiles.setdefault(user["_id"], {}).setdefault("user", user)
        for member in page.get("members") or []:
            if member.get("nickname"):
                nicknames.setdefault(member["_id"]["user"], member["nickname"])
            if profiles is not None:
                profiles.setdefault(member["_id"]["user"], {}).setdefault("member", member)

        report(f"Fetched {len(messages):,} messages")
        if len(messages) == selection.latest or (selection.first and oldest <= selection.first):
            break
        before = oldest
        if cancel.wait(0.75):
            raise ExportCancelled
    return messages, users, nicknames


def fetch_role_details(server, token, token_header, cancel):
    if not isinstance(server, str) or not re.fullmatch(ULID, server):
        return {}
    try:
        details = fetch_json(f"/servers/{server}", token, token_header, cancel, "Server details unavailable.")
    except (OSError, RuntimeError, HTTPException, ValueError):
        return {}
    roles = details.get("roles") if isinstance(details, dict) else None
    return roles if isinstance(roles, dict) else {}


def fetch_avatar_data(avatar_id, cancel):
    """Fetch a bounded raster thumbnail from Stoat's CDN without credentials."""
    if not isinstance(avatar_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", avatar_id):
        return None
    check_cancelled(cancel)
    request = Request(f"{FILE_API}/avatars/{avatar_id}", headers={"User-Agent": USER_AGENT})
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            mime = response.headers.get_content_type()
            if mime not in AVATAR_TYPES:
                return None
            data = response.read(MAX_AVATAR_BYTES + 1)
    except HTTPError as error:
        error.close()
        return None
    except (OSError, HTTPException):
        return None
    check_cancelled(cancel)
    if 0 < len(data) <= MAX_AVATAR_BYTES:
        return f"data:{mime};base64,{b64encode(data).decode('ascii')}"
    return None


def attachment_url(identifier, filename):
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        return None
    if filename in ("", ".", ".."):
        return None
    return f"{FILE_API}/attachments/{identifier}/{quote(filename, safe='')}"


class AttachmentUnavailable(Exception):
    pass


def download_attachment(opener, url, output, cancel):
    request = Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(3):
        check_cancelled(cancel)
        try:
            response = opener.open(request, timeout=30)
        except HTTPError as error:
            with error:
                if error.code == 429 and attempt < 2:
                    retry_after = error.headers.get("Retry-After", "")
                    delay = int(retry_after) if re.fullmatch(r"[0-9]{1,6}", retry_after) else 5
                    if cancel.wait(delay):
                        raise ExportCancelled
                    continue
                raise AttachmentUnavailable(f"HTTP {error.code}") from error
        except (OSError, HTTPException) as error:
            raise AttachmentUnavailable("connection failed") from error

        with response:
            received = 0
            while True:
                check_cancelled(cancel)
                try:
                    chunk = response.read(64 * 1024)
                except (OSError, HTTPException) as error:
                    raise AttachmentUnavailable("download interrupted") from error
                if not chunk:
                    break
                output.write(chunk)
                received += len(chunk)
            expected = response.headers.get("Content-Length", "")
            if expected.isdigit() and received != int(expected):
                raise AttachmentUnavailable("incomplete download")
            return response.headers.get_content_type()
