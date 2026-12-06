"""Tkinter interface for the Stoat chat exporter."""


from __future__ import annotations


import argparse
import sys
from collections import Counter
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread

from .api import (
    BOT_TOKEN, MFA_METHODS, SESSION_TOKEN, ExportCancelled, SignInChallenge,
    session_request, sign_in_session, validate_token,
)
from .core import (
    CONTENT_CHOICES, EXPORT_ERRORS, FORMAT_CHOICES, ExportRange, channel_id, collect_speakers,
    date_range, export_error, fetch_chat, latest_range, message_range, prepare_profiles, speaker_aliases, user_id,
)
from .files import DEFAULT_OUTPUT, open_output_folder, output_path, write_export


SESSION_NAME = "Stoat Exporter"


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
            self.result = speaker_aliases(self.speakers, authors)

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
    include_profiles = tk.BooleanVar(value=False)

    def attachments_enabled():
        return output_contents.get() != "Text"

    def embed_selected():
        return attachments_enabled() and attachment_mode.get() == "Embed in HTML"

    def format_enabled():
        return output_contents.get() != "Attachments" or attachment_mode.get() != "Download files"

    def transcript_enabled():
        return output_contents.get() != "Attachments"

    def text_output_enabled():
        return format_enabled() and output_format.get() != "HTML"

    def profiles_enabled():
        return transcript_enabled() and output_format.get() != "Raw text"

    format_buttons = choice_row(destination, 1, "Format", output_format, FORMAT_CHOICES, format_enabled)
    choice_row(destination, 2, "Contents", output_contents, CONTENT_CHOICES)
    choice_row(destination, 3, "Attachments", attachment_mode,
               ("References only", "Download files", "Embed in HTML"), attachments_enabled)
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
    profiles_checkbox = ttk.Checkbutton(
        destination, text="Include profile icons, pronouns, and name colors in HTML",
        variable=include_profiles, style="Card.TCheckbutton",
    )
    profiles_checkbox.grid(row=7, column=1, columnspan=2, sticky="w")
    controls.append((profiles_checkbox, profiles_enabled))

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
        if embed_selected() and output_format.get() == "Raw text":
            output_format.set("HTML")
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
        if embed_selected():
            format_buttons["Raw text"].state(["disabled"])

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
        output, format_name, contents, download, embed, review, show_text_id, show_profiles, report, signal,
    ):
        profile_data = {} if show_profiles else None
        channel, messages, users, nicknames = fetch_chat(
            channel, token, token_header, selection, report, signal, dm_user=recipient, profiles=profile_data,
        )

        def save(aliases, report, signal):
            profiles = prepare_profiles(
                messages, profile_data, aliases, token, token_header, report, signal,
            ) if profile_data else None
            saved = write_export(
                output, channel, messages, users, nicknames | aliases, report, signal,
                export_format=format_name, contents=contents, download=download,
                include_text_id=show_text_id, dm_user=recipient, profiles=profiles, embed=embed,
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
            result = sign_in_session(credentials, session_name=SESSION_NAME)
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
                        noun = "embedded attachments" if saved.embedded else "attachment references"
                        summary = f"{saved.attachment_count:,} {noun}"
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
            attachment_mode.get() == "Download files", embed_selected(),
            transcript_enabled() and review_names.get(),
            text_output_enabled() and include_text_id.get(),
            profiles_enabled() and include_profiles.get(),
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
