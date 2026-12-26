"""Opt-in, single-instance multiuser notification relay; no Codex credentials."""

import asyncio
import json
import os
import re
import sqlite3
import time
from contextlib import suppress
from pathlib import Path
from uuid import UUID

import httpx
from aiohttp import web

from tokenhol import send_animation, send_telegram
from tokenhol_store import Store

EVENT_MESSAGES = {
    "codex.turn.completed": "Codex закончил ответ!",
    "codex.permission.requested": "Codex запрашивает разрешение!",
}
MAX_BODY = 1024
STATE = web.AppKey("service", object)
HELP = (
    "Tokenhol: уведомления Codex без передачи авторизации OpenAI.\n"
    "/pair — подключить компьютер (одноразовый код на 10 минут)\n"
    "/devices — список устройств\n/revoke ID — отозвать устройство\n"
    "/off — выключить уведомления\n/on — включить уведомления\n"
    "Код подключения вводите только в локальный клиент Tokenhol."
)


class Service:
    """Keep HTTP transport and control-plane state scoped to this process."""

    def __init__(self, store, token, client):
        self.store = store
        self.token = token
        self.client = client
        self.pair_window = 0
        self.pair_requests = 0

    def allow_pair(self, now):
        # One bounded counter, independent of user-supplied forwarding headers.
        if now - self.pair_window >= 60 or now < self.pair_window:
            self.pair_window = now
            self.pair_requests = 0
        self.pair_requests += 1
        return self.pair_requests <= 30

    async def deliver(self, chat_id, event_type):
        await send_telegram(self.client, self.token, chat_id, EVENT_MESSAGES[event_type])
        env_name = {
            "codex.turn.completed": "TELEGRAM_TASK_ANIMATION_FILE_ID",
            "codex.permission.requested": "TELEGRAM_PERMISSION_ANIMATION_FILE_ID",
        }[event_type]
        try:
            await send_animation(self.client, self.token, chat_id, env_name=env_name)
        except (RuntimeError, httpx.HTTPError, TimeoutError):
            # The text was delivered: an optional animation never fails the event.
            print("[WARN] Optional animation delivery failed", flush=True)

    async def command(self, update):
        """Accept identity and destination exclusively from a private Telegram update."""
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            return
        user, chat = message.get("from"), message.get("chat")
        if not isinstance(user, dict) or not isinstance(chat, dict):
            return
        user_id, chat_id = user.get("id"), chat.get("id")
        if (chat.get("type") != "private" or user.get("is_bot") is not False
                or type(user_id) is not int or user_id <= 0 or user_id != chat_id):
            return
        text = message.get("text", "")
        if not isinstance(text, str) or not text.startswith("/"):
            return
        parts = text.split()
        command = parts[0]
        # Private chats do not require @bot addressing; reject ambiguous destinations.
        if "@" in command:
            return
        await asyncio.to_thread(self.store.ensure_user, user_id, chat_id)
        if command in {"/start", "/help"}:
            reply = HELP
        elif command == "/pair" and len(parts) == 1:
            code = await asyncio.to_thread(self.store.create_pairing, user_id, int(time.time()))
            reply = f"Код подключения (10 минут, одноразовый):\n{code}"
        elif command == "/devices" and len(parts) == 1:
            devices = await asyncio.to_thread(self.store.list_devices, user_id)
            reply = "Устройства:\n" + "\n".join(
                f"{item['id']} — {item['label']}" for item in devices
            ) if devices else "Подключённых устройств нет. Используйте /pair."
            # Bound a response even if an account has accumulated many devices.
            reply = reply[:4000]
        elif command == "/revoke" and len(parts) == 2:
            revoked = await asyncio.to_thread(self.store.revoke_device, user_id, parts[1])
            reply = "Устройство отозвано." if revoked else "Устройство не найдено."
        elif command in {"/off", "/on"} and len(parts) == 1:
            await asyncio.to_thread(self.store.set_enabled, user_id, command == "/on")
            reply = "Уведомления включены." if command == "/on" else "Уведомления выключены."
        else:
            reply = HELP
        await send_telegram(self.client, self.token, chat_id, reply)

    async def poll(self):
        """Long poll Telegram with a durable offset and no retries of handled commands."""
        offset = None
        delay = 1
        while True:
            try:
                # A transient database lock at startup must not kill the polling task.
                if offset is None:
                    offset = await asyncio.to_thread(self.store.get_poll_offset)
                response = await self.client.post(
                    f"https://api.telegram.org/bot{self.token}/getUpdates",
                    json={"offset": offset, "timeout": 25, "allowed_updates": ["message"]},
                    timeout=35,
                )
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    raise RuntimeError("Telegram polling rejected")
                updates = payload.get("result")
                if not isinstance(updates, list):
                    raise RuntimeError("Invalid Telegram polling response")
                for update in updates:
                    if (not isinstance(update, dict)
                            or type(update.get("update_id")) is not int):
                        continue
                    update_id = update["update_id"]
                    if update_id < offset:
                        continue
                    # Reserve before commands: delivery uncertainty must not replay side effects.
                    next_offset = update_id + 1
                    await asyncio.to_thread(self.store.set_poll_offset, next_offset)
                    # Do not skip unhandled commands when the reservation write fails.
                    offset = next_offset
                    try:
                        await self.command(update)
                    except (RuntimeError, httpx.HTTPError, TimeoutError, sqlite3.Error):
                        print("[WARN] Telegram command failed", flush=True)
                delay = 1
            except (RuntimeError, httpx.HTTPError, TimeoutError, ValueError, sqlite3.Error):
                print("[WARN] Telegram polling unavailable", flush=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)


async def read_object(request):
    if request.content_type != "application/json" or request.headers.get("Content-Encoding"):
        raise web.HTTPUnsupportedMediaType(text='{"error":"unsupported content"}',
                                           content_type="application/json")
    try:
        body = json.loads(await request.read())
    except (ValueError, UnicodeError, RecursionError):
        raise web.HTTPBadRequest(text='{"error":"invalid JSON"}',
                                 content_type="application/json") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text='{"error":"invalid object"}',
                                 content_type="application/json")
    return body


async def pair(request):
    service = request.app[STATE]
    now = int(time.time())
    if not service.allow_pair(now):
        return web.json_response({"error": "rate limited"}, status=429)
    body = await read_object(request)
    if (set(body) != {"code", "label"} or not isinstance(body["code"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", body["code"])
            or not isinstance(body["label"], str) or not 1 <= len(body["label"]) <= 80
            or not body["label"].strip()
            or not body["label"].isprintable()):
        return web.json_response({"error": "invalid pairing"}, status=400)
    try:
        result = await asyncio.to_thread(service.store.pair, body["code"], body["label"], now)
    except sqlite3.Error:
        return web.json_response({"error": "state unavailable"}, status=503)
    if result is None:
        return web.json_response({"error": "invalid or expired code"}, status=401)
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def receive_event(request):
    service = request.app[STATE]
    authorization = request.headers.get("Authorization", "")
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{32,256}", authorization):
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        device = await asyncio.to_thread(service.store.authenticate, authorization[7:])
    except sqlite3.Error:
        return web.json_response({"error": "state unavailable"}, status=503)
    if device is None:
        return web.json_response({"error": "unauthorized"}, status=401)
    body = await read_object(request)
    try:
        if set(body) != {"event", "event_id"} or body["event"] not in EVENT_MESSAGES:
            raise ValueError
        event_id = body["event_id"]
        if (not isinstance(event_id, str) or str(UUID(event_id)) != event_id
                or UUID(event_id).version != 4):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        return web.json_response({"error": "invalid event"}, status=400)
    device_id = device["device_id"]
    try:
        result = await asyncio.to_thread(service.store.claim_event, device_id, event_id,
                                         int(time.time()))
    except sqlite3.Error:
        return web.json_response({"error": "state unavailable"}, status=503)
    failures = {
        "duplicate": (409, "already reserved"),
        "rate_limited": (429, "rate limited"),
        "unauthorized": (401, "unauthorized"),
    }
    if result != "accepted":
        status, message = failures.get(result, (503, "state unavailable"))
        return web.json_response({"error": message}, status=status)
    try:
        await service.deliver(device["chat_id"], body["event"])
    except (RuntimeError, httpx.HTTPError, TimeoutError):
        with suppress(sqlite3.Error):
            await asyncio.to_thread(service.store.record_delivery, device_id, event_id, "failed")
        return web.json_response({"error": "delivery failed"}, status=502)
    try:
        await asyncio.to_thread(service.store.record_delivery, device_id, event_id, "sent")
    except sqlite3.Error:
        # Reservation persists; never retry an already delivered message on state-write failure.
        print("[WARN] Delivery status could not be persisted", flush=True)
    return web.json_response({"ok": True})


def create_app(store, token, *, client=None, polling=True):
    """Create a relay. Tests may inject an HTTP transport and disable Telegram polling."""
    app = web.Application(client_max_size=MAX_BODY, handler_args={"auto_decompress": False})
    service = Service(store, token, client)
    app[STATE] = service

    async def lifecycle(_app):
        owned_client = client is None
        if owned_client:
            service.client = httpx.AsyncClient(timeout=10, trust_env=False)
        task = asyncio.create_task(service.poll()) if polling else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if owned_client:
                await service.client.aclose()

    app.cleanup_ctx.append(lifecycle)
    app.router.add_post("/v2/pair", pair)
    app.router.add_post("/v2/events", receive_event)
    return app


def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required")
    os.umask(0o077)
    path = Path(os.environ.get("TOKENHOL_DATABASE", "/app/data/multiuser.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    try:
        port = int(os.environ.get("TOKENHOL_PORT", "8765"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("Invalid TOKENHOL_PORT") from None
    web.run_app(create_app(store, token), host=os.environ.get("TOKENHOL_HOST", "127.0.0.1"),
                port=port, access_log=None, print=None, shutdown_timeout=15)


if __name__ == "__main__":
    main()
