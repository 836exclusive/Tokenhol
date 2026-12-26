"""Private, standard-library-only sender for the multi-user notification service."""

import argparse
import base64
import ipaddress
import json
import os
import re
import shlex
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

EVENTS = {
    "completed": "codex.turn.completed",
    "permission": "codex.permission.requested",
}
TIMEOUT = 5
MAX_RESPONSE = 65536


class ClientError(Exception):
    """An error safe to display without disclosing credentials or hook input."""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_config() -> Path:
    return Path.home() / ".config" / "tokenhol" / "client.json"


def default_hooks() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "hooks.json"


def validate_server(server: str, allow_local_http: bool = False) -> str:
    """Require TLS and reject URL components that could expose credentials."""
    if not isinstance(server, str) or any(
        c.isspace() or ord(c) < 32 or ord(c) == 127 for c in server
    ):
        raise ClientError("Invalid server URL")
    try:
        parsed = urlsplit(server)
        hostname = parsed.hostname
        _ = parsed.port  # Validate malformed ports before making a request.
    except ValueError:
        raise ClientError("Invalid server URL") from None
    if (not hostname or parsed.username is not None or parsed.password is not None
            or any(delimiter in server for delimiter in ("?", "#", "\\"))):
        raise ClientError("Invalid server URL")
    loopback = hostname.lower() == "localhost"
    with suppress(ValueError):
        loopback = loopback or ipaddress.ip_address(hostname).is_loopback
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and allow_local_http and loopback
    ):
        raise ClientError("HTTPS is required (local HTTP requires --allow-local-http)")
    return server.rstrip("/")


def post_json(server: str, endpoint: str, payload: dict, token: str | None = None) -> dict:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(
        server + endpoint,
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers=headers,
        method="POST",
    )
    # Never forward a device token through a redirect or an environment-configured proxy.
    opener = build_opener(ProxyHandler({}), NoRedirects())
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise ClientError("Server response is too large")
            result = json.loads(data)
            if not isinstance(result, dict):
                raise ClientError("Invalid server response")
            return result
    except HTTPError as exc:
        # Do not expose server bodies or request headers in diagnostics.
        raise ClientError(f"Server rejected request (HTTP {exc.code})") from None
    except (URLError, TimeoutError, OSError, ValueError, RecursionError):
        raise ClientError("Could not contact notification server") from None


def write_private_json(path: Path, value: dict) -> None:
    path = path.expanduser().absolute()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tokenhol-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_credentials(path: Path) -> dict:
    path = path.expanduser().absolute()
    try:
        if path.is_symlink():
            raise ClientError("Credential file must not be a symbolic link")
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise ClientError("Credential file must be private; run chmod 600 on it")
        if path.stat().st_size > MAX_RESPONSE:
            raise ClientError("Invalid credential file")
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ClientError("Cannot read credential file; pair this device first") from None
    if not isinstance(value, dict):
        raise ClientError("Invalid credential file")
    server = validate_server(value.get("server"), value.get("allow_local_http") is True)
    token = value.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise ClientError("Invalid device token")
    return {**value, "server": server}


def pair_device(config: Path, server: str, code: str, label: str, local_http: bool) -> None:
    server = validate_server(server, local_http)
    if not code or len(code) > 256 or not 1 <= len(label.strip()) <= 80:
        raise ClientError("Provide a pairing code and a device label of 1–80 characters")
    result = post_json(server, "/v2/pair", {"code": code, "label": label.strip()})
    token = result.get("token")
    device_id = result.get("device_id")
    if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token)
            or not isinstance(device_id, str) or not 1 <= len(device_id) <= 128):
        raise ClientError("Invalid pairing response")
    write_private_json(config, {
        "server": server,
        "device_id": device_id,
        "token": token,
        "allow_local_http": local_http,
    })


def post_event(credentials: dict, event_type: str) -> None:
    post_json(credentials["server"], "/v2/events", {
        "event": event_type, "event_id": str(uuid4()),
    }, credentials["token"])


def send_notification(config: Path, event: str) -> None:
    # Hook stdin can contain prompts, project paths, and tool arguments. Never read or send it.
    post_event(read_credentials(config), EVENTS[event])


def windows_command(arguments: list[str]) -> str:
    """Use literal PowerShell arguments without cmd.exe metacharacter expansion."""
    script = "& " + " ".join("'" + value.replace("'", "''") + "'" for value in arguments)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return "powershell.exe -NoProfile -NonInteractive -EncodedCommand " + encoded


def notification_handler(handler: object, event: str) -> bool:
    """Recognize generated handlers even after the client or interpreter moves."""
    if (not isinstance(handler, dict) or handler.get("type") != "command"
            or handler.get("statusMessage") != "Tokenhol notification"
            or not isinstance(handler.get("command"), str)):
        return False
    try:
        arguments = shlex.split(handler["command"])
    except ValueError:
        return False
    return (len(arguments) == 7 and arguments[2:6] == ["notify", "--event", event, "--config"])


def install_hooks(config: Path, hooks_path: Path) -> None:
    read_credentials(config)
    hooks_path = hooks_path.expanduser().absolute()
    try:
        if hooks_path.is_symlink():
            raise ClientError("Hooks file must not be a symbolic link; no changes made")
        if hooks_path.exists():
            if hooks_path.stat().st_size > 1024 * 1024:
                raise ClientError("Existing hooks file is too large")
            document = json.loads(hooks_path.read_text(encoding="utf-8"))
        else:
            document = {}
    except (OSError, ValueError, RecursionError):
        raise ClientError("Cannot read existing hooks; no changes made") from None
    if not isinstance(document, dict) or not isinstance(document.get("hooks", {}), dict):
        raise ClientError("Invalid existing hooks configuration; no changes made")
    hooks = document.setdefault("hooks", {})
    script = str(Path(__file__).resolve())
    config = config.expanduser().absolute()
    for event_name, event in (("Stop", "completed"), ("PermissionRequest", "permission")):
        groups = hooks.setdefault(event_name, [])
        if not isinstance(groups, list) or any(
            not isinstance(group, dict) or not isinstance(group.get("hooks", []), list)
            for group in groups
        ):
            raise ClientError("Invalid existing hook handlers; no changes made")
        command = [sys.executable, script, "notify", "--event", event, "--config", str(config)]
        handler = {
            "type": "command", "command": shlex.join(command),
            "commandWindows": windows_command(command),
            "async": True, "timeout": 8, "statusMessage": "Tokenhol notification",
        }
        found = False
        for group in groups:
            for index, old in enumerate(group.get("hooks", [])):
                if notification_handler(old, event):
                    group["hooks"][index] = handler
                    found = True
        if not found:
            groups.append({"hooks": [handler]})
    write_private_json(hooks_path, document)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pair = commands.add_parser("pair", help="Link this computer using a code from /pair")
    pair.add_argument("--server", required=True)
    pair.add_argument("--code", required=True)
    pair.add_argument("--label", required=True)
    pair.add_argument("--allow-local-http", action="store_true", help="Loopback development only")
    notify = commands.add_parser("notify", help="Send a notification; hook failures fail open")
    notify.add_argument("--event", choices=EVENTS, required=True)
    install = commands.add_parser("install-hooks", help="Merge notification hooks into Codex hooks")
    install.add_argument("--hooks", type=Path, default=default_hooks())
    for command in (pair, notify, install):
        command.add_argument("--config", type=Path, default=default_config())
    args = parser.parse_args(argv)
    try:
        if args.command == "pair":
            pair_device(args.config, args.server, args.code, args.label, args.allow_local_http)
            print("Device paired. Run install-hooks to enable Codex notifications.")
        elif args.command == "install-hooks":
            install_hooks(args.config, args.hooks)
            print("Notification hooks installed. Review and trust them in Codex.")
        else:
            send_notification(args.config, args.event)
    except (ClientError, OSError):
        # A local permission or transport error must not echo input or change Codex decisions.
        print("Tokenhol: operation failed; check configuration and server availability.",
              file=sys.stderr)
        if args.command != "notify":
            return 1
    if args.command == "notify":
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
