"""Render entry point for the AffairsCloud Telegram bot."""

import codecs
import hashlib
import hmac
import json
import os
import re
import sys
import time
from collections import OrderedDict
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

from affairscloud_telegram_bot import MonthlyTelegramBot, TelegramClient, TelegramError


MAX_UPDATE_SIZE = 65_536
MAX_REMEMBERED_UPDATES = 512
SECRET_HEADER = "HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"


def render_webhook_url(base_url):
    try:
        url = urlsplit(base_url)
    except ValueError:
        url = urlsplit("")
    host = url.hostname or ""
    if (url.scheme != "https" or url.netloc != host or not host.endswith(".onrender.com")
            or url.path not in {"", "/"} or url.query or url.fragment):
        raise ValueError("Render must supply the service's HTTPS RENDER_EXTERNAL_URL.")
    return f"https://{host}/telegram"


def register_webhook(client, url, secret):
    current_url = client.call("getWebhookInfo")["url"]
    if current_url and current_url != url:
        raise ValueError("This token already has a webhook at a different URL. Use a new bot or remove the old webhook.")
    result = client.call("setWebhook", {
        "url": url,
        "secret_token": secret,
        "allowed_updates": ["message"],
        "max_connections": 1,
        "drop_pending_updates": False,
    })
    if result is not True:
        raise ValueError("Telegram did not accept the webhook.")


class WebhookApp:
    def __init__(self, bot, secret):
        self.bot = bot
        self.secret = secret.encode("ascii")
        self.ready = Event()
        self.setup_status = "Connecting to Telegram.\n"
        self.processing = Lock()
        self.completed = OrderedDict()

    @staticmethod
    def response(start, status, message, **headers):
        body = message.encode("utf-8")
        response_headers = [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ]
        response_headers.extend((name.replace("_", "-"), str(value)) for name, value in headers.items())
        start(status, response_headers)
        return [body]

    def __call__(self, request, start):
        method = request["REQUEST_METHOD"]
        path = request["PATH_INFO"]
        if method == "GET" and path == "/health":
            return self.response(start, "200 OK", "Web server healthy\n")
        if method == "GET" and path in {"/", "/ready"}:
            if self.ready.is_set():
                return self.response(start, "200 OK", "Telegram webhook ready\n")
            return self.response(start, "503 Service Unavailable", self.setup_status)
        if path != "/telegram":
            return self.response(start, "404 Not Found", "Not found\n")
        if method != "POST":
            return self.response(start, "405 Method Not Allowed", "Use POST\n", Allow="POST")

        header = request.get(SECRET_HEADER, "").encode("utf-8")
        if not hmac.compare_digest(header, self.secret):
            return self.response(start, "403 Forbidden", "Forbidden\n")

        try:
            size = int(request.get("CONTENT_LENGTH") or 0)
        except ValueError:
            size = -1
        if size > MAX_UPDATE_SIZE:
            return self.response(start, "413 Payload Too Large", "Update too large\n")
        if size <= 0:
            return self.response(start, "400 Bad Request", "Expected a Telegram update\n")
        try:
            update = json.loads(request["wsgi.input"].read(size))
        except (OSError, ValueError):
            return self.response(start, "400 Bad Request", "Invalid JSON\n")
        update_id = update.get("update_id") if isinstance(update, dict) else None
        if type(update_id) is not int or update_id < 0:
            return self.response(start, "400 Bad Request", "Invalid Telegram update ID\n")

        if not self.processing.acquire(blocking=False):
            return self.response(start, "503 Service Unavailable", "Busy\n", Retry_After=2)
        try:
            if update_id not in self.completed:
                try:
                    self.bot.handle(update)
                except TelegramError as error:
                    print(f"Telegram reply failed: {error}", file=sys.stderr, flush=True)
                    if error.code not in {400, 403}:
                        return self.response(
                            start, "503 Service Unavailable", "Telegram reply needs a retry\n",
                            Retry_After=max(2, error.retry_after),
                        )
                self.completed[update_id] = None
                if len(self.completed) > MAX_REMEMBERED_UPDATES:
                    self.completed.popitem(last=False)
            # An authenticated, handled update confirms this worker can serve Telegram,
            # even if its own startup registration is still pending.
            self.ready.set()
            return self.response(start, "200 OK", "OK\n")
        finally:
            self.processing.release()

    def register_in_background(self, client, url, secret):
        # Begin serving health checks while the first Telegram connection is made.
        while True:
            stage = "bot identity check"
            try:
                username = client.username()
                stage = "webhook registration"
                register_webhook(client, url, secret)
            except ValueError as error:
                self.setup_status = "Telegram webhook setup stopped. Check the Render logs.\n"
                print(f"Webhook setup stopped. {error}", file=sys.stderr, flush=True)
                return
            except TelegramError as error:
                print(f"Telegram {stage} failed: {error}", file=sys.stderr, flush=True)
                if error.code in {400, 401, 403, 404, 409}:
                    self.setup_status = (
                        f"Telegram {stage} stopped (code {error.code}). Check the Render logs.\n"
                    )
                    if stage == "bot identity check" and error.code in {401, 404}:
                        print("Check TELEGRAM_BOT_TOKEN in Render's Environment settings.",
                              file=sys.stderr, flush=True)
                    else:
                        print("Check the Render webhook settings.", file=sys.stderr, flush=True)
                    return
                self.setup_status = f"Retrying Telegram {stage}. {error}\n"
                time.sleep(max(5, error.retry_after))
            else:
                self.ready.set()
                print(f"Bot ready. Share https://t.me/{username}", flush=True)
                return


def create_app():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN to the bot's current token in Render.")
    render_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if not render_secret:
        raise RuntimeError("Set TELEGRAM_WEBHOOK_SECRET in Render or deploy with the Blueprint.")
    # Render-generated secrets are base64. This yields a stable Telegram-compatible value.
    secret = hashlib.sha256(render_secret.encode("utf-8")).hexdigest()
    url = render_webhook_url(os.environ.get("RENDER_EXTERNAL_URL", ""))
    # Initialize the hostname codec before registration and request threads use sockets.
    codecs.lookup("idna")
    client = TelegramClient(token)
    app = WebhookApp(MonthlyTelegramBot(client), secret)
    Thread(target=app.register_in_background, args=(client, url, secret), daemon=True).start()
    return app
