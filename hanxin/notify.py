"""Notifications: every event reaches the phone at most once.

Sources: background task reports (worker.py), answers to messages sent from the lock
screen, and the "your answer is ready" note when the app was closed mid-turn.

Rules
  * Every event has an id. The store (SQLite, ~/.hanxin/state/events.db) inserts it once;
    a second delivery of the same id is dropped, even across restarts and processes.
  * Every event is kept for the app's inbox (GET /api/events), pushed or not.
  * Push goes through the hanxin push relay: POST {relay}/v1/push with
    {"device_token", "sandbox", "payload"}; the relay signs it for Apple. If no relay is
    configured or no phone is registered, the event is only stored (the app shows it in
    its inbox on next open).
  * Quiet hours (default 22:00-08:30, this Mac's local time): only urgent events (a task
    blocked or asking a question marked urgent) and direct replies push; the rest is held
    and sent as one summary when quiet hours end.

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, time as dtime
from pathlib import Path

import config

TIERS = ("red", "yellow", "info", "reply")


# ---------------------------------------------------------------------------
# Event store
# ---------------------------------------------------------------------------

class EventStore:
    def __init__(self, path: Path | None = None):
        path = path or (config.state_dir() / "events.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("""CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, ts REAL, task INTEGER, text TEXT, channel TEXT DEFAULT '',
                tier TEXT DEFAULT 'info', status TEXT DEFAULT 'sent', sent_ts REAL, meta TEXT)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS devices (
                token TEXT PRIMARY KEY, sandbox INTEGER, ts REAL)""")
            # Live Activity tokens are accepted and kept (the app registers them), but this
            # server does not drive Live Activities: the relay only sends ordinary alerts.
            self.db.execute("""CREATE TABLE IF NOT EXISTS activity_tokens (
                token TEXT PRIMARY KEY, kind TEXT, sandbox INTEGER, ts REAL)""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)""")
            self.db.commit()

    def claim(self, event_id: str, task: int | None, text: str, tier: str = "info") -> bool:
        """Record the event; False if this id was already seen (do not send again)."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO events (id, ts, task, text, tier) "
                                  "VALUES (?, ?, ?, ?, ?)", (event_id, time.time(), task, text, tier))
            self.db.commit()
            return cur.rowcount == 1

    def mark(self, event_id: str, channel: str) -> None:
        with self.lock:
            self.db.execute("UPDATE events SET channel = ?, status = 'sent', sent_ts = ? WHERE id = ?",
                            (channel, time.time(), event_id))
            self.db.commit()

    def set_meta(self, event_id: str, meta: dict) -> None:
        with self.lock:
            self.db.execute("UPDATE events SET meta = ? WHERE id = ?",
                            (json.dumps(meta, ensure_ascii=False), event_id))
            self.db.commit()

    def hold(self, event_id: str) -> None:
        with self.lock:
            self.db.execute("UPDATE events SET status = 'queued' WHERE id = ?", (event_id,))
            self.db.commit()

    def queued(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT id, ts, task, text, tier FROM events WHERE status = 'queued' "
                                   "ORDER BY ts").fetchall()
        return [dict(zip(("id", "ts", "task", "text", "tier"), r)) for r in rows]

    def recent(self, limit: int = 50) -> list[dict]:
        """Newest first, for the app's inbox (summary digests themselves are left out: their
        items are listed one by one). meta is decoded JSON, or {}."""
        with self.lock:
            rows = self.db.execute("SELECT id, ts, task, text, channel, tier, status, meta FROM events "
                                   "WHERE text != 'batch' ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(zip(("id", "ts", "task", "text", "channel", "tier", "status", "meta"), r))
            try:
                d["meta"] = json.loads(d["meta"]) if d["meta"] else {}
            except ValueError:
                d["meta"] = {}
            out.append(d)
        return out

    def add_device(self, token: str, sandbox: bool) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO devices VALUES (?, ?, ?)", (token, int(sandbox), time.time()))
            self.db.commit()

    def devices(self) -> list:
        with self.lock:
            rows = self.db.execute("SELECT token, sandbox FROM devices").fetchall()
        return [(t, bool(s)) for t, s in rows]

    def drop_device(self, token: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM devices WHERE token = ?", (token,))
            self.db.commit()

    def add_activity_token(self, token: str, kind: str, sandbox: bool) -> None:
        if kind in ("ended", "off"):
            with self.lock:
                self.db.execute("DELETE FROM activity_tokens WHERE kind = 'update'" if kind == "ended"
                                else "DELETE FROM activity_tokens")
                self.db.commit()
            return
        if kind not in ("start", "update"):
            raise ValueError("kind must be start / update / ended / off")
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO activity_tokens VALUES (?, ?, ?, ?)",
                            (token, kind, int(sandbox), time.time()))
            self.db.commit()

    def get(self, key: str) -> str | None:
        with self.lock:
            r = self.db.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
        return r[0] if r else None

    def put(self, key: str, value: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, value))
            self.db.commit()


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

TITLE_MAX = 60      # one line on a lock screen / inbox row


def headline(lead: str, gist: str, cfg: dict | None = None) -> str:
    """"<lead>: <gist>" ("<lead>：<gist>" in Chinese), cut to one readable line. Every
    notification's first line says what happened or what is needed, so it can be acted on
    without opening it. The lead keeps its tier emoji and "#N": the app sorts by them."""
    sep = config.t(cfg or {}, ": ", "：")
    room = max(10, TITLE_MAX - len(lead) - len(sep))
    gist = " ".join(gist.split())
    return f"{lead}{sep}{gist if len(gist) <= room else gist[:room - 1] + '…'}"


def first_sentence(text: str) -> str:
    """The first line / sentence of a reply, markdown markers stripped."""
    for line in text.strip().splitlines():
        line = re.sub(r"^[#>*\-\s\d.、]+", "", line).replace("**", "").replace("`", "").strip()
        if line:
            return re.split(r"(?<=[。！？!?])\s*|(?<=\.)\s+", line, maxsplit=1)[0]
    return ""


def task_of(text: str) -> int | None:
    """Task reports start with "✅ #12 ..." / "❌ #12 ...": pick the task number."""
    m = re.match(r"^\W{0,3}\s*#(\d+)", text.strip())
    return int(m[1]) if m else None


def asks_user(text: str) -> bool:
    """Did a conversation end its turn on a question to the user?

    Counted: the text ends with a question mark, or ends with numbered choices that come
    right after a question mark. NOT counted: a summary that ends with a numbered list of
    what was done, or versions like "1.2 and 2.0". Works on flattened text.
    """
    flat = " ".join((text or "").split()).rstrip("*_` ")
    if not flat:
        return False
    if flat.endswith(("？", "?")):
        return True
    q = max(flat.rfind("？"), flat.rfind("?"))
    if q < 0:
        return False
    rest = flat[q + 1:].strip()
    n = r"(?:[.)]\s+|[、）]\s*)"
    return (len(rest) <= 240 and re.match(rf"(?:\*\*)?1{n}\S", rest) is not None
            and re.search(rf"\s(?:\*\*)?2{n}\S", rest) is not None)


def tier_of(text: str) -> str:
    """Urgency of an event from its first line: red (interrupt now), yellow, info, reply."""
    head = text.strip()[:300]
    if "🔴" in head:
        return "red"
    if "【决策" in head or "【求助" in head or head.startswith("🙋"):
        return "yellow" if "🟡" in head else "red"
    if head.startswith("💬"):
        return "reply"
    return "info"


# ---------------------------------------------------------------------------
# Push payload (the iPhone app registers categories PICK2, PICK3, APPROVE, REPLY)
# ---------------------------------------------------------------------------

def push_extras(task: int | None, actions: dict | None, meta: dict | None) -> dict:
    """Category + deep-link fields for an alert. Never invents a target."""
    meta = meta or {}
    out: dict = {}
    if actions and actions.get("task") is not None:
        out["task"] = int(actions["task"])
        opts = [str(o) for o in actions.get("options") or []][:3]
        out["options"] = opts
        out["category"] = ("APPROVE" if actions.get("approve") else
                           "PICK3" if len(opts) >= 3 else "PICK2" if len(opts) == 2 else "REPLY")
        return out
    if task is not None:
        out["task"] = task
    if meta.get("troop"):
        out["troop"] = meta["troop"]
        out["topic"] = meta.get("topic", "")
        if meta.get("waiting"):
            out["category"] = "REPLY"
    if meta.get("kind") == "chat":
        out["chat"] = True
        out["category"] = "REPLY"
    return out


def apns_payload(text: str, task: int | None, extras: dict | None = None) -> dict:
    """The APNs JSON body: alert title = first line, body = the rest (short), plus the
    category for action buttons and the deep-link target the app opens on tap."""
    extras = dict(extras or {})
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    title = lines[0][:80] if lines else "韩信"
    body = " ".join(lines[1:])[:180] if len(lines) > 1 else ""
    opts = extras.get("options") or []
    if opts:                                   # the buttons only say "1" / "2": show the choices
        body = (body[:120] + "\n" if body else "") + " ".join(f"{i}. {o[:24]}" for i, o in enumerate(opts, 1))
    aps: dict = {"alert": {"title": title, "body": body}, "sound": "default"}
    if extras.get("category"):
        aps["category"] = extras.pop("category")
    if task is not None or extras.get("task") is not None:
        aps["thread-id"] = f"task-{task if task is not None else extras['task']}"   # grouped per task
    elif extras.get("troop"):
        aps["thread-id"] = f"troop-{extras['troop'][:8]}"
    task = task if task is not None else extras.get("task")
    return {"aps": aps, "task": task, **{k: v for k, v in extras.items() if k != "task"}}


# ---------------------------------------------------------------------------
# Push relay
# ---------------------------------------------------------------------------

TRANSIENT = (0, 429, 500, 502, 503, 504)     # worth one more try later
RETRY_DEFAULT_S = 60
RETRY_MAX_S = 600


class RelayPusher:
    """Sends one push through the hanxin push relay (POST {relay}/v1/push).

    The relay answers with APNs' own status when the answer came from Apple
    ({"source": "apns", "status", "reason"}), or rejects the request itself (400 bad input,
    413 payload over 4 KB, 429 rate limit with Retry-After). send() returns:
      200  accepted;
      410  this device token is dead: forget it (APNs 410 Unregistered, or 400 BadDeviceToken);
      429 / 5xx / 0 (network)  transient: worth one retry later;
      anything else  rejected, don't retry.
    """

    def __init__(self, relay_url: str, opener=urllib.request.urlopen):
        self.url = relay_url.rstrip("/")
        self.opener = opener
        self.retry_after = RETRY_DEFAULT_S     # from the last 429, in seconds

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def send(self, device: str, sandbox: bool, payload: dict, collapse_id: str = "",
             push_type: str = "alert", priority: int | None = None) -> int:
        """push_type "liveactivity" makes the relay use the Live Activity topic; collapse_id
        lets a newer alert replace an older one with the same id (max 64 bytes)."""
        req_body: dict = {"device_token": device, "sandbox": bool(sandbox), "payload": payload}
        if push_type != "alert":
            req_body["push_type"] = push_type
        if priority:
            req_body["priority"] = int(priority)
        cid = collapse_id.encode()[:64].decode("utf-8", "ignore").replace("\n", " ").strip()
        if cid:
            req_body["collapse_id"] = cid
        body = json.dumps(req_body, ensure_ascii=False).encode()
        # The User-Agent matters: Cloudflare answers Python's default "Python-urllib/3.x" with
        # 403 "error code: 1010" before the relay ever sees the request (tested 2026-12-09).
        req = urllib.request.Request(self.url + "/v1/push", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "hanxin-server"})
        try:
            with self.opener(req, timeout=20) as r:
                return int(getattr(r, "status", 200))
        except urllib.error.HTTPError as e:
            status = int(e.code)
            try:
                answer = json.loads(e.read().decode() or "{}")
            except Exception:              # no body, or not JSON: only the status counts
                answer = {}
            if status == 400 and answer.get("reason") in ("BadDeviceToken", "DeviceTokenNotForTopic"):
                return 410
            if status == 429:
                try:
                    self.retry_after = int(e.headers.get("Retry-After") or RETRY_DEFAULT_S)
                except (TypeError, ValueError, AttributeError):
                    self.retry_after = RETRY_DEFAULT_S
            return status
        except (urllib.error.URLError, OSError, ValueError):
            return 0


# ---------------------------------------------------------------------------
# Quiet hours
# ---------------------------------------------------------------------------

def _hm(s: str) -> dtime:
    h, m = str(s).split(":")
    return dtime(int(h), int(m))


class QuietHours:
    """Local-time window in which only red / reply events push."""

    def __init__(self, window=("22:00", "08:30")):
        try:
            self.start, self.end = _hm(window[0]), _hm(window[1])
        except (ValueError, IndexError, TypeError):
            self.start, self.end = dtime(22, 0), dtime(8, 30)

    @staticmethod
    def local(ts: float) -> datetime:
        return datetime.fromtimestamp(ts)       # this Mac's own time zone

    def is_quiet(self, ts: float) -> bool:
        t = self.local(ts).time()
        if self.start == self.end:
            return False
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end

    def send_now(self, tier: str, ts: float) -> bool:
        return tier in ("red", "reply") or not self.is_quiet(ts)


def digest_text(items: list[dict], cfg: dict) -> str:
    """One message for everything held during quiet hours: questions first, then results."""
    asks = [i for i in items if i["tier"] in ("yellow", "red")]
    results = [i for i in items if i["tier"] not in ("yellow", "red")]
    first = lambda text: next((ln.strip() for ln in text.strip().splitlines() if ln.strip()), "")[:120]
    lines = [config.t(cfg, f"📋 While you were away: {len(asks)} waiting for you, {len(results)} done",
                      f"📋 夜里攒下的：{len(asks)} 件等你，{len(results)} 件办完了")]
    for group, label in ((asks, config.t(cfg, "Waiting for you", "等你")),
                         (results, config.t(cfg, "Done", "办完的"))):
        if group:
            lines += ["", f"**{label}**"] + [f"- {first(i['text'])}" for i in group]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

class Notifier:
    def __init__(self, store: EventStore, pusher, cfg: dict | None = None, log=print):
        self.store, self.pusher, self.cfg, self.log = store, pusher, cfg or {}, log
        self.retry_timers: list = []           # pending one-time retries (tests can run them now)
        self.quiet = QuietHours(tuple(self.cfg.get("quiet_hours") or ("22:00", "08:30")))

    def deliver(self, text: str, event_id: str | None = None, task: int | None = None,
                tier: str | None = None, now: float | None = None, actions: dict | None = None,
                meta: dict | None = None) -> str:
        """Store one event and push it now or hold it for after quiet hours.

        actions (task reports that need an answer): {"task", "options", "approve"} -> the
        push gets PICK / APPROVE / REPLY buttons. meta: extra deep-link info kept with the event.
        Returns "app" (pushed), "stored" (no relay / phone, inbox only), "queued", "duplicate".
        """
        event_id = event_id or uuid.uuid4().hex
        task = task if task is not None else task_of(text)
        tier = tier if tier in TIERS else tier_of(text)
        now = now or time.time()
        if not self.store.claim(event_id, task, text, tier):
            self.log(f"event {event_id} already delivered, dropped")
            return "duplicate"
        meta = dict(meta or {})
        if actions and actions.get("task") is not None:
            meta.setdefault("task", int(actions["task"]))
            meta.setdefault("options", [str(o) for o in actions.get("options") or []])
            meta.setdefault("approve", bool(actions.get("approve")))
        if meta:
            self.store.set_meta(event_id, meta)
        if not self.quiet.send_now(tier, now):
            self.store.hold(event_id)
            self.log(f"event {event_id} ({tier}) held until quiet hours end")
            return "queued"
        return self._send(text, task, event_id, actions=actions, meta=meta)

    def _send(self, text: str, task: int | None, event_id: str, actions: dict | None = None,
              meta: dict | None = None) -> str:
        extras = {**push_extras(task, actions, meta), "event": event_id}
        used = "app" if self._push(text, task, event_id, extras) else "stored"
        self.store.mark(event_id, used)
        return used

    def flush(self, now: float | None = None) -> str:
        """After quiet hours: send everything held as ONE message. "sent" / "nothing" / "not-due"."""
        now = now or time.time()
        if self.quiet.is_quiet(now):
            return "not-due"
        items = self.store.queued()
        if not items:
            return "nothing"
        digest_id = f"digest-{int(now)}"
        self.store.claim(digest_id, None, "batch")
        used = self._send(digest_text(items, self.cfg), None, digest_id)
        for i in items:
            self.store.mark(i["id"], used)
        return "sent"

    def _push(self, text: str, task: int | None, event_id: str, extras: dict | None = None,
              devices: list | None = None, retry: bool = True) -> bool:
        devices = self.store.devices() if devices is None else devices
        if not (self.pusher and self.pusher.configured and devices):
            return False
        ok, again = False, []
        for token, sandbox in devices:
            try:
                status = self.pusher.send(token, sandbox, apns_payload(text, task, extras), event_id)
            except Exception as e:             # never let one push break the caller
                self.log(f"push error: {e!r}")
                status = 0
            if status == 200:
                ok = True
            elif status == 410:                # app uninstalled / token invalid: forget it
                self.store.drop_device(token)
            else:
                self.log(f"push status {status} for {token[:8]}…")
                if status in TRANSIENT:
                    again.append((token, sandbox))
        if again and retry:
            # One more try later (rate limit, relay or Apple hiccup); the event stays in the inbox either way.
            delay = min(RETRY_MAX_S, max(1, int(getattr(self.pusher, "retry_after", RETRY_DEFAULT_S) or RETRY_DEFAULT_S)))
            timer = threading.Timer(delay, self._retry, args=(text, task, event_id, extras, again))
            timer.daemon = True
            timer.start()
            self.retry_timers = [t for t in self.retry_timers if t.is_alive()] + [timer]
        return ok

    def _retry(self, text, task, event_id, extras, devices) -> None:
        try:
            if self._push(text, task, event_id, extras, devices=devices, retry=False):
                self.store.mark(event_id, "app")
        except Exception as e:
            self.log(f"push retry failed: {e!r}")


def make_notifier(cfg: dict, log=print) -> Notifier:
    """The notifier both the server and the worker use (they share events.db)."""
    return Notifier(EventStore(), RelayPusher(config.push_relay(cfg)), cfg, log=log)
