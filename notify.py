"""Notifications via ntfy (https://ntfy.sh or a self-hosted server) and Pushover (https://pushover.net).

The settings live in the `settings` table and can be changed in the app (Settings). Every message goes to each
service that is set up. Only Pushover gets the camera picture: on a public ntfy server anyone who knows the topic
could see it.
"""
import base64
import json
import logging
import re
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing

log = logging.getLogger("bambu_monitor.notify")

# kind of notification -> setting that turns it on/off
KINDS = {"finish": "notify_finish", "failed": "notify_failed", "maintenance": "notify_maintenance",
         "paused": "notify_paused", "camera": "notify_camera", "filament": "notify_filament"}
LOW_PERCENT = 10   # a spool with this much left, or less, is low
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"
PUSHOVER_KEY_RE = re.compile(r"^[A-Za-z0-9]{30}$")   # application tokens and user keys alike
MAX_PICTURE = 5 * 1024 * 1024                        # Pushover's limit
SECRETS = ("ntfy_token", "pushover_token", "pushover_user")   # never shown on a page
URL_RE = re.compile(r"^https?://[^\s/?#]+(/[^\s?#]*)?$", re.I)


class NotifyError(Exception):
    pass


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would send the Authorization header along to the new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirects)


def server_of(url):
    """(scheme, host:port) of a URL, to see whether two URLs are the same server."""
    parts = urllib.parse.urlsplit((url or "").lower())
    return parts.scheme, parts.netloc


def load_settings(db):
    return {row[0]: row[1] for row in db.execute("SELECT key, value FROM settings")}


def save_settings(db, values):
    db.executemany("INSERT INTO settings (key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value", list(values.items()))


def low_percent(cfg):
    try:
        return min(99, max(1, int(cfg["low_percent"])))
    except (KeyError, TypeError, ValueError):
        return LOW_PERCENT


def services(cfg):
    """The services that are set up: {name: function that sends one message}."""
    out = {}
    if cfg.get("ntfy_url") and cfg.get("ntfy_topic"):
        out["ntfy"] = post
    if cfg.get("pushover_token") and cfg.get("pushover_user"):
        out["Pushover"] = post_pushover
    return out


def configured(cfg):
    return bool(services(cfg))


def link(cfg, path):
    """The address of a page for in a message, or None when the app's address is not filled in."""
    base = (cfg.get("app_url") or "").rstrip("/")
    return base + path if base and path else None


def enabled(cfg, kind):
    return configured(cfg) and cfg.get(KINDS[kind]) == "1"


def post(cfg, title, message, tags=(), priority=None, path=None, picture=None, urlopen=None, timeout=10):
    """Sends one notification through ntfy. Raises NotifyError on failure."""
    if "ntfy" not in services(cfg):
        raise NotifyError("ntfy is not set up (a URL and a topic are required).")
    body = {"topic": cfg["ntfy_topic"], "title": title[:250], "message": message[:4000]}
    if tags:
        body["tags"] = list(tags)
    if priority:
        body["priority"] = int(priority)
    if link(cfg, path):
        body["click"] = link(cfg, path)
    req = urllib.request.Request(cfg["ntfy_url"].rstrip("/"), data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "bambu-monitor"})
    if cfg.get("ntfy_token"):
        req.add_header("Authorization", f"Bearer {cfg['ntfy_token']}")
    try:
        with (urlopen or _opener.open)(req, timeout=timeout) as resp:
            resp.read(4096)
    except urllib.error.HTTPError as e:
        raise NotifyError(f"Sending the ntfy notification failed: HTTP {e.code}{_reason(e)}") from None
    except Exception as e:   # URLError, timeout, …
        raise NotifyError(f"Sending the ntfy notification failed: {e}") from None


def post_pushover(cfg, title, message, tags=(), priority=None, path=None, picture=None, urlopen=None, timeout=20):
    """Sends one notification through Pushover. `picture`: function that returns a JPEG or None, or None.
    Raises NotifyError on failure."""
    form = {"token": cfg["pushover_token"], "user": cfg["pushover_user"], "title": title[:250],
            "message": message[:1023] + "…" if len(message) > 1024 else message or title[:250]}
    if (priority or 0) >= 4 and cfg.get("pushover_loud") == "1":
        form["priority"] = "1"   # also makes a sound during quiet hours
    if link(cfg, path):
        form.update(url=link(cfg, path), url_title="Open in Bambu Monitor")
    jpeg = _picture(picture) if picture and cfg.get("pushover_photo", "1") == "1" else None
    if jpeg:
        try:
            return _send_pushover({**form, "attachment_base64": base64.b64encode(jpeg).decode(),
                                   "attachment_type": "image/jpeg"}, urlopen, timeout)
        except urllib.error.HTTPError as e:
            log.warning("Pushover refused the message with a picture (HTTP %s); sending it without", e.code)
        except Exception as e:
            raise NotifyError(f"Sending the Pushover notification failed: {e}") from None
    try:
        _send_pushover(form, urlopen, timeout)
    except urllib.error.HTTPError as e:
        raise NotifyError(f"Sending the Pushover notification failed: {_pushover_reason(e)}") from None
    except Exception as e:
        raise NotifyError(f"Sending the Pushover notification failed: {e}") from None


def _send_pushover(form, urlopen, timeout):
    req = urllib.request.Request(PUSHOVER_URL, data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"User-Agent": "bambu-monitor"})
    with (urlopen or _opener.open)(req, timeout=timeout) as resp:
        resp.read(4096)


def _picture(get):
    try:
        jpeg = get()
    except Exception as e:
        log.warning("no camera picture for the notification: %s", type(e).__name__)
        return None
    return jpeg if jpeg and len(jpeg) <= MAX_PICTURE else None


def _pushover_reason(err):
    """Pushover answers with JSON such as {"errors": ["application token is invalid"], "status": 0}."""
    try:
        errors = json.loads(err.read(4096)).get("errors")
        return "; ".join(str(e) for e in errors)[:300] or f"HTTP {err.code}"
    except Exception:
        return f"HTTP {err.code}"


def _reason(err):
    """The error reason from the server's response. ntfy answers with JSON such as
    {"code": 40009, "http": 400, "error": "…"}. Anything else is not shown: it is not from ntfy."""
    if 300 <= err.code < 400:
        return ": the server answers with a redirect; enter the final address"
    try:
        body = err.read(2048).decode("utf-8", "replace").strip()
    except Exception:
        return f" {err.reason}" if getattr(err, "reason", None) else ""
    try:
        data = json.loads(body)
        if isinstance(data, dict) and data.get("error"):
            code = f" (ntfy code {data['code']})" if data.get("code") else ""
            return f": {str(data['error'])[:300]}{code}"
    except ValueError:
        pass
    return f" {err.reason}" + (" — is this really an ntfy server?" if body else "")


class Notifier:
    """Reads the current settings for every notification and sends it (in the background by default),
    so that a slow or unreachable server does not hold up the listener."""

    def __init__(self, db_path, urlopen=None, background=True):
        self.db_path = db_path
        self.urlopen = urlopen
        self.background = background

    def settings(self):
        with closing(sqlite3.connect(self.db_path, timeout=30)) as db:
            return load_settings(db)

    def __call__(self, kind, title, message, **options):
        """`options`: tags, priority, path (page to link to) and picture, as for post_pushover()."""
        cfg = self.settings()
        if not enabled(cfg, kind):
            return False
        if self.background:
            threading.Thread(target=self._send, args=(cfg, title, message), kwargs=options,
                             daemon=True, name="notify").start()
        else:
            self._send(cfg, title, message, **options)
        return True

    def deliver(self, kind, title, message, **options):
        """Sends now and waits for it. True only when a service accepted the notification."""
        cfg = self.settings()
        return enabled(cfg, kind) and self._send(cfg, title, message, **options)

    def _send(self, cfg, title, message, **options):
        sent = False
        for name, send in services(cfg).items():   # one that fails does not stop the other
            try:
                send(cfg, title, message, urlopen=self.urlopen, **options)
            except NotifyError as e:
                log.warning("%s", e)
                continue
            log.info("%s notification sent: %s", name, title)
            sent = True
        return sent
