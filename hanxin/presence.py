"""Which Claude Code conversations are open on this Mac, and what they are doing.

Read-only. Source of truth is Claude Code's own per-process card,
~/.claude/sessions/<pid>.json (pid, sessionId, cwd, name, kind, status busy|idle,
updatedAt). Titles and the last words come from the session transcript in
~/.claude/projects/*/<sessionId>.jsonl. Nothing here writes to any session.

Headless `claude -p` runs (hanxin's own conversation and its background tasks) are left
out: those already appear in the app as the chat and as tasks.

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _text_of(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


_SUMMARY_CACHE: dict = {}          # path -> ((mtime, size), summary)
TAIL_BYTES = 2 * 1024 * 1024       # transcripts can reach hundreds of MB: only the end is read


def _tail_lines(path: Path, tail_lines: int) -> list:
    with path.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        chunk = f.read().decode("utf-8", errors="replace")
    lines = chunk.splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]              # the first line of the chunk is cut in the middle
    return lines[-tail_lines:]


def transcript_summary(path: Path, tail_lines: int = 200) -> dict:
    """Title (session summary, else the first thing the user typed) and the latest assistant
    words. Reads the first 60 lines and the last 2 MB only, cached until the file changes."""
    try:
        st = path.stat()
    except OSError:
        return {}
    key = (st.st_mtime, st.st_size)
    hit = _SUMMARY_CACHE.get(str(path))
    if hit and hit[0] == key:
        return hit[1]
    title, first_user, last_text, last_ts = "", "", "", ""
    try:
        with path.open(errors="replace") as f:
            head = [next(f, "") for _ in range(60)]
        lines = _tail_lines(path, tail_lines)
    except OSError:
        return {}
    for line in head:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "user" and not first_user and not e.get("isMeta"):
            t = _text_of(e.get("message") or {}).strip()
            if t and not t.startswith("<"):
                first_user = t
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") in ("summary", "ai-title", "custom-title") and (e.get("summary") or e.get("title")):
            title = e.get("summary") or e.get("title")
        if e.get("type") == "assistant":
            t = _text_of(e.get("message") or {}).strip()
            if t:
                last_text, last_ts = t, e.get("timestamp", last_ts)
    clean = lambda s: " ".join(s.split())
    out = {"title": clean(title or first_user)[:80], "last_text": clean(last_text)[-240:], "last_ts": last_ts}
    if len(_SUMMARY_CACHE) > 500:
        _SUMMARY_CACHE.clear()
    _SUMMARY_CACHE[str(path)] = (key, out)
    return out


SESSION_ID = re.compile(r"^[0-9a-f-]{8,64}$")


def find_transcript(session_id: str) -> Path | None:
    if not SESSION_ID.match(session_id or ""):
        return None
    hits = list((claude_home() / "projects").glob(f"*/{session_id}.jsonl"))
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def read_turns(session_id: str, turns: int = 8) -> list:
    """The last few user/assistant messages of a conversation: [{role, text, ts}]."""
    t = find_transcript(session_id)
    if not t:
        return []
    msgs = []
    for line in _tail_lines(t, 600):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") not in ("user", "assistant") or e.get("isMeta"):
            continue
        text = _text_of(e.get("message") or {}).strip()
        if text and not text.startswith("<"):
            msgs.append({"role": e["type"], "text": text[-2000:], "ts": str(e.get("timestamp", ""))})
    return msgs[-max(1, turns):]


# --- The whole conversation, page by page, for the app's conversation page ------------------
# (same as the full server's enzo_rex.read_page; keep the two in step)

PAGE_CHUNK = 1024 * 1024           # read the transcript backwards in 1 MB steps
MAX_ENTRY = 20000                  # one message longer than this is cut (marked "cut")


def _tool_line(block: dict) -> str:
    """One line saying what a tool call did: the command run, the file read or changed, …"""
    name, inp = block.get("name", "?"), block.get("input") or {}
    for key in ("command", "file_path", "path", "pattern", "url", "description", "query", "prompt"):
        if inp.get(key):
            return f"{name}: {' '.join(str(inp[key]).split())[:300]}"
    return f"{name}: {json.dumps(inp, ensure_ascii=False)[:200]}"


def _entries(e: dict) -> list[dict]:
    """What one transcript line contributes to the page: user / assistant text, tool steps, and
    tool errors. Thinking, tool output and meta lines are left out."""
    if e.get("type") not in ("user", "assistant") or e.get("isMeta"):
        return []
    ts, content = e.get("timestamp", ""), (e.get("message") or {}).get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content if isinstance(content, list) else []
    out = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            t = (b.get("text") or "").strip()
            if t and not t.startswith("<"):
                out.append({"role": e["type"], "text": t[:MAX_ENTRY], "cut": len(t) > MAX_ENTRY, "ts": ts})
        elif b.get("type") == "tool_use":
            out.append({"role": "tool", "text": _tool_line(b), "cut": False, "ts": ts})
        elif b.get("type") == "tool_result" and b.get("is_error"):
            c = b.get("content")
            t = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict))
            out.append({"role": "error", "text": " ".join(t.split())[:500], "cut": False, "ts": ts})
    return out


def read_page(path: Path, before: Optional[int] = None, limit: int = 30) -> dict:
    """The `limit` latest entries that start before byte offset `before` (None = end of file).
    Returns {"entries": oldest first, "before": offset for the next older page or None at the
    start}. Reads backwards in chunks, so a long transcript costs only the page asked for."""
    size = path.stat().st_size
    end = size if before is None else min(before, size)
    got: list[dict] = []                     # newest first while collecting
    cursor, tail = end, b""
    with path.open("rb") as f:
        while cursor > 0 and len(got) < limit:
            start = max(0, cursor - PAGE_CHUNK)
            f.seek(start)
            buf = f.read(cursor - start) + tail
            lines = buf.split(b"\n")
            # The first piece may be a partial line (unless we reached the start): keep it for later.
            tail = lines.pop(0) if start > 0 else b""
            offsets, off = [], start + len(tail) + (1 if start > 0 else 0)
            for ln in lines:
                offsets.append(off)
                off += len(ln) + 1
            cursor = start
            for ln, at in zip(reversed(lines), reversed(offsets)):
                if len(got) >= limit:
                    return {"entries": list(reversed(got)), "before": at + len(ln) + 1}
                if not ln.strip():
                    continue
                try:
                    ev = json.loads(ln)
                except json.JSONDecodeError:
                    continue                 # the line being written right now
                got.extend(reversed(_entries(ev)))
            if start == 0:
                return {"entries": list(reversed(got)), "before": None}
            # Page full exactly at this chunk's first whole line: older pages start there.
            # Otherwise loop: `tail` (the partial first line) is completed by the next chunk.
            if len(got) >= limit:
                return {"entries": list(reversed(got)), "before": offsets[0] if offsets else start}
    return {"entries": list(reversed(got)), "before": None}


def collect() -> list:
    """Open interactive Claude Code sessions on this Mac, newest activity first."""
    out = []
    for card in sorted((claude_home() / "sessions").glob("*.json")):
        try:
            d = json.loads(card.read_text())
        except (OSError, ValueError):
            continue
        pid = d.get("pid")
        if not isinstance(pid, int) or not pid_alive(pid) or d.get("kind") not in (None, "interactive"):
            continue
        entry = {"pid": pid, "session_id": d.get("sessionId", ""), "cwd": d.get("cwd", ""),
                 "project": Path(d.get("cwd", "")).name or d.get("cwd", ""),
                 "name": d.get("name", ""), "status": d.get("status", ""),
                 "updated": (d.get("statusUpdatedAt") or d.get("updatedAt") or 0) / 1000}
        t = find_transcript(entry["session_id"]) if entry["session_id"] else None
        if t:
            entry.update(transcript_summary(t))
        out.append(entry)
    out.sort(key=lambda e: e.get("updated", 0), reverse=True)
    return out
