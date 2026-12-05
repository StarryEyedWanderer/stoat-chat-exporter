#!/usr/bin/env python3
"""Export Stoat channel or DM history to text or HTML. Run without arguments to open the app."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from html import escape
from http.client import HTTPException
from itertools import count
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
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
SESSION_NAME = "Stoat Exporter"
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
    folder.mkdir(parents=True, exist_ok=True)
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
):
    channel, messages, users, nicknames = fetch_chat(
        channel, token, token_header, selection, report, cancel, dm_user=dm_user,
    )
    saved = write_export(
        output, channel, messages, users, nicknames, report, cancel,
        export_format=export_format, download=download, contents=contents,
    )
    return len(messages), saved


def export_error(error):
    if isinstance(error, (AttributeError, IndexError, KeyError, TypeError, ValueError)):
        return "Stoat returned an unexpected response."
    return str(error)


EXPORT_ERRORS = (
    OSError, RuntimeError, HTTPException, AttributeError, IndexError, KeyError, TypeError, ValueError,
)


def launch_gui():
    try:
        import tkinter as tk
        from tkinter import filedialog, font, messagebox, simpledialog, ttk
    except ImportError:
        print("Tkinter is required for the desktop app. Run with --help for CLI usage.", file=sys.stderr)
        return 1

    try:
        root = tk.Tk()
    except tk.TclError:
        print("Could not open a desktop window. Run with --help for CLI usage.", file=sys.stderr)
        return 1

    root.title(SESSION_NAME)
    root.configure(background="#eef2f4")
    style = ttk.Style(root)
    style.theme_use("clam")
    canvas, surface, ink, muted, border = "#eef2f4", "#ffffff", "#172831", "#4d6370", "#c5d3d8"
    accent = "#12695d"
    default_font = font.nametofont("TkDefaultFont")
    if "Inter" in font.families(root):
        default_font.configure(family="Inter")
    title_font = default_font.copy()
    title_font.configure(size=26, weight="bold")
    section_font = default_font.copy()
    section_font.configure(size=11, weight="bold")
    style.configure(".", font=default_font)
    style.configure("TFrame", background=canvas)
    style.configure("TLabel", background=canvas, foreground=ink)
    style.configure("Title.TLabel", font=title_font)
    style.configure("Status.TLabel", foreground=muted)
    style.configure("Card.TFrame", background=surface)
    style.configure("Card.TLabel", background=surface, foreground=ink)
    style.map("Card.TLabel", background=[("disabled", surface)], foreground=[("disabled", "#697d87")])
    style.configure("Section.TLabel", background=surface, foreground=ink, font=section_font)
    style.configure("Hint.TLabel", background=surface, foreground=muted)
    style.map("Hint.TLabel", background=[("disabled", surface)], foreground=[("disabled", "#697d87")])
    style.configure("Card.TCheckbutton", background=surface, foreground=ink)
    style.map("Card.TCheckbutton", background=[("active", surface)], foreground=[("disabled", "#697d87")])
    style.configure("TEntry", padding=(6, 3), bordercolor=border, lightcolor=border, darkcolor=border)
    style.map(
        "TEntry", bordercolor=[("focus", accent)],
        fieldbackground=[("disabled", "#edf1f3")], foreground=[("disabled", "#697d87")],
    )
    style.configure("TButton", padding=(11, 5))
    style.configure("Choice.Toolbutton", padding=(9, 4), background="#edf1f3", foreground=ink, bordercolor=border)
    style.map(
        "Choice.Toolbutton",
        background=[("disabled", "selected", "#c2d8d3"), ("disabled", "#eef2f4"),
                    ("selected", accent), ("active", "#dcece8")],
        foreground=[("disabled", "#566b76"), ("selected", surface)],
        bordercolor=[("focus", "#189381"), ("selected", accent)],
    )
    style.configure("Export.TButton", foreground=surface, background=accent)
    style.map("Export.TButton", foreground=[("disabled", muted)],
              background=[("disabled", "#d9e1e4"), ("active", "#0e5149")])
    style.configure("Horizontal.TProgressbar", background=accent, troughcolor="#d9e1e4")

    def choice_buttons(parent, variable, choices, card_surface=False):
        group = ttk.Frame(parent, style="Card.TFrame" if card_surface else "TFrame")
        buttons = {}
        for column, value in enumerate(choices):
            button = ttk.Radiobutton(
                group, text=value, value=value, variable=variable, style="Choice.Toolbutton",
            )
            button.grid(row=0, column=column, padx=(0 if column == 0 else 5, 0), sticky="w")
            buttons[value] = button
        return group, buttons

    class SignInDialog(simpledialog.Dialog):
        def __init__(self, challenge=None):
            self.challenge = challenge
            title = "Verify Stoat sign-in" if challenge else "Sign in to Stoat"
            super().__init__(root, title)

        def body(self, frame):
            self.configure(background=canvas)
            self.resizable(False, False)
            frame.configure(background=canvas, padx=12, pady=8)
            if self.challenge:
                self.methods = dict(MFA_METHODS[method] for method in self.challenge.methods)
                ttk.Label(frame, text="Verification method").grid(row=0, column=0, sticky="w", padx=(0, 12))
                self.method = tk.StringVar(master=self, value=next(iter(self.methods)))
                group, _ = choice_buttons(frame, self.method, self.methods)
                group.grid(row=0, column=1, sticky="w", pady=4)
                label = "Code or password" if "password" in self.methods.values() else "Verification code"
            else:
                ttk.Label(frame, text="Email").grid(row=0, column=0, sticky="w", padx=(0, 12))
                self.email = ttk.Entry(frame, width=32)
                self.email.grid(row=0, column=1, sticky="ew", pady=4)
                label = "Password"
            ttk.Label(frame, text=label).grid(row=1, column=0, sticky="w", padx=(0, 12))
            self.secret = ttk.Entry(frame, show="*", exportselection=False, width=32)
            self.secret.grid(row=1, column=1, sticky="ew", pady=4)
            return self.secret if self.challenge else self.email

        def buttonbox(self):
            buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
            buttons.pack(anchor="e")
            ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="left", padx=(0, 8))
            ttk.Button(
                buttons, text="Verify" if self.challenge else "Sign in",
                command=self.ok, style="Export.TButton", default="active",
            ).pack(side="left")
            self.bind("<Return>", self.ok)
            self.bind("<Escape>", self.cancel)

        def validate(self):
            secret = self.secret.get()
            if self.challenge:
                key = self.methods[self.method.get()]
                value = secret if key == "password" else secret.strip()
                if not value:
                    messagebox.showerror("Verification required", "Enter the verification code or password.", parent=self)
                    return False
                self.result = {"mfa_ticket": self.challenge.ticket, "mfa_response": {key: value}}
            else:
                email = self.email.get().strip()
                if not email or not secret:
                    messagebox.showerror("Sign-in details required", "Enter your Stoat email and password.", parent=self)
                    return False
                self.result = {"email": email, "password": secret}
            self.secret.delete(0, "end")
            return True

    class SpeakerDialog(simpledialog.Dialog):
        def __init__(self, speakers):
            self.speakers = speakers
            self.selected = {}
            super().__init__(root, "Anonymize speaker names")

        def body(self, frame):
            self.configure(background=canvas)
            self.resizable(False, False)
            frame.configure(background=canvas, padx=12, pady=8)
            total = len(self.speakers)
            noun = "speaker" if total == 1 else "speakers"
            ttk.Label(frame, text=f"{total:,} distinct {noun}", font=section_font).pack(anchor="w")
            ttk.Label(frame, text="Tick the speakers whose names you want to replace.").pack(anchor="w", pady=(4, 8))

            actions = ttk.Frame(frame)
            actions.pack(fill="x", pady=(0, 5))
            select_all = ttk.Button(actions, text="Select all", command=lambda: self.select_all(True))
            select_all.pack(side="left", padx=(0, 5))
            ttk.Button(actions, text="Clear selection", command=lambda: self.select_all(False)).pack(side="left")

            choices = ttk.Frame(frame)
            choices.pack(fill="x")
            view = tk.Canvas(choices, width=460, height=220, background=surface, highlightthickness=0)
            scrollbar = ttk.Scrollbar(choices, orient="vertical", command=view.yview)
            view.configure(yscrollcommand=scrollbar.set, yscrollincrement=18)
            view.pack(side="left")
            scrollbar.pack(side="right", fill="y")
            items = ttk.Frame(view, style="Card.TFrame")
            view.create_window(0, 0, width=460, window=items, anchor="nw")
            items.bind("<Configure>", lambda _: view.configure(scrollregion=view.bbox("all")))

            def scroll(event):
                up = event.num == 4 or (event.num != 5 and event.delta > 0)
                view.yview_scroll(-2 if up else 2, "units")

            def reveal_choice(event):
                top = view.canvasy(0)
                y = event.widget.winfo_y()
                bottom = y + event.widget.winfo_height()
                if y < top:
                    view.yview_moveto(y / items.winfo_height())
                elif bottom > top + view.winfo_height():
                    view.yview_moveto((bottom - view.winfo_height() + 18) / items.winfo_height())

            self.bind("<MouseWheel>", scroll)
            self.bind("<Button-4>", scroll)
            self.bind("<Button-5>", scroll)
            names = {author: " ".join(name.split()) or author for author, name in self.speakers.items()}
            occurrences = Counter(names.values())
            for author, name in names.items():
                label = name if occurrences[name] == 1 else f"{name} ({author})"
                selected = tk.BooleanVar(master=self, value=False)
                self.selected[author] = selected
                checkbox = tk.Checkbutton(
                    items, text=label, variable=selected, anchor="w", justify="left", wraplength=420,
                    font=default_font, background=surface, foreground=ink, activebackground=surface,
                    activeforeground=ink, selectcolor=surface, highlightbackground=surface, highlightcolor=accent,
                )
                checkbox.pack(fill="x", padx=5)
                checkbox.bind("<FocusIn>", reveal_choice)

            ttk.Label(
                frame, text="Only author and reply labels change. Message text and attachments may still identify people.",
                wraplength=460, style="Status.TLabel",
            ).pack(anchor="w", pady=(8, 0))
            return select_all

        def select_all(self, value):
            for selected in self.selected.values():
                selected.set(value)

        def buttonbox(self):
            buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
            buttons.pack(anchor="e")
            ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="left", padx=(0, 8))
            ttk.Button(
                buttons, text="Save export", command=self.ok, style="Export.TButton",
            ).pack(side="left")
            self.bind("<Escape>", self.cancel)

        def apply(self):
            authors = (author for author, selected in self.selected.items() if selected.get())
            self.result = {author: f"anonymized chatter #{index}" for index, author in enumerate(authors, 1)}

    outer = ttk.Frame(root, padding=(24, 14))
    outer.pack(fill="both", expand=True)
    outer.columnconfigure(0, weight=1)
    ttk.Label(outer, text="Stoat Exporter", style="Title.TLabel").grid(
        row=0, column=0, sticky="w", pady=(0, 10)
    )

    label_width = default_font.measure("Number of messages") + 12

    def card(row, title):
        frame = ttk.Frame(outer, padding=(16, 9), style="Card.TFrame")
        frame.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        frame.columnconfigure(0, minsize=label_width)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text=title, style="Section.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 6)
        )
        return frame

    controls = []

    def field_label(frame, row, label, enabled_when=None, column=0):
        widget = ttk.Label(frame, text=label, style="Card.TLabel")
        widget.grid(row=row, column=column, sticky="w", padx=(12 if column else 0, 9), pady=2)
        controls.append((widget, enabled_when))

    def entry(frame, row, label, variable, enabled_when=None, column=0, **options):
        field_label(frame, row, label, enabled_when, column)
        field = ttk.Entry(frame, textvariable=variable, width=18, **options)
        field.grid(row=row, column=column + 1, sticky="ew", pady=2)
        controls.append((field, enabled_when))
        return field

    def choice_row(frame, row, label, variable, choices, enabled_when=None):
        field_label(frame, row, label, enabled_when)
        group, buttons = choice_buttons(frame, variable, choices, card_surface=True)
        group.grid(row=row, column=1, columnspan=2, sticky="w", pady=2)
        controls.extend((button, enabled_when) for button in buttons.values())
        return buttons

    connection = card(1, "Connection")
    channel_mode, dm_mode = "Channel or chat link", "Direct message"
    target_mode = tk.StringVar(value=channel_mode)
    target_value = tk.StringVar()
    recipient_value = tk.StringVar()
    token_kind = tk.StringVar(value="Session")

    def channel_selected():
        return target_mode.get() == channel_mode

    def dm_selected():
        return target_mode.get() == dm_mode

    def session_selected():
        return token_kind.get() == "Session"

    def bot_selected():
        return token_kind.get() == "Bot"

    choice_row(connection, 1, "Chat type", target_mode, (channel_mode, dm_mode))
    target_fields = ttk.Frame(connection, style="Card.TFrame")
    target_fields.grid(row=2, column=0, columnspan=3, sticky="ew")
    target_fields.columnconfigure(0, minsize=label_width)
    target_fields.columnconfigure((1, 3), weight=1, uniform="chat-fields")
    target_field = entry(target_fields, 0, "Chat link or ID", target_value, channel_selected)
    entry(target_fields, 0, "Recipient user ID", recipient_value, dm_selected, column=2)
    token_buttons = choice_row(connection, 3, "Token type", token_kind, ("Session", "Bot"))

    def token_row(row, label, enabled_when):
        value = tk.StringVar()
        visible = tk.BooleanVar()
        field = entry(connection, row, label, value, enabled_when, show="*", exportselection=False)
        visible.trace_add("write", lambda *_: field.configure(show="" if visible.get() else "*"))
        actions = ttk.Frame(connection, style="Card.TFrame")
        actions.grid(row=row, column=2, sticky="w", padx=(9, 0))
        reveal = ttk.Checkbutton(actions, text="Show", variable=visible, style="Card.TCheckbutton")
        reveal.grid(row=0, column=0, sticky="w")
        controls.append((reveal, enabled_when))
        return value, visible, actions

    session_token, session_visible, session_actions = token_row(4, "Session token", session_selected)
    bot_token, bot_visible, _ = token_row(5, "Bot token", bot_selected)

    selection_card = card(2, "Message range")
    latest_mode, date_mode, message_mode, all_mode = (
        "Latest N messages", "Date and time", "First / last message", "All history"
    )
    mode = tk.StringVar(value=latest_mode)
    choice_row(selection_card, 1, "Export", mode, (latest_mode, date_mode, message_mode, all_mode))

    def latest_selected():
        return mode.get() == latest_mode

    def date_selected():
        return mode.get() == date_mode

    def message_selected():
        return mode.get() == message_mode

    count = tk.StringVar(value="100")
    entry(selection_card, 2, "Number of messages", count, latest_selected)
    details = ttk.Frame(selection_card, style="Card.TFrame")
    details.grid(row=3, column=0, columnspan=3, sticky="ew")
    details.columnconfigure(0, minsize=label_width)
    details.columnconfigure((1, 3), weight=1, uniform="range-fields")

    start_date, end_date = tk.StringVar(), tk.StringVar()
    date_zone = tk.StringVar(value="Local time")
    entry(details, 0, "Start date / time", start_date, date_selected)
    entry(details, 0, "End date / time", end_date, date_selected, column=2)
    choice_row(details, 1, "Time zone", date_zone, ("Local time", "UTC"), date_selected)
    first_message, last_message = tk.StringVar(), tk.StringVar()
    entry(details, 3, "First message", first_message, message_selected)
    entry(details, 3, "Last message", last_message, message_selected, column=2)
    for row, hint, enabled_when in (
        (2, "YYYY-MM-DD or YYYY-MM-DD HH:MM. Either endpoint may be blank.", date_selected),
        (4, "Paste message links or IDs. Either endpoint may be blank.", message_selected),
    ):
        widget = ttk.Label(details, text=hint, style="Hint.TLabel")
        widget.grid(row=row, column=1, columnspan=3, sticky="w", pady=(2, 5))
        controls.append((widget, enabled_when))

    destination = card(3, "Output")
    output_format = tk.StringVar(value="Raw text")
    output_contents = tk.StringVar(value="Both")
    attachment_mode = tk.StringVar(value="References only")
    review_names = tk.BooleanVar(value=False)
    include_text_id = tk.BooleanVar(value=False)

    def attachments_enabled():
        return output_contents.get() != "Text"

    def format_enabled():
        return output_contents.get() != "Attachments" or attachment_mode.get() != "Download files"

    def transcript_enabled():
        return output_contents.get() != "Attachments"

    def text_output_enabled():
        return format_enabled() and output_format.get() != "HTML"

    choice_row(destination, 1, "Format", output_format, FORMAT_CHOICES, format_enabled)
    choice_row(destination, 2, "Contents", output_contents, CONTENT_CHOICES)
    choice_row(destination, 3, "Attachments", attachment_mode,
               ("References only", "Download files"), attachments_enabled)
    output_value = tk.StringVar(value=str(DEFAULT_OUTPUT.with_suffix("")))
    entry(destination, 4, "Output path", output_value)
    speaker_review = ttk.Checkbutton(
        destination, text="Choose which speakers to anonymize before saving",
        variable=review_names, style="Card.TCheckbutton",
    )
    speaker_review.grid(row=5, column=1, columnspan=2, sticky="w", pady=(4, 0))
    controls.append((speaker_review, transcript_enabled))
    text_id_checkbox = ttk.Checkbutton(
        destination, text="Show channel or user ID in text exports",
        variable=include_text_id, style="Card.TCheckbutton",
    )
    text_id_checkbox.grid(row=6, column=1, columnspan=2, sticky="w")
    controls.append((text_id_checkbox, text_output_enabled))

    def browse():
        try:
            current = output_path(output_value.get())
        except (OSError, RuntimeError, ValueError):
            current = DEFAULT_OUTPUT.absolute()
        html_only = output_format.get() == "HTML"
        suffix = (".html" if html_only else ".txt") if format_enabled() else ""
        filetypes = [("All files", "*")]
        if suffix:
            filetypes.insert(0, ("HTML transcript", "*.html") if html_only else ("Text transcript", "*.txt"))
        chosen = filedialog.asksaveasfilename(
            parent=root, title="Choose export name", initialfile=current.with_suffix(suffix).name,
            initialdir=current.parent if current.parent.is_dir() else Path.cwd(),
            defaultextension=suffix, filetypes=filetypes, confirmoverwrite=False,
        )
        if chosen:
            output_value.set(chosen)

    def show_output_folder():
        title = "Could not open output folder"
        try:
            folder = output_path(output_value.get()).parent
            process = open_output_folder(folder)
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror(title, str(error), parent=root)
            return

        def check_folder_opener():
            result = process.poll()
            if result is None:
                root.after(1000, check_folder_opener)
            elif result != 0:
                messagebox.showerror(title, f"Open this folder in your file manager:\n\n{folder}", parent=root)

        if process is not None:
            root.after(150, check_folder_opener)

    output_actions = ttk.Frame(destination, style="Card.TFrame")
    output_actions.grid(row=4, column=2, padx=(9, 0))
    browse_button = ttk.Button(output_actions, text="Browse", command=browse)
    browse_button.grid(row=0, column=0, padx=(0, 5))
    controls.append((browse_button, None))
    folder_button = ttk.Button(output_actions, text="Open output folder", command=show_output_folder)
    folder_button.grid(row=0, column=1)
    controls.append((folder_button, None))

    footer = ttk.Frame(outer)
    footer.grid(row=4, column=0, sticky="ew")
    footer.columnconfigure(0, weight=1)
    status = tk.StringVar(value="Ready")
    ttk.Label(footer, textvariable=status, style="Status.TLabel", width=44).grid(
        row=0, column=0, sticky="w", padx=(0, 10)
    )
    progress = ttk.Progressbar(footer, mode="indeterminate", takefocus=False)
    progress.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
    footer.rowconfigure(1, minsize=progress.winfo_reqheight() + 8)
    progress.grid_remove()
    events = Queue()
    cancel = None
    closing = False
    owned_token = None

    def refresh_controls(*_):
        if dm_selected() and bot_selected():
            token_kind.set("Session")
            return
        if session_selected():
            bot_visible.set(False)
        else:
            session_visible.set(False)
        for widget, enabled_when in controls:
            enabled = cancel is None and (enabled_when is None or enabled_when())
            widget.state(["!disabled"] if enabled else ["disabled"])
        if dm_selected():
            token_buttons["Bot"].state(["disabled"])

    def set_running(running, can_cancel=False):
        refresh_controls()
        export_button.configure(state="disabled" if running else "normal")
        cancel_button.configure(state="normal" if can_cancel else "disabled")
        if running:
            progress.grid()
            progress.start(15)
        else:
            progress.stop()
            progress.grid_remove()

    def stop_export():
        if cancel is not None:
            cancel.set()
            status.set("Cancelling...")
            cancel_button.configure(state="disabled")

    def close():
        nonlocal closing
        if closing:
            return
        closing = True
        if cancel is not None:
            cancel.set()
            cancel_button.configure(state="disabled")
            status.set("Closing...")
        elif owned_token is not None:
            start_task("Signing out of Stoat...", run_sign_out, owned_token)
        else:
            root.destroy()

    def prepare_export(
        channel, recipient, token, token_header, selection,
        output, format_name, contents, download, review, show_text_id, report, signal,
    ):
        channel, messages, users, nicknames = fetch_chat(
            channel, token, token_header, selection, report, signal, dm_user=recipient,
        )

        def save(aliases, report, signal):
            saved = write_export(
                output, channel, messages, users, nicknames | aliases, report, signal,
                export_format=format_name, contents=contents, download=download,
                include_text_id=show_text_id, dm_user=recipient,
            )
            return "saved", (contents, (len(messages), saved))

        if review and messages:
            speakers = collect_speakers(messages, users, nicknames, signal)
            return "review-speakers", (speakers, save)
        return save({}, report, signal)

    def run_export_job(job, signal):
        try:
            result = job(lambda message: events.put(("progress", message)), signal)
        except ExportCancelled:
            events.put(("cancelled", None))
        except EXPORT_ERRORS as error:
            if signal.is_set():
                events.put(("cancelled", None))
            else:
                events.put(("error", export_error(error)))
        else:
            events.put(result)

    def run_sign_in(credentials, _signal):
        try:
            result = sign_in_session(credentials)
        except RuntimeError as error:
            events.put(("sign-in-error", str(error)))
        else:
            event = "verify" if isinstance(result, SignInChallenge) else "signed-in"
            events.put((event, result))

    def run_sign_out(token, _signal):
        try:
            session_request("logout", token=token)
        except RuntimeError as error:
            events.put(("sign-out-error", str(error)))
        else:
            events.put(("signed-out", None))

    def sign_in(challenge=None):
        details = SignInDialog(challenge).result
        if details is None:
            status.set("Sign-in cancelled")
            return
        start_task("Signing in to Stoat...", run_sign_in, details)

    def toggle_sign_in():
        if cancel is not None:
            return
        if owned_token is None:
            sign_in()
        else:
            start_task("Signing out of Stoat...", run_sign_out, owned_token)

    def poll_events():
        nonlocal cancel, owned_token
        while True:
            try:
                kind, payload = events.get_nowait()
            except Empty:
                root.after(75, poll_events)
                return
            if kind == "progress":
                if not cancel.is_set():
                    status.set(payload)
                continue
            if kind == "review-speakers" and cancel.is_set():
                kind, payload = "cancelled", None
            cancel = None
            if kind == "signed-in":
                owned_token = payload
            elif kind == "signed-out":
                if session_token.get() == owned_token:
                    session_token.set("")
                owned_token = None
            if closing:
                if kind == "sign-out-error":
                    messagebox.showwarning(
                        "Stoat sign-out failed",
                        f"{payload}\n\nYou can remove the {SESSION_NAME} session in Stoat's session settings.",
                        parent=root,
                    )
                    root.destroy()
                elif owned_token is not None:
                    start_task("Signing out of Stoat...", run_sign_out, owned_token)
                else:
                    root.destroy()
                return
            set_running(False)
            if kind == "review-speakers":
                speakers, save = payload
                status.set("Review speakers before saving")
                aliases = SpeakerDialog(speakers).result
                if aliases is None:
                    status.set("Export cancelled")
                else:
                    start_task("Preparing export...", run_export_job, partial(save, aliases), can_cancel=True)
            elif kind == "saved":
                contents, (total, saved) = payload
                if not saved.paths:
                    status.set(f"Saved {saved.attachment_count:,} files to {saved.attachment_folder.name}/")
                else:
                    if contents == "attachments":
                        summary = f"{saved.attachment_count:,} attachment references"
                    else:
                        noun = "message" if total == 1 else "messages"
                        summary = f"{total:,} {noun}"
                    destination = f"to {saved.paths[0].name}" if len(saved.paths) == 1 else "as .txt and .html"
                    status.set(f"Saved {summary} {destination}")
                if saved.unavailable:
                    messagebox.showwarning(
                        "Some attachments were unavailable",
                        f"{saved.unavailable:,} attachment downloads failed."
                        + (" See the transcript for details." if saved.paths else ""),
                        parent=root,
                    )
            elif kind == "error":
                status.set("Export failed")
                messagebox.showerror("Export failed", payload, parent=root)
            elif kind == "signed-in":
                token_kind.set("Session")
                session_visible.set(False)
                session_token.set(owned_token)
                sign_in_button.configure(text="Sign out")
                status.set("Signed in to Stoat")
            elif kind == "signed-out":
                sign_in_button.configure(text="Sign in to Stoat")
                status.set("Signed out of Stoat")
            elif kind == "verify":
                sign_in(payload)
            elif kind in ("sign-in-error", "sign-out-error"):
                title = "Stoat sign-in failed" if kind == "sign-in-error" else "Stoat sign-out failed"
                status.set(title)
                messagebox.showerror(title, payload, parent=root)
            else:
                status.set("Export cancelled")
            return

    def start_task(label, worker, *args, can_cancel=False):
        nonlocal cancel
        cancel = Event()
        set_running(True, can_cancel)
        status.set(label)
        Thread(target=worker, args=(*args, cancel), daemon=True).start()
        root.after(75, poll_events)

    def start_export():
        if cancel is not None:
            return
        token_header = BOT_TOKEN if bot_selected() else SESSION_TOKEN
        try:
            recipient = None
            channel = None
            if dm_selected():
                recipient = user_id(recipient_value.get())
            else:
                channel = channel_id(target_value.get())
            token = validate_token(bot_token.get() if bot_selected() else session_token.get())
            output = output_path(output_value.get())
            if latest_selected():
                selection = latest_range(count.get())
            elif date_selected():
                selection = date_range(start_date.get(), end_date.get(), date_zone.get() == "UTC")
            elif message_selected():
                selection = message_range(first_message.get(), last_message.get(), channel)
            else:
                selection = ExportRange()
        except (argparse.ArgumentTypeError, OSError, RuntimeError, ValueError) as error:
            messagebox.showerror("Check export settings", str(error), parent=root)
            return

        session_visible.set(False)
        bot_visible.set(False)
        contents = CONTENT_CHOICES[output_contents.get()]
        job = partial(
            prepare_export, channel, recipient, token, token_header, selection, output,
            FORMAT_CHOICES[output_format.get()], contents,
            attachment_mode.get() == "Download files", transcript_enabled() and review_names.get(),
            text_output_enabled() and include_text_id.get(),
        )
        start_task(
            "Connecting to Stoat...", run_export_job, job, can_cancel=True,
        )

    sign_in_button = ttk.Button(session_actions, text="Sign in to Stoat", command=toggle_sign_in, width=13)
    sign_in_button.grid(row=0, column=1, padx=(6, 0))
    controls.append((sign_in_button, session_selected))
    cancel_button = ttk.Button(footer, text="Cancel", command=stop_export, state="disabled")
    cancel_button.grid(row=0, column=1, padx=(0, 8))
    export_button = ttk.Button(footer, text="Export messages", command=start_export, style="Export.TButton")
    export_button.grid(row=0, column=2)
    root.protocol("WM_DELETE_WINDOW", close)

    for choice in (target_mode, token_kind, mode, output_format, output_contents, attachment_mode):
        choice.trace_add("write", refresh_controls)
    refresh_controls()
    root.resizable(True, False)
    root.update_idletasks()
    width, height = max(680, root.winfo_reqwidth()), root.winfo_reqheight()
    root.minsize(width, height)
    root.geometry(f"{width}x{height}")
    target_field.focus_set()
    root.mainloop()
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return launch_gui()

    parser = argparse.ArgumentParser(description=__doc__)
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
    parser.add_argument("--bot", action="store_true", help="prompt for a bot token instead")
    parser.add_argument("--latest", metavar="N", help="export the most recent N messages")
    parser.add_argument("--start-date", help="inclusive start, YYYY-MM-DD or 'YYYY-MM-DD HH:MM'")
    parser.add_argument("--end-date", help="inclusive end, YYYY-MM-DD or 'YYYY-MM-DD HH:MM'")
    parser.add_argument("--utc", action="store_true", help="interpret date inputs in UTC")
    parser.add_argument("--first-message", help="inclusive first message link or ID")
    parser.add_argument("--last-message", help="inclusive last message link or ID")
    args = parser.parse_args(argv)
    if args.dm_user and args.bot:
        parser.error("--dm-user requires a Stoat session token")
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
    if not sys.stdin.isatty():
        parser.error("run this script in a terminal to enter your token privately")

    token_header = BOT_TOKEN if args.bot else SESSION_TOKEN
    try:
        try:
            token = validate_token(getpass.getpass(f"Stoat {token_header} (hidden): "))
        except ValueError as error:
            parser.error(str(error))
        total, saved = export(
            args.channel, token, token_header, selection, output,
            lambda message: print(message, file=sys.stderr), Event(), dm_user=args.dm_user,
            export_format=args.format, download=args.attachments == "download", contents=args.contents,
        )
    except EXPORT_ERRORS as error:
        print(f"Export failed: {export_error(error)}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nExport cancelled.", file=sys.stderr)
        return 130
    if saved.paths:
        summary = f"{saved.attachment_count:,} attachment references" if args.contents == "attachments" else f"{total:,} messages"
        print(f"Saved {summary} to: {', '.join(str(path) for path in saved.paths)}")
    if saved.attachment_folder:
        if saved.paths:
            print(f"Attachment folder: {saved.attachment_folder}")
        else:
            print(f"Saved {saved.attachment_count:,} files to: {saved.attachment_folder}")
    if saved.unavailable:
        details = " See the transcript for details." if saved.paths else ""
        print(f"{saved.unavailable:,} attachment downloads failed.{details}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
