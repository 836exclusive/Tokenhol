# Shared hook notifications

The optional shared service sends Codex turn-end and approval-request notices
to each user's private Telegram chat. It does not read usage limits, run Codex,
or store OpenAI credentials. The existing limit monitor and signed single-user
`/v1/events` receiver remain separate and unchanged.

```text
Local Codex hook → local Tokenhol client → HTTPS relay → user's Telegram chat
```

The client sends only an event type and a random event ID. It does not read or
forward hook stdin, which may contain prompts, project paths, tool arguments,
or assistant text. Notices use fixed server-side text. A turn-end notice means
Codex finished a response, not that every task requirement was verified.
An approval notice cannot be used to approve or execute a command in Telegram.

## Deploy the relay

Use Docker Compose v2 and a **dedicated Telegram bot** created with BotFather.
Run only one service instance for that bot and database. Do not share the bot
with another `getUpdates` process or a Telegram webhook consumer. If reusing
a bot that has a webhook, remove its webhook before starting this service.
The single-user reset monitor may continue using its own bot and credentials.

From the repository directory on the server:

```bash
cp .env.multiuser.example .env.multiuser
chmod 600 .env.multiuser
nano .env.multiuser
docker compose --env-file .env.multiuser -p tokenhol-multiuser -f compose.multiuser.yaml up -d --build
```

Set `TELEGRAM_BOT_TOKEN` in `.env.multiuser`. No `TELEGRAM_CHAT_ID`,
`TASK_NOTIFY_KEY`, Codex login, or Yandex credential is needed. Keep this file
private and outside version control.

The container uses a persistent `multiuser_data` volume and runs as a non-root
user with a read-only root filesystem. It exposes only `127.0.0.1:18766` on
the Docker host. It does not mount the reset monitor's Codex credential volume.
The shared service never invokes the globally configured Yandex scenarios.

Place an HTTPS reverse proxy in front of this listener. Preserve `/v2/pair`
and `/v2/events` when forwarding to `http://127.0.0.1:18766`. Configure:

- A valid TLS certificate; clients require HTTPS for remote servers.
- A 1 KiB request body limit, connection limits, request rate limits, and
  finite read/write/upstream timeouts. Allow enough upstream time for a
  Telegram send, which has a 10-second client timeout.
- No logging of authorization headers, request/response bodies, or pairing
  credentials. The application disables HTTP access logging.

Never expose the raw HTTP listener publicly. Requests have strict JSON schemas;
compression is not accepted. The service has a shared pairing limit of 30
requests per minute, in addition to the reverse proxy's controls. Event
admission is limited to ten per minute per user across all their devices.
Operators must also account for Telegram's bot-wide delivery limits as usage
grows; this service does not provide a durable delivery queue.

For a Python deployment instead of Docker, Python 3.12 or newer is required:

```bash
python -m pip install '.[notify]'
```

Run `tokenhol-service` with `TELEGRAM_BOT_TOKEN` in the environment. Configure
`TOKENHOL_DATABASE` to a private, persistent SQLite path, `TOKENHOL_HOST` to the
desired bind address, and `TOKENHOL_PORT` to the HTTP port. Defaults are
`/app/data/multiuser.sqlite3`, `127.0.0.1`, and `8765`. Docker Compose overrides
the bind address to `0.0.0.0` inside its container while publishing only on the
host's loopback interface. The entry point
creates the database parent directory and applies a private process umask.

## Connect a computer

The computer running Codex needs Python 3.12 or newer and a Codex version/client
that supports command hooks for `Stop` and `PermissionRequest`. See the
[Codex hook documentation](https://developers.openai.com/codex/hooks).
Support and managed policy vary by installation; hook installation alone
does not enable these events in an unsupported or policy-restricted client.

1. Open a private chat with the dedicated Telegram bot and send `/start`.
2. Send `/pair`. The bot returns an opaque, single-use code valid for ten
   minutes. Creating another code invalidates the previous unused code.
3. Keep `tokenhol_client.py` in a stable local location. It uses only Python's
   standard library; copying that file is sufficient. Run:

   ```bash
   python /absolute/path/tokenhol_client.py pair --server https://notify.example.com --code CODE_FROM_BOT --label "My laptop"
   python /absolute/path/tokenhol_client.py install-hooks
   ```

4. Review and trust the installed hooks in Codex. The installer merges
   asynchronous `Stop` and `PermissionRequest` command handlers into
   `~/.codex/hooks.json`, or `$CODEX_HOME/hooks.json` when set. Other hook groups
   and configuration fields are preserved. Re-running the installer updates
   its existing handlers. Do not move the script or Python interpreter after
   installation without running the installer again.

The client stores the device token in `~/.config/tokenhol/client.json`, with
private permissions on POSIX. Use `--config /private/path/client.json` on each
client command for another location and `install-hooks --hooks /path/hooks.json`
for another hooks file. The installed command remembers the selected config
path. On Windows, secure the config directory with your user account's ACLs.
Treat the local file as a secret and do not commit it. The pairing code passed
on the command line can appear in local history/process listings until it is
used or expires; keep it private too.

If the package is installed, `tokenhol-client` is equivalent to invoking the
script. Both forms use the same local config. Test each fixed notice with:

```bash
python /absolute/path/tokenhol_client.py notify --event completed
python /absolute/path/tokenhol_client.py notify --event permission
```

Hook sends have a five-second network timeout and fail open: a notification
failure does not approve, deny, or block the Codex operation. The hook prints
an empty JSON object and uses a generic diagnostic on failure. Success of the
hook process is therefore not a delivery receipt; check Telegram and server
availability. Background hooks may be cancelled when a Codex session exits.
For loopback development only, `pair --allow-local-http --server
http://127.0.0.1:18766 ...` permits HTTP and saves that exception in the config.
Remote HTTP, URL credentials, and redirects are rejected.

## Manage access in Telegram

Only private chat commands from the Telegram user's own account are accepted.
Group chats and bot senders cannot register recipients.

| Command | Effect |
|---|---|
| `/start`, `/help` | Show available commands. |
| `/pair` | Create a ten-minute, single-use device connection code. |
| `/devices` | List this user's active device IDs and labels. |
| `/revoke ID` | Revoke one of this user's devices. Reconnect with a new code if needed. |
| `/off` | Disable event admission and invalidate pending pairing codes. |
| `/on` | Re-enable existing, unrevoked devices. |

Use `/on` before pairing if notifications were disabled. An accepted event
already being delivered may finish after `/off` or `/revoke`.
Revocation only affects the selected device; it cannot change another user's
devices. If a local credential file is lost or exposed, revoke its device
and pair again. Telegram identity is the account boundary: protect that account.

## HTTP protocol

Both endpoints accept UTF-8 `application/json` objects with only the documented
fields. `POST /v2/pair` accepts `{"code":"CODE_FROM_BOT","label":"My laptop"}`
and returns `{"device_id":"UUID","token":"DEVICE_TOKEN"}` once. Labels must
be printable, nonblank text of at most 80 characters. Pairing responses carry
`Cache-Control: no-store`; do not log their bodies.

`POST /v2/events` requires `Authorization: Bearer DEVICE_TOKEN` and accepts:

```json
{"event":"codex.turn.completed","event_id":"29f19564-9560-4bdb-9155-77d006f4aaad"}
```

The other supported event is `codex.permission.requested`. Generate a fresh,
canonical random UUID v4 for each actual event; the UUID above is only an
example. Recipient identity comes exclusively from the device token.
`chat_id`, message text, and other extra fields are rejected. Success returns
`{"ok":true}`. Common errors are `401` for invalid credentials, `409` for an
already reserved event, `429` for admission limits, `502` for failed or
uncertain Telegram delivery, and `503` for unavailable storage. A server
error does not make blind retries safe; see delivery semantics below.

## Storage, delivery, and backups

SQLite stores Telegram user/chat IDs, enabled status, device IDs and labels,
hashes of random device tokens and pairing codes, delivery reservations, and
the Telegram polling offset. It does not store raw device tokens or raw
pairing codes. This still contains personal information and must be protected
along with backups. Changing the bot token does not revoke existing device
tokens; use `/revoke` when removing a device.

Each accepted `(device_id, event_id)` reserves one delivery attempt **before**
Telegram is called. Duplicates are rejected for a 15-minute retention window.
The reservation survives a restart. Failed or uncertain sends are not retried
automatically, so an outage or crash can lose a notice. A timeout may mean
Telegram accepted the message even though the relay did not receive its
response. Do not blindly retry with a new event ID. The local client does not
retry sends. Optional GIF failure does not invalidate a delivered text.

The relay reserves the Telegram polling offset before handling each command,
so uncertain command replies and a restart do not replay device-management
side effects. If a `/pair` reply is lost, send `/pair` again for a new code.

The database uses SQLite WAL. Back up with SQLite's backup API, or stop the
service and back up the entire persistent volume together, including any
`-wal` and `-shm` files. Do not copy only a running `.sqlite3` file. For example,
after stopping:

```bash
docker compose --env-file .env.multiuser -p tokenhol-multiuser -f compose.multiuser.yaml stop
```

Use your deployment's volume backup procedure, then start with the same
`up -d` command shown above. Keep the bot token separately in a secret backup.
Do not run `down -v` unless you intend to delete all users, devices, and event
state. Restore into one instance with the same bot identity. No automatic
migration from a single-user `TASK_NOTIFY_KEY` or `TELEGRAM_CHAT_ID` occurs;
existing users connect explicitly through `/pair`.

## Verification

Run the project's lint and test commands from the repository root:

```bash
python -m pip install -e '.[dev]'
python -m ruff check .
python -m pytest -v
```

Automated tests use temporary databases and mocked Telegram transports. They
do not prove a live bot, TLS proxy, or a particular Codex client's hook support.
Before inviting users, connect one computer and check both actual events in
Codex, notification delivery, `/off` and `/on`, and device revocation. Check
that no prompts, commands, or project paths appear in the relay's logs.
