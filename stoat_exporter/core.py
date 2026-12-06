"""Message ranges, chat selection, and speaker identities for exports."""


from __future__ import annotations


import argparse
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from urllib.parse import urlsplit

from .api import (
    SESSION_TOKEN, ULID, check_cancelled, fetch_avatar_data, fetch_history, fetch_role_details, resolve_dm_channel,
)


ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
FORMAT_CHOICES = {"Raw text": "text", "HTML": "html", "Both": "both"}
CONTENT_CHOICES = {"Text": "text", "Attachments": "attachments", "Both": "both"}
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
class Profile:
    avatar: str | None
    pronouns: str
    colour: str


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


def fetch_chat(channel, token, token_header, selection, report, cancel, *, dm_user=None, profiles=None):
    if dm_user is not None:
        if token_header != SESSION_TOKEN:
            raise RuntimeError("Looking up a DM by user ID requires a Stoat session token.")
        report("Finding direct message chat...")
        channel = resolve_dm_channel(dm_user, token, cancel)
    if selection.linked_channel is not None and selection.linked_channel != channel:
        raise RuntimeError("Message links must belong to the same chat as the export.")
    # Stoat's cursors are exclusive. The prior ULID keeps the start inclusive.
    after = adjacent_ulid(selection.first, -1) if selection.first else None
    messages, users, nicknames = fetch_history(
        channel, token, token_header, selection, report, cancel, after=after, profiles=profiles,
    )
    return channel, messages, users, nicknames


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


def speaker_aliases(speakers, selected):
    selected = set(selected)
    authors = (author for author in speakers if author in selected)
    return {author: f"anonymized chatter #{index}" for index, author in enumerate(authors, 1)}


def prepare_profiles(messages, profile_data, aliases, token, token_header, report, cancel):
    """Snapshot details for named speakers only, after anonymization is decided."""
    profiles, avatars, server_roles = {}, {}, {}
    authors = dict.fromkeys(message["author"] for message in messages.values() if message["author"] not in aliases)
    for author in authors:
        check_cancelled(cancel)
        details = profile_data.get(author)
        if not details:
            continue
        user = details.get("user", {})
        member = details.get("member", {})
        pronouns = member.get("pronouns")
        if pronouns is None:
            pronouns = user.get("pronouns")
        avatar = member.get("avatar") or user.get("avatar")
        if isinstance(avatar, dict) and isinstance(avatar.get("_id"), str):
            avatar_id = avatar["_id"]
            if avatar_id not in avatars:
                report(f"Embedding profile icons ({len(avatars) + 1:,})...")
                avatars[avatar_id] = fetch_avatar_data(avatar_id, cancel)
            avatar = avatars[avatar_id]
        else:
            avatar = None

        colour = ""
        server = (member.get("_id") or {}).get("server")
        if isinstance(server, str) and member.get("roles"):
            if server not in server_roles:
                server_roles[server] = fetch_role_details(server, token, token_header, cancel)
            roles = server_roles[server]
            candidates = [roles.get(role_id) for role_id in member["roles"] if isinstance(role_id, str)]
            ranked = [role for role in candidates if isinstance(role, dict)
                      and isinstance(role.get("rank"), int) and isinstance(role.get("colour"), str) and role["colour"]]
            if ranked:
                colour = min(ranked, key=lambda role: role["rank"])["colour"]
        profiles[author] = Profile(avatar, pronouns if isinstance(pronouns, str) else "", colour)
    return profiles


def attachment_key(data):
    return data.get("_id"), data["filename"]


def export_error(error):
    if isinstance(error, (AttributeError, IndexError, KeyError, TypeError, ValueError)):
        return "Stoat returned an unexpected response."
    return str(error)


EXPORT_ERRORS = (
    OSError, RuntimeError, HTTPException, AttributeError, IndexError, KeyError, TypeError, ValueError,
)
