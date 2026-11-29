#!/usr/bin/env python3
"""Export Stoat channel or DM history to a UTF-8 text file. Run without arguments to open the app."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API = "https://api.stoat.chat"
ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID = r"[0-7][0-9A-HJKMNP-TV-Z]{25}"
DEFAULT_OUTPUT = Path("exports") / "stoat_channel.txt"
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
    output = (Path(value).expanduser() if value else DEFAULT_OUTPUT).absolute()
    if output.is_dir():
        raise ValueError(f"{output} is a folder. Enter a filename.")
    return output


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


def write_transcript(output, channel, messages, users, nicknames, cancel):
    check_cancelled(cancel)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, prefix=".stoat-export-", delete=False
    )
    try:
        with temp:
            temp.write(f"Stoat channel {channel} | {len(messages):,} messages | UTC\n\n")
            for message_id in sorted(messages):
                check_cancelled(cancel)
                message = messages[message_id]
                author = author_name(message, users, nicknames)
                temp.write(f"[{message_time(message_id)}] {author}\n")
                for reply_id in message.get("replies") or []:
                    target = messages.get(reply_id)
                    if target:
                        who = author_name(target, users, nicknames)
                        temp.write(f"  [reply to {who} at {message_time(reply_id)}]\n")
                    else:
                        temp.write(f"  [reply to message {reply_id}]\n")
                if message.get("content"):
                    temp.write(f"{message['content']}\n")
                if message.get("system"):
                    temp.write(f"[system: {message['system']['type']}]\n")
                for attachment in message.get("attachments") or []:
                    temp.write(f"[attachment: {attachment['filename']}]\n")
                for embed in message.get("embeds") or []:
                    label = embed.get("url") or embed.get("title") or embed.get("type", "unknown")
                    temp.write(f"[embed: {label}]\n")
                temp.write("\n")
        destination = output
        number = 1
        while True:
            check_cancelled(cancel)
            try:
                os.link(temp.name, destination)
            except FileExistsError:
                number += 1
                destination = output.with_name(f"{output.stem}_{number}{output.suffix}")
            else:
                return destination
    finally:
        os.unlink(temp.name)


def export(channel, token, token_header, selection, output, report, cancel, *, dm_user=None):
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
    report("Writing transcript...")
    saved_path = write_transcript(output, channel, messages, users, nicknames, cancel)
    return len(messages), saved_path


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
    output_value = tk.StringVar(value=str(DEFAULT_OUTPUT))
    entry(destination, 1, "Text file", output_value)

    def browse():
        try:
            current = output_path(output_value.get())
        except (OSError, RuntimeError, ValueError):
            current = DEFAULT_OUTPUT.absolute()
        chosen = filedialog.asksaveasfilename(
            parent=root, title="Save Stoat transcript", initialfile=current.name,
            initialdir=current.parent if current.parent.is_dir() else Path.cwd(),
            defaultextension=".txt",
            filetypes=(("Text files", "*.txt"), ("All files", "*")), confirmoverwrite=False,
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
    output_actions.grid(row=1, column=2, padx=(9, 0))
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

    def run_export(channel, recipient, token, token_header, selection, output, signal):
        try:
            result = export(
                channel, token, token_header, selection, output,
                lambda message: events.put(("progress", message)), signal, dm_user=recipient,
            )
        except ExportCancelled:
            events.put(("cancelled", None))
        except EXPORT_ERRORS as error:
            if signal.is_set():
                events.put(("cancelled", None))
            else:
                events.put(("error", export_error(error)))
        else:
            events.put(("saved", result))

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
            if kind == "saved":
                total, saved_path = payload
                noun = "message" if total == 1 else "messages"
                status.set(f"Saved {total:,} {noun} to {saved_path.name}")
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
        start_task(
            "Connecting to Stoat...", run_export, channel, recipient, token, token_header, selection, output,
            can_cancel=True,
        )

    sign_in_button = ttk.Button(session_actions, text="Sign in to Stoat", command=toggle_sign_in, width=13)
    sign_in_button.grid(row=0, column=1, padx=(6, 0))
    controls.append((sign_in_button, session_selected))
    cancel_button = ttk.Button(footer, text="Cancel", command=stop_export, state="disabled")
    cancel_button.grid(row=0, column=1, padx=(0, 8))
    export_button = ttk.Button(footer, text="Export messages", command=start_export, style="Export.TButton")
    export_button.grid(row=0, column=2)
    root.protocol("WM_DELETE_WINDOW", close)

    for choice in (target_mode, token_kind, mode):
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
    parser.add_argument("-o", "--output", default="", help=f"output text file (default: {DEFAULT_OUTPUT})")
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
        total, saved_path = export(
            args.channel, token, token_header, selection, output,
            lambda message: print(message, file=sys.stderr), Event(), dm_user=args.dm_user,
        )
    except EXPORT_ERRORS as error:
        print(f"Export failed: {export_error(error)}", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nExport cancelled.", file=sys.stderr)
        return 130
    print(f"Saved {total:,} messages to {saved_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
