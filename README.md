# TotalMessage

TotalMessage is a local messaging hub. It combines the Messages library on your
Mac with Facebook Messenger in one calm inbox. Both iMessage/SMS and live
Messenger conversations can be read and replied to in place.

Everything runs locally and the server binds only to `127.0.0.1`. Classification
preferences stay in a local SQLite database. When an API key is configured,
only short excerpts from new or uncertain conversations are sent for sorting.

## Run it

```bash
uv sync
cp .env.example .env
# Open .env and replace the placeholder with your OpenAI API key.
uv run totalmessage
```

The app opens at [http://127.0.0.1:8765](http://127.0.0.1:8765). If the browser
does not open automatically, use that address directly.

## Allow access to iMessage

macOS protects `~/Library/Messages/chat.db`. If TotalMessage opens in preview
mode:

1. Open **System Settings → Privacy & Security → Full Disk Access**.
2. Enable the terminal app that runs `uv run totalmessage` (Terminal, iTerm, or
   Codex).
3. Restart that terminal app, then run TotalMessage again.

The first send may also show a macOS Automation prompt asking whether the
terminal can control Messages. Allow it to send replies.

TotalMessage also asks macOS for permission to read Contacts so it can replace
phone numbers and email addresses with contact names. If access was previously
denied, enable the terminal under **System Settings → Privacy & Security →
Contacts**, then restart TotalMessage. The app continues to work with raw
addresses when Contacts access is unavailable.

## Connect Facebook Messenger

Meta does not provide an official API for a personal Messenger inbox, so
TotalMessage drives Messenger's normal web UI in a dedicated Chrome profile.
The profile is separate from your everyday Chrome profile and stays under
`~/Library/Application Support/TotalMessage/messenger-browser-profile`.
TotalMessage never captures your password.

1. Run TotalMessage and click **Connect Messenger** at the bottom of the inbox.
2. Click **Open Messenger login**. A dedicated visible Chrome window opens.
3. Sign in directly on Messenger, complete 2FA, and enter your encrypted-history
   PIN if Meta asks for it. Wait until the conversation list is visible.
4. Return to TotalMessage and click **I'm signed in**.

TotalMessage verifies the session, closes the visible window, restarts the same
profile headlessly, and fetches recent conversations. It then checks for updates
every 20 seconds while the app is running. If Meta expires the session or asks
for another security check, use **Messenger settings → Reconnect Messenger**.

The connector reads rendered conversation/message elements and sends through
Messenger's rendered composer. Meta can change those elements; when extraction
fails, a screenshot and small error report are saved locally under
`~/Library/Application Support/TotalMessage/messenger-diagnostics`.

The previous JSON importer remains available as an optional historical seed via
`MESSENGER_EXPORT_PATH` and `MESSENGER_OWNER_NAME`. Live sync will match seeded
threads when Messenger exposes the same thread ID.

## Current scope

- Uses provider-scoped conversation IDs (for example,
  `imessage:iMessage;-;friend@example.com`) across the API and browser. Native
  SQLite row IDs never leave the iMessage adapter.
- Routes chat listing, history, sending, capabilities, attachments, pagination,
  and sync cursors through a provider adapter contract so another service can be
  added without provider conditionals in API handlers.
- Merges iMessage and Messenger summaries into one chronological, paginated
  inbox while retaining provider-scoped IDs and capabilities.
- Uses a persistent, isolated Chrome profile to sync and send Messenger messages,
  with a visible login/recovery step and headless operation afterward.
- Retains the Meta JSON importer as an optional bulk historical seed.
- Reads iMessage/SMS conversations and progressively loads older history from
  the local Messages database.
- Refreshes the inbox and open conversation automatically while the app is visible.
- Distinguishes unread conversations from conversations awaiting your reply.
- Resolves participant names from the local macOS Contacts app.
- Sends replies in individual and group conversations through Messages.
- Reports a send as confirmed only after it appears in `chat.db`, and uses a
  persistent request ID to prevent duplicate sends when a request is retried.
- Shows local image attachments, clickable files, and previews for image and web URLs.
- Includes a demo inbox when macOS access has not been granted.
- Sorts conversations into People, Needs Attention, and Spam.
- Caches one profile per sender/thread and never reclassifies unchanged content.
- Lets you manually move a conversation; manual choices remain locked.

## Classification and cost control

TotalMessage applies the following order:

1. Reuse a manual choice.
2. Reuse the cached result when the latest message has not changed.
3. Apply high-confidence local rules for replies, security codes, transactional
   messages, promotions, and fundraising.
4. Reuse a stable sender profile when the new message does not contradict it.
5. Ask the configured API model only for unresolved messages.

The cache is stored at
`~/Library/Application Support/TotalMessage/classifications.db`. Set
`TOTALMESSAGE_DATA_DIR` to place it elsewhere. Delete the database if you want
to reset every learned classification.

Without `OPENAI_API_KEY`, the app still runs using local rules and places
uncertain senders in People with a pending marker. Keep `.env` private: it is
ignored by Git and the API key should never be committed.

## Configuration

- `TOTALMESSAGE_PORT=9000 uv run totalmessage` changes the local port.
- `TOTALMESSAGE_NO_BROWSER=1 uv run totalmessage` prevents automatic browser
  opening.
- `TOTALMESSAGE_NO_CONTACTS=1 uv run totalmessage` disables contact lookup.
- `IMESSAGE_DB_PATH=/path/to/chat.db uv run totalmessage` uses another
  Messages-compatible database, which is useful for testing.
- `TOTALMESSAGE_CLASSIFIER_MODEL=gpt-5.4-nano` changes the API classifier model.
- `TOTALMESSAGE_DATA_DIR=/path/to/data` changes TotalMessage's local data directory.
- `MESSENGER_POLL_SECONDS=20` changes the background Messenger polling interval.
- `MESSENGER_SYNC_CHAT_LIMIT=20` changes how many recent Messenger threads are checked.
- `MESSENGER_BROWSER_HEADLESS=0` keeps the Messenger browser visible after login for debugging.
- `MESSENGER_BROWSER_CHANNEL=chrome` selects the installed Chromium channel.
- `TOTALMESSAGE_NO_MESSENGER_BROWSER=1` disables automatic Messenger browser startup.
- `MESSENGER_EXPORT_PATH=/path/to/export.zip` imports a Messenger export at startup.
- `MESSENGER_OWNER_NAME="Your Name"` identifies your outgoing messages during a
  configured startup import.

## Development

```bash
uv run pytest
```

Messaging integrations implement `MessageProvider` in
`totalmessage/providers.py`. Provider-native chat IDs and cursors are opaque to
the API; adapters translate them to scoped public IDs and expose feature support
through `ProviderCapabilities`.
