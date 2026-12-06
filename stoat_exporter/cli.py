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
import warnings
from collections import Counter
from pathlib import Path
from threading import Event

from .api import (
    BOT_TOKEN, MFA_METHODS, SESSION_TOKEN, ExportCancelled, SignInChallenge,
    session_request, sign_in_session, validate_token,
)
from .core import (
    CONTENT_CHOICES, EXPORT_ERRORS, FORMAT_CHOICES, ExportRange, channel_id, collect_speakers,
    date_range, export_error, fetch_chat, latest_range, message_range, prepare_profiles, speaker_aliases, user_id,
)
from .files import DEFAULT_OUTPUT, open_output_folder, output_path, write_export


SESSION_NAME = "Stoat Exporter CLI"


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
    session = sign_in_session({"email": email, "password": password}, session_name=SESSION_NAME)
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
    verified = sign_in_session(
        {"mfa_ticket": session.ticket, "mfa_response": {key: value}}, session_name=SESSION_NAME,
    )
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
    parser.add_argument("--attachments", choices=("references", "download", "embed"), default="references",
                        help="keep links, download the files, or embed them in HTML (default: references)")
    parser.add_argument("--include-text-id", action=argparse.BooleanOptionalAction, default=None,
                        help="include or omit the channel or recipient user ID in text exports")
    parser.add_argument("--include-profiles", action="store_true",
                        help="embed profile icons, pronouns, and role colors in HTML transcripts")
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


def export(
    channel, token, token_header, selection, output, report, cancel, *,
    dm_user=None, export_format="text", download=False, contents="both",
    include_text_id=None, select_speakers=None, include_profiles=False, embed=False,
):
    profile_data = {} if include_profiles and export_format != "text" and contents != "attachments" else None
    channel, messages, users, nicknames = fetch_chat(
        channel, token, token_header, selection, report, cancel, dm_user=dm_user, profiles=profile_data,
    )
    aliases = {}
    if select_speakers is not None and contents != "attachments":
        speakers = collect_speakers(messages, users, nicknames, cancel)
        selected = set(select_speakers(speakers))
        missing = len(selected - speakers.keys())
        if missing:
            report(f"Selected user IDs with no messages in this range: {missing:,}")
        aliases = speaker_aliases(speakers, selected)
    profiles = prepare_profiles(messages, profile_data, aliases, token, token_header, report, cancel) if profile_data else None
    saved = write_export(
        output, channel, messages, users, nicknames | aliases, report, cancel,
        export_format=export_format, download=download, contents=contents,
        include_text_id=include_text_id, dm_user=dm_user if include_text_id else None, profiles=profiles, embed=embed,
    )
    return len(messages), saved


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    if not argv:
        parser.print_help()
        return 0
    options = argv[:argv.index("--")] if "--" in argv else argv
    parser.json_output = "--json" in options
    args = parser.parse_args(argv)
    if args.attachments == "embed" and args.contents != "text" and args.format == "text":
        parser.error("--attachments embed requires --format html or --format both")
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
            include_text_id=args.include_text_id, select_speakers=select_speakers, include_profiles=args.include_profiles,
            embed=args.attachments == "embed",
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
                f"{saved.attachment_count:,} {'embedded attachments' if saved.embedded else 'attachment references'}"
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
