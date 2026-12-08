"""Background tasks: a local SQLite ledger, plus dispatch / reply / list.

The main conversation hands long jobs to background tasks with
    hanxin task dispatch --title "Fix the login bug" --dir /path/to/project <<'EOF'
    <full instructions>
    EOF
The worker (worker.py) picks queued tasks up within ~15 s, runs one `claude -p` per task
in the given folder, and notifies the phone when it is done or needs an answer.

Ledger: ~/.hanxin/state/tasks.db, table `tasks`. One row per task:
    number      1, 2, 3 ... (what the user sees as #12)
    title       one line, shown in the app
    state       排队 / 进行中 / 等James / 完成 / 失败   (queued / running / waiting for the
                user / done / failed). These exact strings are part of the app protocol:
                the iPhone app groups tasks by them, so they are never translated.
    executor    "claude"
    machine     LocalHostName of the Mac that runs it
    dir         absolute project folder
    prompt      the original instructions
    pending     the next message to send into the task (the user's follow-up)
    approval    "待批:<key>" while a red action waits for approval, "<key>" once approved
    result      the report text (or the failure note)
    todo        what the report says the user must do
    session     Claude Code session id, so follow-ups resume the same conversation
    created / updated   milliseconds since 1970 (the app expects milliseconds)

SQLite is shared by three processes (server, worker, the CLI the model calls); every
write is one short transaction and the connection waits up to 30 s for a lock.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import config

STATES = ("排队", "进行中", "等James", "完成", "失败")
QUEUED, RUNNING, WAITING, DONE, FAILED = STATES
ACTIVE_STATES = (QUEUED, RUNNING, WAITING)
EXECUTORS = ("claude",)
APPROVE_WORDS = ("/批准", "/approve", "批准", "approve")
PENDING_PREFIX = "待批:"
FIELDS = ("number", "title", "state", "executor", "machine", "dir", "prompt", "pending",
          "approval", "result", "todo", "session", "created", "updated")


def now_ms() -> int:
    return int(time.time() * 1000)


class Ledger:
    def __init__(self, path: Path | None = None):
        path = path or (config.state_dir() / "tasks.db")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                number INTEGER PRIMARY KEY, title TEXT, state TEXT, executor TEXT, machine TEXT,
                dir TEXT, prompt TEXT, pending TEXT DEFAULT '', approval TEXT DEFAULT '',
                result TEXT DEFAULT '', todo TEXT DEFAULT '', session TEXT DEFAULT '',
                created INTEGER, updated INTEGER)""")
            self.db.commit()

    @staticmethod
    def _row(r) -> dict:
        return dict(zip(FIELDS, r))

    def create(self, fields: dict) -> int:
        """Insert a task and return its number (numbers are assigned by SQLite, so two
        dispatches at the same moment can never get the same number)."""
        cols = [k for k in FIELDS if k in fields and k != "number"]
        stamp = now_ms()
        with self.lock:
            cur = self.db.execute(
                f"INSERT INTO tasks ({', '.join(cols)}, created, updated) VALUES "
                f"({', '.join('?' for _ in cols)}, ?, ?)",
                [fields[k] for k in cols] + [stamp, stamp])
            self.db.commit()
            return int(cur.lastrowid)

    def update(self, number: int, fields: dict) -> None:
        cols = [k for k in fields if k in FIELDS and k not in ("number", "created", "updated")]
        if not cols:
            return
        with self.lock:
            self.db.execute(f"UPDATE tasks SET {', '.join(c + ' = ?' for c in cols)}, updated = ? "
                            "WHERE number = ?", [fields[c] for c in cols] + [now_ms(), int(number)])
            self.db.commit()

    def get(self, number: int) -> dict | None:
        with self.lock:
            r = self.db.execute(f"SELECT {', '.join(FIELDS)} FROM tasks WHERE number = ?",
                                (int(number),)).fetchone()
        return self._row(r) if r else None

    def recent(self, limit: int = 30) -> list[dict]:
        with self.lock:
            rows = self.db.execute(f"SELECT {', '.join(FIELDS)} FROM tasks ORDER BY number DESC LIMIT ?",
                                   (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def where(self, state: str, machine: str | None = None) -> list[dict]:
        """Tasks in one state (optionally on one machine), oldest first."""
        sql, args = f"SELECT {', '.join(FIELDS)} FROM tasks WHERE state = ?", [state]
        if machine:
            sql, args = sql + " AND machine = ?", args + [machine]
        with self.lock:
            rows = self.db.execute(sql + " ORDER BY number", args).fetchall()
        return [self._row(r) for r in rows]

    def active(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute(f"SELECT {', '.join(FIELDS)} FROM tasks WHERE state IN (?, ?, ?) "
                                   "ORDER BY number DESC", ACTIVE_STATES).fetchall()
        return [self._row(r) for r in rows]


# ---------------------------------------------------------------------------
# Operations used by the CLI, the server and the chat
# ---------------------------------------------------------------------------

def dispatch(ledger: Ledger, title: str, directory: str, prompt: str,
             executor: str = "claude", machine: str | None = None) -> int:
    if executor not in EXECUTORS:
        raise ValueError(f"executor must be one of: {', '.join(EXECUTORS)}")
    if not title.strip():
        raise ValueError("the task needs a title")
    if not prompt.strip():
        raise ValueError("the task instructions are empty")
    directory = str(Path(directory).expanduser())
    if not Path(directory).is_absolute() or not Path(directory).is_dir():
        raise ValueError(f"no such folder on this Mac: {directory}")
    return ledger.create({"title": title.strip(), "state": QUEUED, "executor": executor,
                          "machine": machine or config.this_machine(), "dir": directory,
                          "prompt": prompt})


def reply(ledger: Ledger, number: int, text: str, cfg: dict | None = None) -> str:
    """Queue the user's follow-up into a task. Returns a sentence to show them."""
    cfg = cfg or {}
    task = ledger.get(number)
    if not task:
        return config.t(cfg, f"There is no task #{number}.", f"没有 #{number} 这个任务。")
    if task["state"] in (QUEUED, RUNNING):
        return config.t(cfg, f"#{number} is still {'queued' if task['state'] == QUEUED else 'running'}; "
                             "wait for its report, then reply.",
                        f"#{number} 还在{task['state']}，等它回报了再接着说。")
    fields: dict = {"state": QUEUED}
    if text.strip() in APPROVE_WORDS:
        pending = task.get("approval") or ""
        if not pending.startswith(PENDING_PREFIX):
            return config.t(cfg, f"#{number} has no blocked action to approve.",
                            f"#{number} 没有被拦的动作要批准。")
        key = pending[len(PENDING_PREFIX):]
        shown = key[len("Bash:"):] if key.startswith("Bash:") else key
        fields["approval"] = key            # the worker passes exactly this to the guard hook
        fields["pending"] = ("The user approved the action that was blocked:\n" + shown +
                             "\nOnly this exact call is allowed through; changing one character "
                             "blocks it again. Run it now, then finish the task.")
    else:
        fields["pending"] = text
        fields["approval"] = ""
    ledger.update(number, fields)
    return config.t(cfg, f"OK, #{number} is back on it. It will report when done.",
                    f"好，#{number} 接着做了，好了回你。")


def summary(task: dict) -> dict:
    """The shape the app's TaskSummary decodes."""
    return {"number": int(task["number"]), "title": task.get("title") or "", "state": task.get("state") or "",
            "executor": task.get("executor") or "", "machine": task.get("machine") or "",
            "dir": task.get("dir") or "", "updated": task.get("updated")}


STATE_WORDS = {QUEUED: ("queued", "排队"), RUNNING: ("running", "进行中"), WAITING: ("waiting for you", "等你"),
               DONE: ("done", "完成"), FAILED: ("failed", "失败")}


def state_word(state: str, cfg: dict | None = None) -> str:
    """A state as the user reads it ("等James" is a protocol value, never shown as is)."""
    en, zh = STATE_WORDS.get(state, (state, state))
    return config.t(cfg or {}, en, zh)


def format_list(tasks: list[dict], cfg: dict | None = None) -> str:
    if not tasks:
        return config.t(cfg or {}, "No tasks running or waiting.", "现在没有在跑或等你的任务。")
    return "\n".join(f"#{t['number']} {state_word(t['state'], cfg)} · {t['title']} ({t['dir']})" for t in tasks)
