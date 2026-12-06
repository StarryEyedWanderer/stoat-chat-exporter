"""Stage and publish export files on disk without overwriting existing exports."""


from __future__ import annotations


import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from urllib.request import build_opener

from .api import AttachmentUnavailable, NoRedirect, attachment_url, check_cancelled, download_attachment
from .core import Attachment, attachment_key
from .formats import export_writers


DEFAULT_OUTPUT = Path("exports") / "stoat_channel.txt"


@dataclass(frozen=True)
class SavedExport:
    paths: tuple[Path, ...]
    attachment_folder: Path | None
    unavailable: int
    attachment_count: int = 0
    embedded: bool = False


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
            with destination.open("wb") as stream:
                media_type = download_attachment(opener, url, stream, cancel)
        except AttachmentUnavailable as error:
            destination.unlink(missing_ok=True)
            attachments[(identifier, filename)] = Attachment(filename, url, error=str(error))
        else:
            attachments[(identifier, filename)] = Attachment(filename, url, local_name, media_type)
    return attachments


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
    export_format, download, contents="both", include_text_id=None, dm_user=None, profiles=None, embed=False,
):
    check_cancelled(cancel)
    include_attachments = contents != "text"
    embed = embed and include_attachments
    if embed and export_format == "text":
        raise ValueError("Embedding attachments requires HTML output.")
    download = download and include_attachments and not embed
    output.parent.mkdir(parents=True, exist_ok=True)
    attachments_only = contents == "attachments"
    text_suffix = output.suffix
    if not text_suffix or text_suffix.lower() in (".html", ".htm"):
        text_suffix = ".txt"
    with tempfile.TemporaryDirectory(prefix=".stoat-export-", dir=output.parent) as directory:
        staging = Path(directory)
        attachment_source = staging / "attachments" if download or embed else None

        def open_attachment(name):
            return (attachment_source / name).open("rb")

        writers = [] if attachments_only and download else export_writers(
            export_format, text_suffix, channel, attachments_only=attachments_only,
            include_text_id=include_text_id, dm_user=dm_user, profiles=profiles,
            open_embedded=open_attachment if embed else None,
        )
        attachments = prepare_attachments(messages, attachment_source, report, cancel) if include_attachments else None
        transcript = channel, messages, users, nicknames, attachments
        attachment_count = len(attachments) if attachments is not None else 0
        unavailable = sum(attachment.error is not None for attachment in (attachments or {}).values())
        if embed:
            report("Embedding attachments in HTML...")
        elif not writers:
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
            return SavedExport(paths, folder, unavailable, attachment_count - unavailable, embed)
