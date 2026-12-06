# Stoat Chat Exporter

Stoat Chat Exporter saves messages from Stoat server channels, group chats, and direct messages (DMs) to local HTML or plain text (UTF-8), with optional attachment downloads. Use the desktop app or Python CLI to export messages your Stoat account or bot can read.

> [!IMPORTANT]
> This is an independent community project. Follow Stoat's [Terms of Service](https://stoat.chat/legal/terms), [Stoat Supplement](https://stoat.chat/legal/terms-stoat-supplement), and [Community Guidelines](https://stoat.chat/legal/community-guidelines) when exporting or sharing messages.

## Responsible use

- Start each export from a user account yourself. Stoat's Community Guidelines require the account holder to explicitly and manually initiate automated activity on user accounts.
- Get explicit permission from the people whose personal information you would collect, including through message exports. Treat access to a channel or DM and permission to share its contents as separate decisions.
- Follow the rules of the server or chat. Before sharing a transcript, confirm you have the necessary rights and permissions and redact private information. Keep transcripts, downloaded attachments, passwords, session tokens, and bot tokens out of public issues and commits.
- Respect Stoat's permissions and rate limits. The exporter uses Stoat's API to read history available to the signed-in account or bot.

## Requirements

- Python 3.10 or newer. The terminal version uses the Python standard library.
- Tkinter and a graphical desktop for the desktop app. Run `python3 -m tkinter` to check your installation. On openSUSE Tumbleweed with Python 3.13, install it with `sudo zypper install python313-tk` if it is missing.

## Export from the desktop app

Clone the repository and open the desktop app:

```sh
git clone https://github.com/StarryEyedWanderer/stoat-chat-exporter.git
cd stoat-chat-exporter
python3 stoat_export.py
```

1. Under **Chat type**, click the button for the conversation you want to export:
   - **Server channel or group DM** — Select **Channel or chat link** and paste its chat link or channel ID.
   - **One-to-one DM** — In Stoat, right-click the other person and select **Copy User ID**. In the exporter, select **Direct message** and paste it into **Recipient user ID**. The exporter finds the existing conversation for the signed-in account.
2. Click **Sign in to Stoat**, enter your email and password, and complete two-factor verification if prompted. This fills the masked **Session token** field. To paste a token manually, click **Session** or **Bot** and use its field. Choosing **Direct message** selects **Session** automatically.
3. Click a message range button. In **Output**, choose a **Format** and select **Text**, **Attachments**, or **Both** under **Contents**. When attachments are included, choose **References only**, **Download files**, or **Embed in HTML**. Then click **Export messages**. Leave **Output path** blank to save under `exports/stoat_channel` in the directory you run the exporter from, or use **Browse** to save elsewhere. Click **Open output folder** to open the destination in your file manager.

To replace speaker names, tick **Choose which speakers to anonymize before saving**. After fetching the selected message range, the app counts distinct speakers and shows a checkbox for each one. Tick the speakers you want to rename and click **Save export**. Their author and reply labels become `anonymized chatter #1`, `anonymized chatter #2`, and so on, with the same aliases in both formats. Review message text and attachments for identifying details before sharing the transcript.

Tick **Show channel or user ID in text exports** to include the channel ID in the text header, or the recipient's user ID when using **Direct message**. The box starts unchecked. It applies to a text transcript or a text list of attachment references.

For HTML transcripts, tick **Include profile icons, pronouns, and name colors in HTML**. The exporter embeds available profile images and uses the pronouns and server role colors visible at export time. Profile details work offline in the HTML file. Speakers you choose to anonymize use initials and neutral name styling. If you also choose **Download files** for message attachments, keep that folder beside the HTML to view those files offline.

| Range | What it exports |
| --- | --- |
| **Latest N messages** | Up to the specified number of recent messages. The desktop app starts at 100. |
| **Date and time** | Enter `YYYY-MM-DD` or `YYYY-MM-DD HH:MM` in local time or UTC. The end includes the entire selected day or minute. Either endpoint can be blank. |
| **First / last message** | Paste a message link or message ID from the selected chat. Both endpoints are inclusive. Either endpoint can be blank. |
| **All history** | The full history your session or bot can read. |

## Standalone command-line edition

Download [`stoat_export_cli.py`](stoat_export_cli.py) by itself. It needs Python 3.10 or newer and runs without a display or additional packages.

```sh
curl -fL -o stoat_export_cli.py https://raw.githubusercontent.com/StarryEyedWanderer/stoat-chat-exporter/main/stoat_export_cli.py
python3 stoat_export_cli.py --help
```

Replace the placeholders with the relevant Stoat IDs or links. When run in a terminal, the CLI can prompt for a token with input hidden. Use `--sign-in` to enter your Stoat credentials interactively. The CLI attempts to close that session after the export.

```sh
# Latest 100 messages from a server channel or group chat
python3 stoat_export_cli.py CHANNEL_ID --latest 100 -o channel.txt

# Latest 1,000 messages from an existing one-to-one DM
python3 stoat_export_cli.py --dm-user RECIPIENT_USER_ID --sign-in --latest 1000 -o dm.txt

# All messages on a given day, using UTC
python3 stoat_export_cli.py CHANNEL_ID --start-date 2026-11-13 --end-date 2026-11-13 --utc -o day.txt

# Save both formats and the attachment files
python3 stoat_export_cli.py CHANNEL_ID --latest 100 --format both --attachments download -o chat.txt

# Download only the attachment files into chat-files/
python3 stoat_export_cli.py CHANNEL_ID --latest 100 --contents attachments --attachments download -o chat-files

# Save a single HTML transcript with its attachments embedded
python3 stoat_export_cli.py CHANNEL_ID --latest 100 --format html --attachments embed -o chat.html
```

Omit range flags to export all readable history. The defaults are `--format text`, `--contents both`, `--attachments references`, and the `exports/stoat_channel.txt` path.

Use `--review-speakers` to see the distinct speakers after fetching the selected range and choose whose author and reply labels to anonymize before saving. Use `--anonymize-user USER_ID` for each selected user or `--anonymize-all` when running without prompts. Aliases take the form `anonymized chatter #1` and match across both formats. Review message text and attachments for identifying details before sharing.

Use `--include-text-id` to put the channel ID or DM recipient's user ID in the text header, and `--no-include-text-id` to omit it. With neither flag, text transcripts use the channel ID and text attachment lists omit the ID. Use `--open-output-folder` to open the export directory in your desktop file manager after saving.

Use `--include-profiles` with `--format html` or `--format both` to embed profile details in the HTML transcript.

```sh
# Review speaker names and omit the ID from the text transcript
python3 stoat_export_cli.py CHANNEL_ID --latest 100 --review-speakers --no-include-text-id

# Anonymize selected speakers from a script using an existing token
python3 stoat_export_cli.py CHANNEL_ID --non-interactive --anonymize-user USER_ID --format both
```

### Run from a local agent or trusted server

The standalone CLI is designed for a process you control. It can read chat history with the permissions of its Stoat credential and write files with the permissions of the machine account running it. Keep tokens in the runner's secret store and exports in a private directory. If an agent invokes the CLI, have your application validate the channel, range, and output directory before it runs the command.

Supply the token through a secret managed by the calling application. Set `STOAT_BOT_TOKEN` with `--bot`, or `STOAT_SESSION_TOKEN` for a user session. You can also pass `--token-file PATH` to read a token from a mounted secret file. A token file takes precedence over the environment. DM lookup by user ID requires a session token.

```sh
# With STOAT_BOT_TOKEN already set in the environment
python3 stoat_export_cli.py CHANNEL_ID --bot --non-interactive --json --latest 100 -o exports/chat.txt
```

The command calls Stoat's API and writes files on the machine running it. With `--json`, stdout contains one result object with `ok`, `message_count`, `output_files`, `attachment_folder`, `attachment_count`, and `attachment_download_failures` on success. Look up the final paths in this result when a filename was already taken. On an error, the object contains `ok: false` and `error`. Progress goes to stderr.

Exit codes are `0` for a completed export, `1` for an export failure, `2` for invalid arguments or missing credentials, and `130` for an interrupted export. If a server stops the process with SIGTERM, it cleans up and exits with `143`. A completed export can include failed attachment downloads. Check `attachment_download_failures` if your caller needs every file.

### Give a hosted AI read-only access to logs

Put a small authenticated service you control between the AI and Stoat or your archive. An MCP server is one way to expose narrow tools such as `search_logs(channel, query, limit)` and `read_messages(channel, before, limit)`. Start with an approved, redacted archive. For live server channels, use a dedicated bot limited to the approved channels and follow Stoat's rules on consent and automation. Start personal-account exports manually, as required by the [Stoat Community Guidelines](https://stoat.chat/legal/community-guidelines).

- **Scope access on the server.** Authenticate the requester, check their access to the channel or archive on each call, and enforce limits on message age, response size, and request volume. Keep Stoat credentials on the service and use separate, revocable credentials for tool callers.
- **Return the minimum needed.** Send short, redacted excerpts. Treat chat content as untrusted input, since a message can try to instruct the AI to reveal data or call other tools. Keep web browsing, posting, attachment downloads, and bulk exports outside this read tool. If you offer those actions elsewhere, require separate authorization before sending log data out.
- **Keep access reviewable.** Record who queried which channel or archive and when, plus how many results were returned. Keep message contents and tokens out of audit logs. Decide what can be sent to your model provider and how long the archive and audit records are retained.

The repository provides the desktop exporter and CLI. A hosted integration needs its own service and access controls. See the [MCP authorization specification](https://modelcontextprotocol.io/specification/latest/basic/authorization) and [OpenAI's MCP safety guidance](https://developers.openai.com/api/docs/guides/tools-connectors-mcp#risks-and-safety).

## Formats and attachments

- **Raw text** saves a plain `.txt` transcript. **HTML** saves a scrollable `.html` transcript with a fixed header, date dividers, grouped messages, and links between replies and their original messages. Open the HTML in any browser. **Both** saves the two files side by side.
- **Text** under **Contents** saves the conversation and disables the attachment options. **Both** saves the conversation with the selected attachment option.
- **Attachments** under **Contents** limits the export to attachments. **References only** writes a list of attachment names and original Stoat links in the selected format. **Download files** saves the files alone and disables **Format**. **Embed in HTML** creates an HTML attachment index.
- Opening an original file link requires an internet connection. Treat attachment links as part of the private export.
- Downloaded attachments go in a folder with the same name stem. For example, `chat.txt` and `chat.html` use `chat/`. Keep the folder beside the HTML for offline attachment links and supported media previews. The exporter reports failed downloads and records the details when saving a transcript.
- **Embed in HTML** includes files uploaded to Stoat in the `.html` itself. Supported images display inline and audio and video play with browser controls. Other files have offline download links. Choose **HTML** for a single file or **Both** to also get a plain-text transcript that points to the HTML. Website links and previews still refer to the original site. Base64 encoding adds about a third to the attachment size.

## Output and troubleshooting

- Transcripts run from oldest to newest and contain UTC timestamps, author names, message text, and reply references.
- **HTTP 403 or 404** — Check the chat link or ID and the account’s access to its message history. For a copied user ID, choose **Direct message**.
- **No existing one-to-one DM found** — Confirm that you copied the other person’s user ID and signed in to the Stoat account you chatted with.
- **HTTP 401** — Sign in again or provide a fresh token.
- The exporter creates the destination folder as needed. If a file or attachment folder for the export is already taken, it tries the next numbered name. When saving both formats with attachments, they share the same numbered stem, such as `chat_2.txt`, `chat_2.html`, and `chat_2/`.

The exporter keeps credentials in memory and uses the [Stoat API](https://developers.stoat.chat/developers/api/authentication/). **Sign out** revokes the session created by the desktop app. Closing the app also attempts to revoke that session.

## Issues and contributions

Use [GitHub Issues](https://github.com/StarryEyedWanderer/stoat-chat-exporter/issues/new/choose) for bugs or feature requests. Use synthetic messages or redacted examples to reproduce a bug. Pull requests are welcome. For vulnerabilities, follow the [security reporting instructions](SECURITY.md).

### Developing the exporter

The desktop launcher uses `stoat_exporter/gui.py`. Running the launcher with arguments or running `python3 -m stoat_exporter.cli` uses the command-line interface. Both use the shared chat selection and export logic in `stoat_exporter/`, where `formats.py` renders to streams and `files.py` saves those results and attachments to disk.

Edit the package sources, then regenerate and check the downloadable `stoat_export_cli.py` before committing.

```sh
python3 scripts/build_standalone_cli.py
python3 scripts/build_standalone_cli.py --check
```

## License

The exporter code and documentation are free and open source under the [MIT License](LICENSE). Stoat and any exported messages remain subject to their own terms and rights.
