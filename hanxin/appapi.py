"""Data the server hands the iPhone app, kept out of server.py so it can be unit tested.

  * troops()        the Claude Code windows open on this Mac (read-only), app-shaped;
  * summary()       the few numbers the Live Activity and widgets show;
  * search()        one query over the chat, the open windows and notifications;
  * uploads         photos / screenshots sent from the app (state/uploads/);
  * attachments     files a background task's report named (state/attachments/<n>/);
  * tts_wav()       optional cloud voice, only with the user's own OpenAI key;
  * ActivityPusher  keeps the Live Activity current through the push relay.

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import threading
import time
import uuid
import wave
from pathlib import Path

import config
import notify
import tasks as tk

UPLOAD_NAME = re.compile(r"^[0-9a-f]{32}\.(jpg|png|heic)$")
UPLOAD_TYPES = {"jpg": "image/jpeg", "png": "image/png", "heic": "image/heic"}
MAX_UPLOAD = 12 * 1024 * 1024
KEEP_DAYS = 30
ATTRIBUTES_TYPE = "TroopsAttributes"          # must match the Swift ActivityAttributes type name


def uploads_dir() -> Path:
    return config.state_dir() / "uploads"


def attachments_dir() -> Path:
    return config.state_dir() / "attachments"


# ---------------------------------------------------------------------------
# Open windows ("troops" in the app's protocol)
# ---------------------------------------------------------------------------

def effective_state(session: dict) -> str:
    """Claude Code's status, with "idle after a question" counted as waiting."""
    st = session.get("status") or "idle"
    return "waiting" if st == "idle" and notify.asks_user(session.get("last_text", "")) else st


def troops(sessions: list, machine: str) -> list:
    """One row per open Claude Code window on this Mac, newest first.

    mine=False on every row: in the app's protocol "mine" means "a conversation Han Xin
    gave orders to", which this server never does (it only reads these windows).
    """
    rows = []
    for s in sessions:
        if not s.get("session_id"):
            continue
        rows.append({"session_id": s["session_id"], "mine": False,
                     "topic": s.get("title") or s.get("name") or s.get("project", ""),
                     "project": s.get("project", ""), "machine": machine,
                     "state": effective_state(s), "title": s.get("title", ""),
                     "last_text": s.get("last_text", ""), "updated": float(s.get("updated") or 0),
                     "last_instruction": "", "first_instruction": ""})
    rows.sort(key=lambda r: -r["updated"])
    return rows


def summary(rows: list, task_rows: list, cfg: dict, now: float | None = None) -> dict:
    """What the Live Activity / widgets show: the work Han Xin itself is doing, i.e. its
    background tasks (and any window marked mine). The user's own windows don't count."""
    mine = [r for r in rows if r.get("mine")]
    waiting = [(r.get("topic") or r.get("project", ""), r.get("last_text", "")) for r in mine if r["state"] == "waiting"]
    busy = [(r.get("topic") or r.get("project", ""), r.get("last_text", "")) for r in mine if r["state"] == "busy"]
    for t in task_rows:
        name = f"#{t['number']} {t.get('title', '')}"
        if t.get("state") == tk.WAITING:
            waiting.append((name, ""))
        elif t.get("state") in (tk.QUEUED, tk.RUNNING):
            busy.append((name, ""))
    # The prefixes "等你：" / "在办：" and the text "都办完了" are protocol values: the app
    # recognises them and shows them in the reader's own language. Never translate them here.
    if waiting:
        headline, lead = "等你：" + waiting[0][0][:30], waiting[0]
    elif busy:
        headline, lead = "在办：" + busy[0][0][:30], busy[0]
    else:
        headline, lead = "都办完了", ("", "")
    detail = " ".join((lead[1] or "").split())[-80:].strip()
    return {"busy": len(busy), "waiting": len(waiting), "headline": headline, "detail": detail,
            "updatedAt": float(int(now or time.time()))}


def readable_headline(headline: str, cfg: dict) -> str:
    """The summary headline in the user's language, for text iOS shows as is (a push alert).
    The app does the same for what it draws itself."""
    if headline == "都办完了":
        return config.t(cfg, "All done", "都办完了")
    for prefix, en in (("等你：", "Waiting: "), ("在办：", "Working: ")):
        if headline.startswith(prefix):
            return config.t(cfg, en, prefix) + headline[len(prefix):]
    return headline


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def _snippet(text: str, q: str, width: int = 60) -> str:
    flat = " ".join(text.split())
    i = flat.lower().find(q.lower())
    if i < 0:
        return flat[:width * 2]
    a, b = max(0, i - width), min(len(flat), i + len(q) + width)
    return ("…" if a else "") + flat[a:b] + ("…" if b < len(flat) else "")


def search(q: str, chat_rows: list, rows: list, events: list, limit: int = 30) -> dict:
    q = q.strip()
    if not q:
        return {"chat": [], "troops": [], "events": []}
    low = q.lower()
    hits = [{"ts": m.get("ts", 0), "role": m.get("role", ""), "snippet": _snippet(m.get("text", ""), q),
             "text": m.get("text", "")[:4000]}
            for m in reversed(chat_rows) if low in (m.get("text") or "").lower()][:limit]
    troop_hits = [r for r in rows
                  if low in " ".join((r.get("topic", ""), r.get("project", ""), r.get("title", ""),
                                      r.get("last_text", ""))).lower()][:limit]
    ev_hits = [{**e, "snippet": _snippet(e.get("text", ""), q)} for e in events
               if e.get("text") != "batch" and low in (e.get("text") or "").lower()][:limit]
    return {"chat": hits, "troops": troop_hits, "events": ev_hits}


# ---------------------------------------------------------------------------
# Uploads (photos / screenshots from the app)
# ---------------------------------------------------------------------------

def _prune(folder: Path, pattern, days: int = KEEP_DAYS) -> None:
    cutoff = time.time() - days * 86400
    for old in folder.glob("*.*"):
        try:
            if pattern.match(old.name) and old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def save_upload(data_b64: str, ext: str, folder: Path | None = None) -> Path:
    folder = folder or uploads_dir()
    ext = (ext or "").lower().lstrip(".").replace("jpeg", "jpg")
    if ext not in UPLOAD_TYPES:
        raise ValueError("only jpg / png / heic images are accepted")
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (ValueError, TypeError):
        raise ValueError("image data is not base64")
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("image is empty or over 12 MB")
    folder.mkdir(parents=True, exist_ok=True)
    _prune(folder, UPLOAD_NAME)                       # keep the folder from growing forever
    path = folder / f"{uuid.uuid4().hex}.{ext}"
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def upload_file(name: str, folder: Path | None = None) -> Path | None:
    """The stored file for a name the app asks for; None for anything that is not ours."""
    if not UPLOAD_NAME.match(name):
        return None
    p = (folder or uploads_dir()) / name
    return p if p.is_file() else None


# ---------------------------------------------------------------------------
# Task attachments
# ---------------------------------------------------------------------------

ATTACH_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "heic": "image/heic",
    "gif": "image/gif", "webp": "image/webp", "pdf": "application/pdf",
    "md": "text/markdown; charset=utf-8", "txt": "text/plain; charset=utf-8",
    "csv": "text/csv; charset=utf-8", "html": "text/html; charset=utf-8",
    "json": "application/json", "log": "text/plain; charset=utf-8",
}
IMAGE_EXTS = {"png", "jpg", "jpeg", "heic", "gif", "webp"}
MAX_ATTACH = 15 * 1024 * 1024


def attach_name(name: str) -> str | None:
    """The file name an attachment is stored under, or None if it is not one we accept:
    base name only, no leading dot, a known type, no path or control characters."""
    base = Path(str(name).replace("\\", "/")).name.strip()
    if not base or base.startswith(".") or len(base) > 120:
        return None
    if re.search(r"[\x00-\x1f/\\:]", base):
        return None
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    return base if ext in ATTACH_TYPES else None


def save_attachment_bytes(task: int, name: str, data: bytes, folder: Path | None = None) -> Path:
    folder = folder or attachments_dir()
    safe = attach_name(name)
    if not safe:
        raise ValueError("only images, PDFs and text files are accepted")
    if not data or len(data) > MAX_ATTACH:
        raise ValueError("file is empty or over 15 MB")
    cutoff = time.time() - KEEP_DAYS * 86400
    if folder.exists():                                   # keep the folder from growing forever
        for d in folder.iterdir():
            try:
                if d.is_dir() and d.stat().st_mtime < cutoff:
                    for f in d.iterdir():
                        f.unlink()
                    d.rmdir()
            except OSError:
                pass
    d = folder / str(int(task))
    d.mkdir(parents=True, exist_ok=True)
    path = d / safe
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def save_attachment(task: int, name: str, data_b64: str, folder: Path | None = None) -> Path:
    try:
        data = base64.b64decode(data_b64, validate=True)
    except (ValueError, TypeError):
        raise ValueError("file data is not base64")
    return save_attachment_bytes(task, name, data, folder)


def list_attachments(task: int, folder: Path | None = None) -> list:
    d = (folder or attachments_dir()) / str(int(task))
    if not d.is_dir():
        return []
    rows = []
    for f in sorted(d.iterdir(), key=lambda p: p.stat().st_mtime):
        if f.is_file() and attach_name(f.name) == f.name:
            ext = f.suffix[1:].lower()
            rows.append({"name": f.name, "size": f.stat().st_size,
                         "kind": "image" if ext in IMAGE_EXTS else "file"})
    return rows


def attachment_file(task: int, name: str, folder: Path | None = None) -> Path | None:
    """The stored file, or None for anything that is not exactly one of this task's files."""
    if attach_name(name) != name:
        return None
    p = (folder or attachments_dir()) / str(int(task)) / name
    return p if p.is_file() else None


# ---------------------------------------------------------------------------
# Spoken answers (optional): OpenAI text-to-speech with the user's OWN key from
# config.json ("openai_api_key"). Without a key the server answers 404 and the app
# falls back to the phone's built-in voice. Cached per (voice, text) for 7 days.
# ---------------------------------------------------------------------------

TTS_MAX_CHARS = 600
TTS_KEEP_DAYS = 7
VOICES = {
    "male": ("onyx", "Speak naturally and calmly, like a composed, capable person giving a short "
                     "update. Natural pauses and intonation, not a newsreader, not robotic."),
    "female": ("coral", "Speak naturally and warmly, like a quick, friendly advisor giving a short "
                        "update. Natural pauses and intonation, not a newsreader, not robotic."),
}


def tts_dir() -> Path:
    return config.state_dir() / "tts"


def extract_pcm(blob: bytes):
    """(pcm, rate, channels, sample_width) from a RIFF/WAVE blob, or raw 24 kHz mono PCM.
    Only the samples are kept, so any trailing metadata chunk never plays as noise."""
    import struct
    if blob[:4] != b"RIFF" or blob[8:12] != b"WAVE":
        return blob, 24000, 1, 2
    pos, fmt, data = 12, None, None
    while pos + 8 <= len(blob):
        cid, size = blob[pos:pos + 4], struct.unpack("<I", blob[pos + 4:pos + 8])[0]
        if cid == b"data" and size in (0, 0xFFFFFFFF):      # streamed WAV: size unknown
            size = len(blob) - pos - 8
        body = blob[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            fmt = struct.unpack("<HHIIHH", body[:16])
        elif cid == b"data":
            data = body
        pos += 8 + size + (size & 1)
    if fmt is None or data is None:
        raise ValueError("WAV payload without fmt/data chunk")
    _, ch, sr, _, _, bits = fmt
    return data, sr, ch, bits // 8


def openai_synth(api_key: str):
    def synth(text: str, persona: str) -> bytes:
        import urllib.request
        voice, how = VOICES.get(persona) or VOICES["male"]
        body = {"model": "gpt-4o-mini-tts", "voice": voice, "input": text, "instructions": how,
                "response_format": "wav"}
        req = urllib.request.Request("https://api.openai.com/v1/audio/speech", data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=45) as r:
            return r.read()
    return synth


def tts_wav(text: str, persona: str, synth, folder: Path | None = None) -> bytes:
    """A clean WAV of `text` in `persona`'s voice (cached per persona + text)."""
    text = (text or "").strip()
    if not text or len(text) > TTS_MAX_CHARS:
        raise ValueError(f"text is empty or longer than {TTS_MAX_CHARS} characters")
    folder = folder or tts_dir()
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / (hashlib.sha256(f"{persona}\n{text}".encode()).hexdigest()[:32] + ".wav")
    if f.exists():
        return f.read_bytes()
    pcm, sr, ch, sw = extract_pcm(synth(text, persona))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(sw)
        w.setframerate(sr)
        w.writeframes(pcm)
    data = buf.getvalue()
    cutoff = time.time() - TTS_KEEP_DAYS * 86400
    for old in folder.glob("*.wav"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    f.write_bytes(data)
    return data


# ---------------------------------------------------------------------------
# Live Activity
# ---------------------------------------------------------------------------

class ActivityPusher:
    """Keeps the Live Activity in step with summary(), through the push relay.

    Tokens (sent by the app, kept in events.db): "start" = push-to-start token, "update" =
    the running activity's token. A summary change -> update; nothing left -> end; work
    starts while no activity runs -> start (at most once per 10 minutes).
    """

    def __init__(self, store: notify.EventStore, pusher, log=print, cfg: dict | None = None):
        self.store, self.pusher, self.log, self.cfg = store, pusher, log, cfg or {}
        self.refresh_lock = threading.Lock()     # one refresh at a time: no double "start"
        self.last = None
        self.last_start = 0.0

    def tokens(self, kind: str) -> list:
        with self.store.lock:
            rows = self.store.db.execute("SELECT token, sandbox FROM activity_tokens WHERE kind = ?",
                                         (kind,)).fetchall()
        return [(t, bool(s)) for t, s in rows]

    def _drop(self, kind: str = "", token: str = "") -> None:
        with self.store.lock:
            if token:
                self.store.db.execute("DELETE FROM activity_tokens WHERE token = ?", (token,))
            else:
                self.store.db.execute("DELETE FROM activity_tokens WHERE kind = ?", (kind,))
            self.store.db.commit()

    def add(self, token: str, kind: str, sandbox: bool) -> None:
        if kind in ("ended", "off"):
            self.last = None
        elif kind == "update":         # one running activity: a new token replaces the old ones
            self._drop("update")
        self.store.add_activity_token(token, kind, sandbox)

    @staticmethod
    def payload(event: str, state: dict, now: int, alert: dict | None = None) -> dict:
        aps: dict = {"timestamp": now, "event": event, "content-state": state}
        if event == "start":
            aps.update({"attributes-type": ATTRIBUTES_TYPE, "attributes": {"name": "韩信"},
                        "input-push-token": 1})
        if event == "end":
            aps["dismissal-date"] = now + 15 * 60
        else:
            aps["stale-date"] = now + 2 * 3600
        if alert:
            aps["alert"] = alert
        return {"aps": aps}

    def refresh(self, state: dict, now: float | None = None) -> str:
        with self.refresh_lock:
            return self._refresh(state, now)

    def _refresh(self, state: dict, now: float | None = None) -> str:
        now = now or time.time()
        if not (self.pusher and self.pusher.configured):
            return "no-push"
        key = (state["busy"], state["waiting"], state["headline"], state["detail"])
        active = state["busy"] + state["waiting"] > 0
        updates = self.tokens("update")
        if updates:
            if self.last is not None and key == self.last:
                return "unchanged"
            event = "update" if active else "end"
            more_urgent = self.last is not None and state["waiting"] > self.last[1]
            sent = [self._send(token, sandbox, self.payload(event, state, int(now)),
                               10 if more_urgent or event == "end" else 5) for token, sandbox in updates]
            if not any(sent):
                return "failed"                       # keep `last`: try again next time
            self.last = key
            if event == "end":
                self._drop("update")
                self.last = None
            return event
        if active and now - self.last_start > 600:
            starts = self.tokens("start")
            if not starts:
                return "no-token"
            alert = {"title": config.t(self.cfg, "Han Xin", "韩信"), "body": readable_headline(state["headline"], self.cfg)}
            sent = [self._send(token, sandbox, self.payload("start", state, int(now), alert), 10)
                    for token, sandbox in starts]
            if not any(sent):
                return "failed"
            self.last_start, self.last = now, key
            return "start"
        return "idle"

    def _send(self, token: str, sandbox: bool, payload: dict, priority: int) -> bool:
        try:
            status = self.pusher.send(token, sandbox, payload, f"activity-{int(time.time())}",
                                      push_type="liveactivity", priority=priority)
        except Exception as e:
            self.log(f"live activity push error: {e!r}")
            return False
        if status == 410:
            self._drop(token=token)
        elif status != 200:
            self.log(f"live activity push status {status} for {token[:8]}…")
        return status == 200
