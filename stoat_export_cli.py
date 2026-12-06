#!/usr/bin/env python3
"""Export Stoat channel or DM history to text or HTML from the command line."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import warnings
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from html import escape
from http.client import HTTPException
from itertools import count
from pathlib import Path
from threading import Event
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API = "https://api.stoat.chat"
FILE_API = "https://cdn.stoatusercontent.com"
ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID = r"[0-7][0-9A-HJKMNP-TV-Z]{25}"
DEFAULT_OUTPUT = Path("exports") / "stoat_channel.txt"
FORMAT_CHOICES = {"Raw text": "text", "HTML": "html", "Both": "both"}
CONTENT_CHOICES = {"Text": "text", "Attachments": "attachments", "Both": "both"}
SESSION_TOKEN = "X-Session-Token"
BOT_TOKEN = "X-Bot-Token"
SESSION_NAME = "Stoat Exporter CLI"
USER_AGENT = "stoat-channel-export/2.2"
MFA_METHODS = {
    "Totp": ("Authenticator app", "totp_code"),
    "Recovery": ("Recovery code", "recovery_code"),
    "Password": ("Password", "password"),
}
CHANNEL_PATH = re.compile(rf"/channels?/({ULID})(?=/|$)", re.IGNORECASE)
MESSAGE_LINK = re.compile(rf"/channels?/({ULID})/(?:messages?/)?({ULID})/?$", re.IGNORECASE)
DATE_INPUT = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2})?")


@dataclass(frozen=True)
class ExportRange:
    first: str | None = None
    stop: str | None = None
    latest: int | None = None
    linked_channel: str | None = None


@dataclass(frozen=True)
class Attachment:
    name: str
    url: str | None
    local_name: str | None = None
    media_type: str = ""
    error: str | None = None


@dataclass(frozen=True)
class SavedExport:
    paths: tuple[Path, ...]
    attachment_folder: Path | None
    unavailable: int
    attachment_count: int = 0


class ExportCancelled(Exception):
    pass


@dataclass(frozen=True)
class SignInChallenge:
    ticket: str = field(repr=False)
    methods: tuple[str, ...]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep credentials on the configured Stoat API origin.
        return None


def check_cancelled(cancel):
    if cancel.is_set():
        raise ExportCancelled


def channel_id(value):
    value = value.strip()
    if re.fullmatch(ULID, value, re.IGNORECASE):
        return value.upper()
    try:
        url = urlsplit(value)
        for path in (url.path, urlsplit(url.fragment).path):
            match = CHANNEL_PATH.search(path)
            if match:
                return match[1].upper()
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("pass a Stoat channel URL or its 26-character ID")


def user_id(value):
    value = value.strip()
    if re.fullmatch(ULID, value, re.IGNORECASE):
        return value.upper()
    raise argparse.ArgumentTypeError("enter the other person's 26-character Stoat user ID")


def message_reference(value):
    value = value.strip()
    if not value:
        return None, None
    if re.fullmatch(ULID, value, re.IGNORECASE):
        return value.upper(), None
    try:
        url = urlsplit(value)
        paths = (url.path, urlsplit(url.fragment).path)
    except ValueError:
        raise ValueError("Enter a Stoat message link or its 26-character ID.") from None
    for path in paths:
        match = MESSAGE_LINK.search(path)
        if match:
            return match[2].upper(), match[1].upper()
    raise ValueError("Enter a Stoat message link or its 26-character ID.")


def encode_ulid(value):
    characters = []
    for _ in range(26):
        value, digit = divmod(value, 32)
        characters.append(ULID_ALPHABET[digit])
    return "".join(reversed(characters))


def adjacent_ulid(message, step):
    value = 0
    for character in message:
        value = value * 32 + ULID_ALPHABET.index(character)
    value += step
    return encode_ulid(value) if 0 <= value < (1 << 128) else None


def message_range(first, last, channel=None):
    first, first_channel = message_reference(first)
    last, last_channel = message_reference(last)
    if not (first or last):
        raise ValueError("Enter a first or last message.")
    channels = {value for value in (channel, first_channel, last_channel) if value}
    if len(channels) > 1:
        raise ValueError("Message links must belong to the same chat as the export.")
    if first and last and first > last:
        raise ValueError("The first message must be at or before the last message.")
    return ExportRange(
        first=first, stop=adjacent_ulid(last, 1) if last else None,
        linked_channel=first_channel or last_channel,
    )


def date_boundary(value, label, utc, end=False):
    if not DATE_INPUT.fullmatch(value):
        raise ValueError(f"Enter {label} as YYYY-MM-DD or YYYY-MM-DD HH:MM.")
    try:
        stamp = datetime.fromisoformat(value)
        if end and len(value) == 10:
            stamp += timedelta(days=1)
        if utc:
            stamp = stamp.replace(tzinfo=timezone.utc)
        seconds = int(stamp.timestamp())
        alternate = int(stamp.replace(fold=1).timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError(f"Enter a valid {label}.") from None
    if seconds != alternate:
        raise ValueError(f"{label.capitalize()} falls at a clock change. Use UTC for this range.")
    if seconds < 0:
        raise ValueError(f"{label.capitalize()} must be on or after January 1, 1970 UTC.")
    if end and len(value) > 10:
        seconds += 60
    return encode_ulid((seconds * 1000) << 80)


def date_range(start, end, utc=False):
    start, end = start.strip(), end.strip()
    if not (start or end):
        raise ValueError("Enter a start or end date.")
    first = date_boundary(start, "start date", utc) if start else None
    stop = date_boundary(end, "end date", utc, end=True) if end else None
    if first and stop and first >= stop:
        raise ValueError("The start date must be at or before the end date.")
    return ExportRange(first=first, stop=stop)


def latest_range(value):
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count < 1:
        raise ValueError("Enter a positive whole number of messages.")
    return ExportRange(latest=count)


def output_path(value):
    value = value.strip()
    if not value:
        return DEFAULT_OUTPUT.absolute()
    output = Path(value).expanduser()
    if output.name in ("", "..") or value.endswith((os.sep, os.altsep or os.sep)):
        raise ValueError(f"{output} is a folder. Enter a filename.")
    return output.absolute()


def open_output_folder(folder):
    if sys.platform == "win32":
        os.startfile(folder)
        return None
    launcher = "open" if sys.platform == "darwin" else "xdg-open"
    return subprocess.Popen(
        [launcher, str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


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


def sign_in_session(credentials):
    result = session_request("login", {**credentials, "friendly_name": SESSION_NAME})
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


def fetch_history(channel, token, token_header, selection, report, cancel):
    messages, users, nicknames = {}, {}, {}
    # Stoat's cursors are exclusive. The prior ULID keeps the start inclusive.
    after = adjacent_ulid(selection.first, -1) if selection.first else None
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
        for member in page.get("members") or []:
            if member.get("nickname"):
                nicknames.setdefault(member["_id"]["user"], member["nickname"])

        report(f"Fetched {len(messages):,} messages")
        if len(messages) == selection.latest or (selection.first and oldest <= selection.first):
            break
        before = oldest
        if cancel.wait(0.75):
            raise ExportCancelled
    return messages, users, nicknames


def message_time(message_id):
    milliseconds = 0
    for character in message_id[:10]:
        milliseconds = milliseconds * 32 + ULID_ALPHABET.index(character)
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).isoformat(
        timespec="milliseconds"
    )


def author_name(message, users, nicknames):
    user_id = message["author"]
    return nicknames.get(user_id) or users.get(user_id) or user_id


def collect_speakers(messages, users, nicknames, cancel):
    speakers = {}
    for message_id in sorted(messages):
        check_cancelled(cancel)
        message = messages[message_id]
        author = message["author"]
        if author not in speakers:
            speakers[author] = author_name(message, users, nicknames)
    return speakers


def attachment_key(data):
    return data.get("_id"), data["filename"]


def attachment_url(identifier, filename):
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        return None
    if filename in ("", ".", ".."):
        return None
    return f"{FILE_API}/attachments/{identifier}/{quote(filename, safe='')}"


class AttachmentUnavailable(Exception):
    pass


def download_attachment(opener, url, destination, cancel):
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

        with response, destination.open("wb") as output:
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


def prepare_attachments(messages, download_folder, report, cancel):
    keys = dict.fromkeys(
        attachment_key(data)
        for message_id in sorted(messages)
        for data in messages[message_id].get("attachments") or []
    )
    attachments = {}
    opener = None
    if download_folder is not None:
        download_folder.mkdir()
        opener = build_opener(NoRedirect())
    for number, (identifier, filename) in enumerate(keys, 1):
        check_cancelled(cancel)
        url = attachment_url(identifier, filename)
        if download_folder is None:
            attachments[(identifier, filename)] = Attachment(filename, url)
            continue
        report(f"Downloading attachment {number:,} of {len(keys):,}...")
        # Numbering separates duplicate filenames and keeps Windows device names harmless.
        safe_name = Path(re.sub(r"[^\w. -]", "_", filename).strip(" .") or "attachment")
        local_name = f"{number:04d}-{safe_name.stem[:50].rstrip(' .')}{safe_name.suffix[:10]}"
        destination = download_folder / local_name
        try:
            if url is None:
                raise AttachmentUnavailable("missing attachment reference")
            media_type = download_attachment(opener, url, destination, cancel)
        except AttachmentUnavailable as error:
            destination.unlink(missing_ok=True)
            attachments[(identifier, filename)] = Attachment(filename, url, error=str(error))
        else:
            attachments[(identifier, filename)] = Attachment(filename, url, local_name, media_type)
    return attachments


def write_text_attachment(stream, attachment, folder_name):
    stream.write(f"[attachment: {attachment.name}]\n")
    if attachment.local_name:
        stream.write(f"  {folder_name}/{attachment.local_name}\n")
    elif attachment.url:
        stream.write(f"  {attachment.url}\n")
    if attachment.error:
        stream.write(f"  [not downloaded: {attachment.error}]\n")


def write_text(stream, transcript, folder_name, cancel, *, id_label):
    _, messages, users, nicknames, attachments = transcript
    title = id_label or "Stoat chat history"
    stream.write(f"{title} | {len(messages):,} messages | UTC\n\n")
    for message_id in sorted(messages):
        check_cancelled(cancel)
        message = messages[message_id]
        author = author_name(message, users, nicknames)
        stream.write(f"[{message_time(message_id)}] {author}\n")
        for reply_id in message.get("replies") or []:
            target = messages.get(reply_id)
            if target:
                who = author_name(target, users, nicknames)
                stream.write(f"  [reply to {who} at {message_time(reply_id)}]\n")
            else:
                stream.write(f"  [reply to message {reply_id}]\n")
        if message.get("content"):
            stream.write(f"{message['content']}\n")
        if message.get("system"):
            stream.write(f"[system: {message['system']['type']}]\n")
        if attachments:
            for data in message.get("attachments") or []:
                write_text_attachment(stream, attachments[attachment_key(data)], folder_name)
        for embed in message.get("embeds") or []:
            label = embed.get("url") or embed.get("title") or embed.get("type", "unknown")
            stream.write(f"[embed: {label}]\n")
        stream.write("\n")


def write_text_references(stream, transcript, folder_name, cancel, *, id_label):
    _, _, _, _, attachments = transcript
    if id_label:
        stream.write(f"{id_label}\n")
    stream.write(f"Stoat attachment references | {len(attachments):,} attachments\n\n")
    for attachment in attachments.values():
        check_cancelled(cancel)
        write_text_attachment(stream, attachment, folder_name)
        stream.write("\n")
    if not attachments:
        stream.write("No attachments in this export.\n")


CHAT_STYLES = """
:root {
  color-scheme: dark;
  font-family: system-ui, sans-serif;
  --base: #1b242b;
  --sidebar: #131c23;
  --line: #354650;
  --muted: #b0bfc8;
  --accent: #8bdac1;
  background: var(--base);
  color: #e8f0f3;
}
* { box-sizing: border-box; }
body { margin: 0; height: 100vh; height: 100dvh; display: grid; grid-template-columns: 236px minmax(0, 1fr); }
a { color: var(--accent); }
a:focus-visible, main:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
aside { background: var(--sidebar); border-right: 1px solid var(--line); padding: 26px 20px; }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 700; }
.mark { border-radius: 9px; padding: 6px 10px; color: #112e29; background: var(--accent); }
.channel { margin-top: 36px; background: #21333a; padding: 11px 12px; border-radius: 8px; font-weight: 650; }
dl { margin: 24px 0; font-size: .875rem; }
dt { color: var(--muted); margin-top: 14px; }
dd { margin: 5px 0 0; overflow-wrap: anywhere; }
code { font-family: ui-monospace, monospace; font-size: .75rem; }
.chat { min-width: 0; min-height: 0; display: grid; grid-template-rows: auto minmax(0, 1fr); }
.toolbar {
  display: flex; align-items: center; flex-wrap: wrap; justify-content: space-between;
  gap: 8px 20px; padding: 14px 26px; border-bottom: 1px solid var(--line); background: #202c34;
}
.toolbar h1 { margin: 0; font-size: 1.08rem; }
.toolbar p { margin: 5px 0 0; font-size: .82rem; color: var(--muted); }
nav { display: flex; gap: 8px; }
nav a { border: 1px solid #49616d; border-radius: 6px; padding: 5px 11px; font-size: .85rem; text-decoration: none; }
nav a:hover { background: #314752; }
main { overflow: auto; scrollbar-color: #66808c var(--base); outline-offset: -2px; }
.log { max-width: 1080px; margin: 0 auto; padding: 12px 24px 24px; }
.day {
  display: flex; align-items: center; gap: 12px; margin: 18px 0 12px;
  font-size: .81rem; font-weight: 650; color: var(--muted);
}
.day::before, .day::after { content: ""; flex: 1; border-top: 1px solid var(--line); }
.message { display: grid; grid-template-columns: 52px minmax(0, 1fr); gap: 12px; padding: 3px 8px; scroll-margin: 10px; }
.message.group { margin-top: 11px; padding-top: 7px; }
.message:hover { background: #202d35; border-radius: 7px; }
.message:target { outline: 1px solid var(--accent); border-radius: 7px; background: #243c40; }
.avatar {
  width: 38px; height: 38px; margin-left: 6px; display: grid; place-items: center; border-radius: 50%;
  background: #344d69; color: #eff8ff; font-size: .83rem; font-weight: 700; user-select: none;
}
.avatar.c1 { background: #356054; } .avatar.c2 { background: #694a65; } .avatar.c3 { background: #6b5140; }
.body { min-width: 0; overflow-wrap: anywhere; }
.sender { display: flex; flex-wrap: wrap; align-items: baseline; gap: 5px 10px; margin: 0 0 3px; }
time, .row-time, .note { color: var(--muted); font-size: .78rem; }
.row-time { padding-top: 4px; text-align: center; }
.text { margin: 0; white-space: pre-wrap; line-height: 1.48; }
.reply { border-left: 2px solid #526e78; margin: 3px 0 5px; padding-left: 8px; color: var(--muted); font-size: .84rem; }
.attachment { width: fit-content; max-width: 100%; margin: 7px 0 4px; }
.attachment a { display: inline-block; border: 1px solid var(--line); background: #23343d; border-radius: 7px; padding: 6px 10px; text-decoration: none; }
.attachment a:hover { border-color: var(--accent); }
.attachment img, .attachment video { display: block; width: auto; max-width: 100%; max-height: 360px; border-radius: 7px; margin-bottom: 5px; }
.attachment audio { display: block; max-width: 100%; margin-bottom: 5px; }
.note { margin: 4px 0; }
.empty { color: var(--muted); text-align: center; margin: 60px 0; }
@media (max-width: 650px) {
  body { grid-template-columns: minmax(0, 1fr); }
  aside { display: none; }
  .toolbar { padding: 11px 14px; }
  .log { padding-inline: 8px; }
  .message { grid-template-columns: 42px minmax(0, 1fr); gap: 8px; padding-inline: 4px; }
  .avatar { margin-left: 1px; width: 34px; height: 34px; }
}
"""

IMAGE_PREVIEWS = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"}
VIDEO_PREVIEWS = {"video/mp4", "video/webm"}
AUDIO_PREVIEWS = {"audio/mpeg", "audio/mp4", "audio/ogg", "audio/wav", "audio/webm"}


def write_html_attachment(stream, attachment, folder_name):
    name = escape(attachment.name)
    stream.write('<div class="attachment">')
    if attachment.local_name:
        path = f"{quote(folder_name, safe='')}/{quote(attachment.local_name, safe='')}"
        if attachment.media_type in IMAGE_PREVIEWS:
            stream.write(f'<img src="{path}" alt="{name}" loading="lazy">')
        elif attachment.media_type in VIDEO_PREVIEWS:
            stream.write(f'<video controls preload="none" src="{path}"></video>')
        elif attachment.media_type in AUDIO_PREVIEWS:
            stream.write(f'<audio controls preload="none" src="{path}"></audio>')
        stream.write(f'<a href="{path}" download>{name}</a>')
    elif attachment.url:
        stream.write(f'<a href="{escape(attachment.url)}" rel="noreferrer">Original file · {name}</a>')
    else:
        stream.write(f'<span class="note">Attachment · {name}</span>')
    if attachment.error:
        stream.write(f'<p class="note">Download unavailable · {escape(attachment.error)}</p>')
    stream.write("</div>\n")


def start_html(stream, title, summary, sidebar_details):
    stream.write(f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src 'self' file:; media-src 'self' file:; base-uri 'none'; form-action 'none'">
<title>{escape(title)} · Stoat Exporter</title>
<style>{CHAT_STYLES}</style>
</head><body>
<aside aria-label="Export details">
  <div class="brand"><span class="mark" aria-hidden="true">#</span> Stoat Exporter</div>
  <div class="channel">{escape(title)}</div>
  <dl>{sidebar_details}</dl>
</aside>
<div class="chat">
  <header class="toolbar">
    <div><h1>{escape(title)}</h1><p>{escape(summary)}</p></div>
    <nav aria-label="Jump through the export">
      <a href="#first">First</a><a href="#latest">Latest</a>
    </nav>
  </header>
  <main tabindex="0" aria-label="{escape(title)}"><div class="log" id="first">
""")


def close_html(stream):
    stream.write('<div id="latest"></div></div></main></div></body></html>\n')


def write_html_references(stream, transcript, folder_name, cancel):
    _, _, _, _, attachments = transcript
    summary = f"{len(attachments):,} attachments"
    start_html(stream, "Attachment references", summary, f"<dt>References</dt><dd>{len(attachments):,}</dd>")
    if not attachments:
        stream.write('<p class="empty">No attachments in this export.</p>\n')
    for attachment in attachments.values():
        check_cancelled(cancel)
        write_html_attachment(stream, attachment, folder_name)
    close_html(stream)


def write_html(stream, transcript, folder_name, cancel):
    channel, messages, users, nicknames, attachments = transcript
    sidebar_details = f"<dt>Channel ID</dt><dd><code>{escape(channel)}</code></dd>"
    if attachments is not None:
        sidebar_details += f"<dt>Attachments</dt><dd>{len(attachments):,} unique references</dd>"
    start_html(stream, "Chat history", f"{len(messages):,} messages · UTC", sidebar_details)
    if not messages:
        stream.write('<p class="empty">No messages in this export.</p>\n')
    previous_author = None
    previous_time = None
    for message_id in sorted(messages):
        check_cancelled(cancel)
        message = messages[message_id]
        stamp = datetime.fromisoformat(message_time(message_id))
        same_day = previous_time is not None and stamp.date() == previous_time.date()
        if not same_day:
            day_label = stamp.strftime("%a, %b %d, %Y")
            stream.write(f'<h2 class="day">{day_label}</h2>\n')
        author = author_name(message, users, nicknames)
        group = (
            not same_day or message["author"] != previous_author
            or stamp - previous_time > timedelta(minutes=5) or message.get("replies")
        )
        previous_author, previous_time = message["author"], stamp
        timestamp = f'<time datetime="{stamp.isoformat()}" title="{stamp.isoformat()}">{stamp:%H:%M}</time>'
        css_class = "message group" if group else "message"
        stream.write(f'<article class="{css_class}" id="message-{escape(message_id)}">')
        if group:
            initials = "".join(word[0] for word in author.split()[:2]).upper() or "?"
            color = sum(map(ord, message["author"])) % 4
            stream.write(f'<div class="avatar c{color}" aria-hidden="true">{escape(initials)}</div>')
            stream.write(f'<div class="body"><div class="sender"><strong>{escape(author)}</strong>{timestamp}</div>')
        else:
            stream.write(f'<div class="row-time">{timestamp}</div><div class="body">')
        for reply_id in message.get("replies") or []:
            target = messages.get(reply_id)
            if target:
                who = escape(author_name(target, users, nicknames))
                stream.write(f'<div class="reply">Reply to <a href="#message-{escape(reply_id)}">{who}</a></div>')
            else:
                stream.write(f'<div class="reply">Reply to message {escape(reply_id)}</div>')
        if message.get("content"):
            stream.write(f'<p class="text">{escape(message["content"])}</p>')
        if message.get("system"):
            stream.write(f'<p class="note">System · {escape(message["system"]["type"])}</p>')
        if attachments:
            for data in message.get("attachments") or []:
                write_html_attachment(stream, attachments[attachment_key(data)], folder_name)
        for embed in message.get("embeds") or []:
            label = embed.get("url") or embed.get("title") or embed.get("type", "unknown")
            stream.write(f'<p class="note">Embed · {escape(label)}</p>')
        stream.write("</div></article>\n")
    close_html(stream)


def install_export(documents, attachment_source, attachment_folder, cancel):
    """Publish a complete export without replacing another file or folder."""
    linked = []
    folder_created = False
    try:
        if attachment_folder is not None:
            attachment_folder.mkdir(mode=0o700)
            folder_created = True
            documents = [
                (source, attachment_folder / source.name) for source in attachment_source.iterdir()
            ] + documents
        for source, destination in documents:
            check_cancelled(cancel)
            os.link(source, destination)
            linked.append(destination)
    except BaseException:
        for path in reversed(linked):
            path.unlink(missing_ok=True)
        if folder_created:
            attachment_folder.rmdir()
        raise


def write_export(
    output, channel, messages, users, nicknames, report, cancel, *,
    export_format, download, contents="both", include_text_id=None, dm_user=None,
):
    check_cancelled(cancel)
    output.parent.mkdir(parents=True, exist_ok=True)
    include_attachments = contents != "text"
    download = download and include_attachments
    attachments_only = contents == "attachments"
    text_suffix = output.suffix
    if not text_suffix or text_suffix.lower() in (".html", ".htm"):
        text_suffix = ".txt"
    # Command-line callers keep the existing headers unless an option is supplied.
    if include_text_id is None:
        include_text_id = not attachments_only
    id_label = None
    if include_text_id:
        id_label = f"Stoat channel {channel}" if dm_user is None else f"Stoat DM with user {dm_user}"
    text_writer = partial(write_text_references if attachments_only else write_text, id_label=id_label)
    html_writer = write_html_references if attachments_only else write_html
    writers = {
        "text": [(text_suffix, text_writer)],
        "html": [(".html", html_writer)],
        "both": [(".txt", text_writer), (".html", html_writer)],
    }[export_format]
    if attachments_only and download:
        writers = []
    with tempfile.TemporaryDirectory(prefix=".stoat-export-", dir=output.parent) as directory:
        staging = Path(directory)
        attachment_source = staging / "attachments" if download else None
        attachments = prepare_attachments(messages, attachment_source, report, cancel) if include_attachments else None
        transcript = channel, messages, users, nicknames, attachments
        attachment_count = len(attachments) if attachments is not None else 0
        unavailable = sum(attachment.error is not None for attachment in (attachments or {}).values())
        if not writers:
            report("Saving attachments...")
        elif attachments_only:
            report("Writing attachment references...")
        else:
            report("Writing transcript...")
        for number in count(1):
            check_cancelled(cancel)
            stem = output.stem if number == 1 else f"{output.stem}_{number}"
            paths = tuple(output.with_name(stem + suffix) for suffix, _ in writers)
            folder = output.with_name(stem) if download else None
            targets = (*paths, folder) if folder is not None else paths
            if any(os.path.lexists(path) for path in targets):
                continue
            documents = []
            for index, ((_, writer), path) in enumerate(zip(writers, paths)):
                source = staging / f"transcript-{index}"
                with source.open("w", encoding="utf-8") as stream:
                    writer(stream, transcript, stem, cancel)
                source.chmod(0o600)
                documents.append((source, path))
            try:
                install_export(documents, attachment_source, folder, cancel)
            except FileExistsError:
                continue
            return SavedExport(paths, folder, unavailable, attachment_count - unavailable)


def fetch_chat(channel, token, token_header, selection, report, cancel, *, dm_user=None):
    if dm_user is not None:
        if token_header != SESSION_TOKEN:
            raise RuntimeError("Looking up a DM by user ID requires a Stoat session token.")
        report("Finding direct message chat...")
        channel = resolve_dm_channel(dm_user, token, cancel)
    if selection.linked_channel is not None and selection.linked_channel != channel:
        raise RuntimeError("Message links must belong to the same chat as the export.")
    messages, users, nicknames = fetch_history(
        channel, token, token_header, selection, report, cancel
    )
    return channel, messages, users, nicknames


def export(
    channel, token, token_header, selection, output, report, cancel, *,
    dm_user=None, export_format="text", download=False, contents="both",
    include_text_id=None, select_speakers=None,
):
    channel, messages, users, nicknames = fetch_chat(
        channel, token, token_header, selection, report, cancel, dm_user=dm_user,
    )
    if select_speakers is not None and contents != "attachments":
        speakers = collect_speakers(messages, users, nicknames, cancel)
        selected = set(select_speakers(speakers))
        missing = len(selected - speakers.keys())
        if missing:
            report(f"Selected user IDs with no messages in this range: {missing:,}")
        authors = (author for author in speakers if author in selected)
        aliases = {author: f"anonymized chatter #{index}" for index, author in enumerate(authors, 1)}
        nicknames = nicknames | aliases
    saved = write_export(
        output, channel, messages, users, nicknames, report, cancel,
        export_format=export_format, download=download, contents=contents,
        include_text_id=include_text_id, dm_user=dm_user if include_text_id else None,
    )
    return len(messages), saved


def export_error(error):
    if isinstance(error, (AttributeError, IndexError, KeyError, TypeError, ValueError)):
        return "Stoat returned an unexpected response."
    return str(error)


EXPORT_ERRORS = (
    OSError, RuntimeError, HTTPException, AttributeError, IndexError, KeyError, TypeError, ValueError,
)


def ask_secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise RuntimeError("Could not read a hidden value in this terminal.") from None


def terminal_sign_in():
    print("Stoat email: ", end="", file=sys.stderr, flush=True)
    email = input().strip()
    password = ask_secret("Stoat password: ")
    if not email or not password:
        raise RuntimeError("Enter your Stoat email and password.")
    session = sign_in_session({"email": email, "password": password})
    if not isinstance(session, SignInChallenge):
        return session
    method = session.methods[0]
    if len(session.methods) > 1:
        choices = {str(number): name for number, name in enumerate(session.methods, 1)}
        for number, name in choices.items():
            print(f"  {number}. {MFA_METHODS[name][0]}", file=sys.stderr)
        print("Verification method: ", end="", file=sys.stderr, flush=True)
        method = choices.get(input().strip())
        if method is None:
            raise RuntimeError("Choose one of the listed verification methods.")
    label, key = MFA_METHODS[method]
    value = ask_secret(f"{label}: ")
    if key != "password":
        value = value.strip()
    if not value:
        raise RuntimeError("Enter the verification response.")
    verified = sign_in_session({"mfa_ticket": session.ticket, "mfa_response": {key: value}})
    if isinstance(verified, SignInChallenge):
        raise RuntimeError("Stoat requested verification again. Start a new sign-in attempt.")
    return verified


def cli_token(args):
    env_name = "STOAT_BOT_TOKEN" if args.bot else "STOAT_SESSION_TOKEN"
    if args.token_file is not None:
        token = args.token_file.expanduser().read_text(encoding="utf-8")
    elif env_name in os.environ:
        token = os.environ[env_name]
    elif not args.non_interactive and sys.stdin.isatty():
        token = ask_secret("Stoat bot token: " if args.bot else "Stoat session token: ")
    else:
        raise ValueError(f"Set {env_name} or pass --token-file.")
    return validate_token(token)


def review_speakers(speakers):
    if not speakers:
        return ()
    names = {
        author: "".join(character if character.isprintable() else " " for character in name).strip() or author
        for author, name in speakers.items()
    }
    occurrences = Counter(names.values())
    total = len(names)
    noun = "speaker" if total == 1 else "speakers"
    print(f"{total:,} distinct {noun}", file=sys.stderr)
    numbered = dict(enumerate(names, 1))
    for number, author in numbered.items():
        name = names[author]
        label = f"{name} ({author})" if occurrences[name] > 1 else name
        print(f"  {number}. {label}", file=sys.stderr)
    print("Only author and reply labels change. Message text and attachments may still identify people.", file=sys.stderr)
    while True:
        print("Choose speaker numbers (spaces or commas), 'all', or 'cancel'. Enter alone saves as-is: ",
              end="", file=sys.stderr, flush=True)
        choice = input().strip().lower()
        if choice == "all":
            return speakers.keys()
        if choice == "cancel":
            raise ExportCancelled
        if not choice:
            return ()
        try:
            return [numbered[int(part)] for part in re.split(r"[\s,]+", choice)]
        except (ValueError, KeyError):
            print("Choose numbers from the list.", file=sys.stderr)


class CliParser(argparse.ArgumentParser):
    json_output = False

    def error(self, message):
        if self.json_output:
            print(json.dumps({"ok": False, "error": message}))
            self.exit(2, f"{self.prog}: error: {message}\n")
        super().error(message)


def build_parser():
    parser = CliParser(
        description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 stoat_export_cli.py CHANNEL_ID --latest 100\n"
            "  python3 stoat_export_cli.py --dm-user USER_ID --sign-in --format html\n"
            "  python3 stoat_export_cli.py CHANNEL_ID --bot --non-interactive --json\n"
            "  python3 stoat_export_cli.py CHANNEL_ID --review-speakers --no-include-text-id\n"
            "\n"
            "Token lookup uses --token-file, then the matching environment variable,\n"
            "then a hidden prompt in a terminal. Set STOAT_SESSION_TOKEN for a session\n"
            "or STOAT_BOT_TOKEN with --bot. --sign-in starts a temporary user session."
        ),
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("channel", nargs="?", type=channel_id, help="Stoat channel or DM link or ID")
    target.add_argument("--dm-user", type=user_id, metavar="USER_ID", help="find an existing one-to-one DM by recipient user ID")
    parser.add_argument("-o", "--output", default="", help=f"output path (default: {DEFAULT_OUTPUT})")
    parser.add_argument("--format", choices=tuple(FORMAT_CHOICES.values()), default="text",
                        help="output format (default: text)")
    parser.add_argument("--contents", choices=tuple(CONTENT_CHOICES.values()), default="both",
                        help="export chat text, attachments, or both (default: both)")
    parser.add_argument("--attachments", choices=("references", "download"), default="references",
                        help="keep attachment links or download the files (default: references)")
    parser.add_argument("--include-text-id", action=argparse.BooleanOptionalAction, default=None,
                        help="include or omit the channel or recipient user ID in text exports")
    speakers = parser.add_mutually_exclusive_group()
    speakers.add_argument("--review-speakers", action="store_true",
                          help="list distinct speakers and choose whose names to anonymize before saving")
    speakers.add_argument("--anonymize-user", action="append", type=user_id, metavar="USER_ID",
                          help="anonymize a speaker by user ID (repeat for more speakers)")
    speakers.add_argument("--anonymize-all", action="store_true", help="anonymize every speaker")
    parser.add_argument("--open-output-folder", action="store_true",
                        help="open the saved export's folder in your desktop file manager")
    parser.add_argument("--json", action="store_true", help="emit an export result as JSON on stdout")
    parser.add_argument("--bot", action="store_true", help="authenticate with a bot token")
    parser.add_argument("--non-interactive", action="store_true", help="run without prompts")
    credentials = parser.add_mutually_exclusive_group()
    credentials.add_argument("--token-file", type=Path, metavar="PATH",
                             help="read one session or bot token from a file")
    credentials.add_argument("--sign-in", action="store_true",
                             help="sign in interactively with email, password and verification")
    parser.add_argument("--latest", metavar="N", help="export the most recent N messages")
    parser.add_argument("--start-date", help="inclusive start, YYYY-MM-DD or 'YYYY-MM-DD HH:MM'")
    parser.add_argument("--end-date", help="inclusive end, YYYY-MM-DD or 'YYYY-MM-DD HH:MM'")
    parser.add_argument("--utc", action="store_true", help="interpret date inputs in UTC")
    parser.add_argument("--first-message", help="inclusive first message link or ID")
    parser.add_argument("--last-message", help="inclusive last message link or ID")
    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    if not argv:
        parser.print_help()
        return 0
    options = argv[:argv.index("--")] if "--" in argv else argv
    parser.json_output = "--json" in options
    args = parser.parse_args(argv)
    if args.dm_user and args.bot:
        parser.error("--dm-user requires a Stoat session token")
    if args.sign_in:
        if args.bot:
            parser.error("--sign-in is for user accounts. Use a bot token with --bot.")
        if args.non_interactive or not sys.stdin.isatty():
            parser.error("--sign-in requires an interactive terminal")
    select_speakers = None
    if args.review_speakers and args.contents != "attachments":
        if args.non_interactive or not sys.stdin.isatty():
            parser.error("--review-speakers requires an interactive terminal. Use --anonymize-user or --anonymize-all.")
        select_speakers = review_speakers
    elif args.anonymize_all:
        select_speakers = dict.keys
    elif args.anonymize_user:
        select_speakers = lambda _: args.anonymize_user
    by_date = args.start_date is not None or args.end_date is not None
    by_message = args.first_message is not None or args.last_message is not None
    if sum((args.latest is not None, by_date, by_message)) > 1:
        parser.error("choose one range type: latest, dates, or message links/IDs")
    try:
        output = output_path(args.output)
        if by_date:
            selection = date_range(args.start_date or "", args.end_date or "", args.utc)
        elif by_message:
            selection = message_range(args.first_message or "", args.last_message or "", args.channel)
        elif args.latest is not None:
            selection = latest_range(args.latest)
        else:
            selection = ExportRange()
    except (OSError, RuntimeError, ValueError) as error:
        parser.error(str(error))

    token_header = BOT_TOKEN if args.bot else SESSION_TOKEN
    token = None
    try:
        if args.sign_in:
            token = terminal_sign_in()
        else:
            try:
                token = cli_token(args)
            except (OSError, RuntimeError, ValueError) as error:
                parser.error(str(error))
        total, saved = export(
            args.channel, token, token_header, selection, output,
            lambda message: print(message, file=sys.stderr), Event(), dm_user=args.dm_user,
            export_format=args.format, download=args.attachments == "download", contents=args.contents,
            include_text_id=args.include_text_id, select_speakers=select_speakers,
        )
    except EXPORT_ERRORS as error:
        message = export_error(error)
        if args.json:
            print(json.dumps({"ok": False, "error": message}))
        print(f"Export failed: {message}", file=sys.stderr)
        return 1
    except (EOFError, ExportCancelled, KeyboardInterrupt):
        if args.json:
            print(json.dumps({"ok": False, "error": "Export cancelled."}))
        print("\nExport cancelled.", file=sys.stderr)
        return 130
    finally:
        if args.sign_in and token is not None:
            try:
                session_request("logout", token=token)
            except (RuntimeError, KeyboardInterrupt) as error:
                print(f"Could not sign out of the temporary Stoat session. {error}", file=sys.stderr)

    paths = [str(path) for path in saved.paths]
    if args.json:
        print(json.dumps({
            "ok": True,
            "message_count": total,
            "output_files": paths,
            "attachment_folder": str(saved.attachment_folder) if saved.attachment_folder else None,
            "attachment_count": saved.attachment_count,
            "attachment_download_failures": saved.unavailable,
        }))
    else:
        if paths:
            summary = (
                f"{saved.attachment_count:,} attachment references"
                if args.contents == "attachments" else f"{total:,} messages"
            )
            print(f"Saved {summary} to: {', '.join(paths)}")
        if saved.attachment_folder:
            if paths:
                print(f"Attachment folder: {saved.attachment_folder}")
            else:
                print(f"Saved {saved.attachment_count:,} files to: {saved.attachment_folder}")
    if saved.unavailable:
        details = " See the transcript for details." if saved.paths else ""
        print(f"{saved.unavailable:,} attachment downloads failed.{details}", file=sys.stderr)
    if args.open_output_folder:
        try:
            process = open_output_folder(output.parent)
            if process is not None and process.wait(timeout=1) != 0:
                print(f"Could not open the output folder {output.parent} in a file manager.", file=sys.stderr)
        except subprocess.TimeoutExpired:
            pass  # Some file managers keep the launcher running while the window is open.
        except OSError as error:
            print(f"Could not open the output folder {output.parent}. {error}", file=sys.stderr)
    return 0


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
