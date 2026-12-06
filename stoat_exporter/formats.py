"""Render transcripts and attachment indexes to text or HTML streams."""


from __future__ import annotations


import re
from base64 import b64encode
from datetime import datetime, timedelta
from functools import partial
from html import escape
from urllib.parse import quote

from .api import check_cancelled
from .core import attachment_key, author_name, message_time


def write_text_attachment(stream, attachment, folder_name, embedded=False):
    stream.write(f"[attachment: {attachment.name}]\n")
    if attachment.local_name:
        location = f"Embedded in {folder_name}.html" if embedded else f"{folder_name}/{attachment.local_name}"
        stream.write(f"  {location}\n")
    elif attachment.url:
        stream.write(f"  {attachment.url}\n")
    if attachment.error:
        stream.write(f"  [not downloaded: {attachment.error}]\n")


def write_text(stream, transcript, folder_name, cancel, *, id_label, embedded=False):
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
                write_text_attachment(stream, attachments[attachment_key(data)], folder_name, embedded)
        for embed in message.get("embeds") or []:
            label = embed.get("url") or embed.get("title") or embed.get("type", "unknown")
            stream.write(f"[embed: {label}]\n")
        stream.write("\n")


def write_text_references(stream, transcript, folder_name, cancel, *, id_label, embedded=False):
    _, _, _, _, attachments = transcript
    if id_label:
        stream.write(f"{id_label}\n")
    stream.write(f"Stoat attachment references | {len(attachments):,} attachments\n\n")
    for attachment in attachments.values():
        check_cancelled(cancel)
        write_text_attachment(stream, attachment, folder_name, embedded)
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
PROFILE_STYLES = """
.profile-avatar { background-position: center; background-size: cover; }
.pronouns { color: var(--muted); font-size: .78rem; }
"""
SOLID_COLOUR = re.compile(r"#[0-9a-f]{3,8}|[a-z]{1,32}|(?:rgba?|hsla?)\([0-9.,%+ /-]+\)", re.I)
GRADIENT_COLOUR = re.compile(r"(?:repeating-)?(?:linear|radial|conic)-gradient\([a-z0-9#%.,()+ -]+\)", re.I)
GRADIENT_FUNCTIONS = {"rgb", "rgba", "hsl", "hsla"}
AVATAR_DATA = re.compile(r"data:image/(?:png|jpeg|gif|webp|avif);base64,[A-Za-z0-9+/]+=*")


def write_embedded_attachment(stream, attachment, open_embedded, embedded_ids, cancel):
    name = escape(attachment.name)
    key = attachment.local_name
    if key in embedded_ids:
        stream.write(f'<div class="attachment"><a href="#{embedded_ids[key]}">{name}</a></div>\n')
        return

    anchor = f"attachment-{len(embedded_ids) + 1}"
    embedded_ids[key] = anchor
    content_type = attachment.media_type
    if content_type in IMAGE_PREVIEWS:
        start, end = f'<img alt="{name}" loading="lazy" src="', '\">'
    elif content_type in VIDEO_PREVIEWS:
        start, end = f'<video controls preload="none" aria-label="{name}" src="', '\"></video>'
    elif content_type in AUDIO_PREVIEWS:
        start, end = f'<audio controls preload="none" aria-label="{name}" src="', '\"></audio>'
    else:
        content_type = "application/octet-stream"
        start, end = f'<a download="{name}" href="', f'\">{name}</a>'

    stream.write(f'<div class="attachment" id="{anchor}">{start}data:{content_type};base64,')
    with open_embedded(key) as source:
        # Use multiples of three bytes so Base64 padding only occurs at EOF.
        for chunk in iter(lambda: source.read(3 * 64 * 1024), b""):
            check_cancelled(cancel)
            stream.write(b64encode(chunk).decode("ascii"))
    stream.write(end)
    if content_type != "application/octet-stream":
        stream.write(f'<span class="note">{name}</span>')
    stream.write("</div>\n")


def write_html_attachment(stream, attachment, folder_name, *, open_embedded=None, embedded_ids=None, cancel=None):
    if open_embedded is not None and attachment.local_name:
        write_embedded_attachment(stream, attachment, open_embedded, embedded_ids, cancel)
        return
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


def start_html(stream, title, summary, sidebar_details, profile_styles="", *, embedded=False):
    image_sources = "'self' file: data:" if profile_styles or embedded else "'self' file:"
    media_sources = "'self' file: data:" if embedded else "'self' file:"
    stream.write(f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src {image_sources}; media-src {media_sources}; base-uri 'none'; form-action 'none'">
<title>{escape(title)} · Stoat Exporter</title>
<style>{CHAT_STYLES}{profile_styles}</style>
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


def write_html_references(stream, transcript, folder_name, cancel, *, open_embedded=None):
    _, _, _, _, attachments = transcript
    summary = f"{len(attachments):,} attachments"
    embedded = open_embedded is not None
    title = "Attachments" if embedded else "Attachment references"
    label = "Attachments" if embedded else "References"
    start_html(stream, title, summary, f"<dt>{label}</dt><dd>{len(attachments):,}</dd>", embedded=embedded)
    if not attachments:
        stream.write('<p class="empty">No attachments in this export.</p>\n')
    embedded_ids = {}
    for attachment in attachments.values():
        check_cancelled(cancel)
        write_html_attachment(
            stream, attachment, folder_name, open_embedded=open_embedded, embedded_ids=embedded_ids, cancel=cancel,
        )
    close_html(stream)


def profile_css(profile, css_class):
    styles = []
    avatar = profile.avatar and AVATAR_DATA.fullmatch(profile.avatar)
    if avatar:
        styles.append(f'.avatar.profile-avatar.{css_class} {{ background-image: url("{profile.avatar}"); }}')
    colour = profile.colour.strip()
    if len(colour) <= 500:
        if SOLID_COLOUR.fullmatch(colour):
            styles.append(f".{css_class}.profile-name {{ color: {colour}; }}")
        elif GRADIENT_COLOUR.fullmatch(colour):
            functions = re.findall(r"([a-z][a-z-]*)\(", colour.lower())
            if set(functions[1:]) <= GRADIENT_FUNCTIONS:
                styles.append(
                    f".{css_class}.profile-name {{ background-image: {colour}; background-color: #e8f0f3; "
                    "background-clip: text; -webkit-background-clip: text; color: transparent; }"
                )
    return "\n".join(styles), bool(avatar)


def write_html(stream, transcript, folder_name, cancel, *, profiles=None, open_embedded=None):
    channel, messages, users, nicknames, attachments = transcript
    sidebar_details = f"<dt>Channel ID</dt><dd><code>{escape(channel)}</code></dd>"
    if attachments is not None:
        sidebar_details += f"<dt>Attachments</dt><dd>{len(attachments):,} unique references</dd>"
    profile_classes, avatar_authors = {}, set()
    profile_styles = [PROFILE_STYLES] if profiles else []
    for index, (user, profile) in enumerate((profiles or {}).items()):
        check_cancelled(cancel)
        css_class = f"profile-{index}"
        style, has_avatar = profile_css(profile, css_class)
        profile_classes[user] = css_class
        profile_styles.append(style)
        if has_avatar:
            avatar_authors.add(user)
    start_html(
        stream, "Chat history", f"{len(messages):,} messages · UTC", sidebar_details, "\n".join(profile_styles),
        embedded=open_embedded is not None,
    )
    if not messages:
        stream.write('<p class="empty">No messages in this export.</p>\n')
    embedded_ids = {}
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
            user = message["author"]
            css_profile = profile_classes.get(user)
            if user in avatar_authors:
                stream.write(f'<div class="avatar profile-avatar {css_profile}" aria-hidden="true"></div>')
            else:
                initials = "".join(word[0] for word in author.split()[:2]).upper() or "?"
                color = sum(map(ord, user)) % 4
                stream.write(f'<div class="avatar c{color}" aria-hidden="true">{escape(initials)}</div>')
            name_class = f' class="profile-name {css_profile}"' if css_profile else ""
            stream.write(f'<div class="body"><div class="sender"><strong{name_class}>{escape(author)}</strong>')
            if css_profile and profiles[user].pronouns:
                stream.write(f'<span class="pronouns">{escape(profiles[user].pronouns)}</span>')
            stream.write(f'{timestamp}</div>')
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
                write_html_attachment(
                    stream, attachments[attachment_key(data)], folder_name,
                    open_embedded=open_embedded, embedded_ids=embedded_ids, cancel=cancel,
                )
        for embed in message.get("embeds") or []:
            label = embed.get("url") or embed.get("title") or embed.get("type", "unknown")
            stream.write(f'<p class="note">Embed · {escape(label)}</p>')
        stream.write("</div></article>\n")
    close_html(stream)


def export_writers(
    export_format, text_suffix, channel, *, attachments_only, include_text_id, dm_user,
    profiles=None, open_embedded=None,
):
    """Choose renderers that write to a text stream with a caller-supplied attachment path."""
    # Command-line callers keep the existing headers unless an option is supplied.
    if include_text_id is None:
        include_text_id = not attachments_only
    id_label = None
    if include_text_id:
        id_label = f"Stoat channel {channel}" if dm_user is None else f"Stoat DM with user {dm_user}"
    text_writer = partial(
        write_text_references if attachments_only else write_text,
        id_label=id_label, embedded=open_embedded is not None,
    )
    html_writer = (partial(write_html_references, open_embedded=open_embedded) if attachments_only
                   else partial(write_html, profiles=profiles, open_embedded=open_embedded))
    return {
        "text": [(text_suffix, text_writer)],
        "html": [(".html", html_writer)],
        "both": [(".txt", text_writer), (".html", html_writer)],
    }[export_format]
