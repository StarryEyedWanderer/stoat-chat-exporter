# Stoat Exporter

Export a Stoat server channel, group chat, or one-to-one direct message to a local UTF-8 text file. The exporter runs as a desktop app or from the terminal and uses the messages your Stoat account or bot can read.

> [!IMPORTANT]
> This is an independent community project. Follow Stoat's [Terms of Service](https://stoat.chat/legal/terms), [Stoat Supplement](https://stoat.chat/legal/terms-stoat-supplement), and [Community Guidelines](https://stoat.chat/legal/community-guidelines) when exporting or sharing messages.

## Responsible use

- Start each export from a user account yourself. Stoat's Community Guidelines require the account holder to explicitly and manually initiate automated activity on user accounts.
- Get explicit permission from the people whose personal information you would collect, including through message exports. Treat access to a channel or DM and permission to share its contents as separate decisions.
- Follow the rules of the server or chat. Before sharing a transcript, confirm you have the necessary rights and permissions and redact private information. Keep transcripts, passwords, session tokens, and bot tokens out of public issues and commits.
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
3. Click a message range button and then click **Export messages**. The selected buttons are highlighted and fields that do not apply are grayed out. The default is `exports/stoat_channel.txt` in the directory you run the exporter from. Leave **Text file** blank to use that default, or use **Browse** to save elsewhere. Click **Open output folder** to open the destination in your file manager.

| Range | What it exports |
| --- | --- |
| **Latest N messages** | Up to the specified number of recent messages. The desktop app starts at 100. |
| **Date and time** | Enter `YYYY-MM-DD` or `YYYY-MM-DD HH:MM` in local time or UTC. The end includes the entire selected day or minute. Either endpoint can be blank. |
| **First / last message** | Paste a message link or message ID from the selected chat. Both endpoints are inclusive. Either endpoint can be blank. |
| **All history** | The full history your session or bot can read. |

## Export from the terminal

Replace the placeholders with the relevant Stoat IDs or links. The terminal prompts for the token with input hidden. Add `--bot` when using a bot token for a channel or group chat the bot can read.

```sh
# Latest 100 messages from a server channel or group chat
python3 stoat_export.py CHANNEL_ID --latest 100 -o channel.txt

# Latest 1,000 messages from an existing one-to-one DM
python3 stoat_export.py --dm-user RECIPIENT_USER_ID --latest 1000 -o dm.txt

# All messages on a given day, using UTC
python3 stoat_export.py CHANNEL_ID --start-date 2026-11-13 --end-date 2026-11-13 --utc -o day.txt

# Show every option
python3 stoat_export.py --help
```

Omit range flags to export all readable history. Omit `-o` to save to `exports/stoat_channel.txt` in the current directory.

## Output and troubleshooting

- Transcripts run from oldest to newest and contain UTC timestamps, author names, message text, and reply references. Attachments and embeds appear as text labels or URLs. The exporter saves the transcript to the file you choose.
- **HTTP 403 or 404** — Check the chat link or ID and the account’s access to its message history. For a copied user ID, choose **Direct message**.
- **No existing one-to-one DM found** — Confirm that you copied the other person’s user ID and signed in to the Stoat account you chatted with.
- **HTTP 401** — Sign in again or provide a fresh token.
- The exporter creates the destination folder as needed. If a filename is already taken, it tries `stoat_channel_2.txt`, `stoat_channel_3.txt`, and so on. The status message shows the filename it saved.

The exporter keeps credentials in memory and uses the [Stoat API](https://developers.stoat.chat/developers/api/authentication/). **Sign out** revokes the session created by the desktop app. Closing the app also attempts to revoke that session.

## Issues and contributions

Use [GitHub Issues](https://github.com/StarryEyedWanderer/stoat-chat-exporter/issues/new/choose) for bugs or feature requests. Use synthetic messages or redacted examples to reproduce a bug. Pull requests are welcome. For vulnerabilities, follow the [security reporting instructions](SECURITY.md).

## License

The exporter code and documentation are free and open source under the [MIT License](LICENSE). Stoat and any exported messages remain subject to their own terms and rights.
