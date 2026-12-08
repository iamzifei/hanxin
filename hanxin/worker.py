#!/usr/bin/env python3
"""The worker: runs background tasks on this Mac and notifies the phone.

Runs as its own launchd agent (dev.jamesai.hanxin.worker). Every POLL_S seconds it
  1. checks the tasks it started (state/tasks/<n>/run.json): finished ones are parsed,
     written back to the ledger and reported to the phone;
  2. starts queued tasks, up to max_parallel (default 3) running at once.

Each task is one `claude -p` in the task's folder, as its own process group with output
redirected to files. A worker crash or restart does not stop a task: the next worker
finds run.json, sees the process still alive, and keeps watching it.

Safety: every task runs with the red-action guard hooked in (--settings), and the task
prompt forbids pushing, deploying, sending and deleting; a blocked action comes back to
the phone as an "Approve" button. The report format:
    【回报】 done  /  【求助·🔴】 【求助·🟡】 needs an answer  /  【决策·🔴】 【决策·🟡】 pick an option
These tags are a protocol between the task prompt and this file; they are not translated.

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import appapi  # noqa: E402
import chat  # noqa: E402
import config  # noqa: E402
import guard  # noqa: E402
import notify  # noqa: E402
import tasks as tk  # noqa: E402

POLL_S = 15
TASK_TIMEOUT_S = 2 * 60 * 60
REPORT_LIMIT = 2500          # characters of the task's answer sent in a notification

log = config.make_logger("worker")


def tasks_dir() -> Path:
    return config.state_dir() / "tasks"


REPORT_LABELS = {
    "en": ("Summary", "For you", "Files", "none"),
    "zh-Hans": ("结论", "要你做的", "文件", "无"),
    "zh-Hant": ("結論", "要你做的", "檔案", "無"),
}


def task_context(cfg: dict) -> str:
    """Appended to Claude Code's system prompt for every background task."""
    labels = REPORT_LABELS[config.language(cfg)]
    return f"""\
You are a background task dispatched by Han Xin, working on this Mac while the user is away. \
Do this one job, then stop; do not widen the scope. Write your report in {config.language_name(cfg)}.
- Follow this project's CLAUDE.md / AGENTS.md if present.
- Do not publish or send anything, do not deploy to production, do not git push, do not delete, \
do not spend money. When you reach such a step, stop and write what the user needs to do. A safety \
hook blocks these actions; if one is blocked, say so plainly, never work around it.
- Do not dispatch further tasks.
- Separate what you verified from what you infer; say when something was not verified.
- Your final message goes to the user's phone as is. Use this format, as short as possible:
  First line: exactly one tag: 【回报】 (done) / 【求助·🔴】 or 【求助·🟡】 (stuck: the user must \
answer one question) / 【决策·🔴】 or 【决策·🟡】 (the user must pick an option: list them as \
"1. ...", "2. ..." and give your recommendation). 🔴 interrupts the user now, 🟡 can wait; if \
unsure use 🔴. These tags are fixed markers: write them exactly like this whatever the language.
  {labels[0]}: one or two sentences
  {labels[1]}: what the user must do, or "{labels[3]}"
  {labels[2]}: full absolute paths of files worth opening (screenshots, reports), or "{labels[3]}"
  Keep the tag and these three labels exactly as written above, even if you write the rest in
  another language: a program reads them.
"""


# ---------------------------------------------------------------------------
# Pure helpers (unit tested)
# ---------------------------------------------------------------------------

def build_command(claude: str, text: str, session: str, cfg: dict, python: str | None = None) -> list:
    """argv for one turn of a task. `text` is the task prompt or the user's follow-up."""
    cmd = [claude, "-p", chat.safe_prompt(text), "--output-format", "json",
           "--permission-mode", "bypassPermissions", "--settings", chat.guard_settings(python),
           "--append-system-prompt", task_context(cfg)]
    if cfg.get("model"):
        cmd += ["--model", cfg["model"]]
    return cmd + (["--resume", session] if session else [])


def parse_output(raw: str):
    """(answer text, session id, ok, note) from `claude -p --output-format json`."""
    try:
        out = json.loads(raw)
    except ValueError:
        return "", "", False, "the task returned no readable result"
    if not isinstance(out, dict):
        return "", "", False, "the task returned no readable result"
    return out.get("result") or "", out.get("session_id", ""), not out.get("is_error"), ""


def trim_to_report(text: str) -> str:
    """Drop progress chatter before the final 【回报】/【求助…】/【决策…】 tag."""
    cut = max(text.rfind(tag) for tag in ("【回报", "【求助", "【决策"))
    return text[cut:] if cut > 0 else text


def classify(text: str, ok: bool) -> str:
    if not ok:
        return tk.FAILED
    head = text.strip()[:200]
    if "【求助" in head or "【决策" in head:
        return tk.WAITING
    # Untagged, but the report ends on a question or numbered choices: the user still has
    # to answer, so it waits (and the push gets PICK / REPLY buttons, not a plain ✅).
    if notify.asks_user(text):
        return tk.WAITING
    return tk.DONE


# Labels the "what the user must do" line may carry (the prompt asks for the first or the
# English one; models sometimes translate it, so the common variants are accepted too).
TODO_LABELS = ("要你做的", "需要你做", "For you", "For the user", "To do", "TODO")
NONE_WORDS = ("无", "無", "没有", "沒有", "none", "None", "nothing", "n/a", "N/A", "")


def extract_todo(text: str) -> str:
    for line in text.splitlines():
        s = line.strip().lstrip("-* ")
        if s.startswith(TODO_LABELS):
            value = re.split(r"[:：]", s, maxsplit=1)[-1].strip().strip('"')
            return "" if value in NONE_WORDS else value
    return ""


def report_gist(state: str, text: str, blocked: dict | None, cfg: dict) -> str:
    """What the notification title says: the conclusion, or what the user must do."""
    if blocked:
        return config.t(cfg, "approve an action?", "要你批准一个操作")
    if state == tk.WAITING:
        return (config.t(cfg, "pick an option", "要你选一个方案") if chat.extract_options(text)
                else config.t(cfg, "needs your answer", "要你回话"))
    if state == tk.FAILED:
        return config.t(cfg, "didn't finish, take a look", "没办成，要你看一眼")
    m = re.search(r"^\s*(?:结论|結論|摘要|总结|總結|Summary)\s*[：:]\s*(.+)$", text, re.M)
    return m[1].strip() if m and m[1].strip() else config.t(cfg, "done", "办完了")


def report_message(number: int, title: str, state: str, text: str, note: str,
                   blocked: dict | None, cfg: dict, attachments: int = 0) -> str:
    """First line = the headline read on the lock screen; details follow."""
    icon = "🔴" if blocked else {tk.DONE: "✅", tk.WAITING: "🙋", tk.FAILED: "❌"}.get(state, "•")
    body = text.strip()
    if len(body) > REPORT_LIMIT:
        body = body[:REPORT_LIMIT] + config.t(cfg, f"\n…(cut; full text in the task's history on the Mac)",
                                              "\n…（太长截断了，全文在 Mac 上这个任务的 history.md）")
    parts = [notify.headline(f"{icon} #{number} {title}", report_gist(state, text, blocked, cfg), cfg)]
    if note:
        parts.append(note)
    if body:
        parts.append(body)
    if attachments:
        parts.append(config.t(cfg, f"📎 {attachments} attachment(s): open them on this task's page in the app",
                              f"📎 附件 {attachments} 个，在 App 里这件事的详情页能直接打开"))
    if blocked:
        shown = blocked["key"][len("Bash:"):] if blocked["key"].startswith("Bash:") else blocked["key"]
        parts.append(config.t(cfg, f"🔴 Blocked: {blocked['reason']}\n`{shown[:500]}`\nTo allow this exact call, tap Approve.",
                              f"🔴 被拦：{blocked['reason']}\n`{shown[:500]}`\n要放行这一条就点「批准」。"))
    return "\n\n".join(parts)


def pacing_tier(state: str, text: str, blocked: dict | None) -> str:
    """Blocked or 🔴-tagged -> red (push now, even at night); 🟡 -> yellow; done/failed -> info."""
    if blocked:
        return "red"
    if state == tk.WAITING:
        head = text.strip()[:200]
        return "yellow" if "🟡" in head and "🔴" not in head else "red"
    return "info"


# ---------------------------------------------------------------------------
# Attachments: files the report names on its Files / 文件 line are copied to
# state/attachments/<n>/ so the app can open them. Only ordinary documents and images under
# the home folder, never anything that looks like a secret; at most 6, each ≤ 15 MB.
# ---------------------------------------------------------------------------

MAX_ATTACHMENTS = 6
ATTACH_EXTS = {"png", "jpg", "jpeg", "heic", "gif", "webp", "pdf", "md", "txt", "csv", "html", "log"}
TEXT_EXTS = {"md", "txt", "csv", "html", "log"}
SECRET_PATH = re.compile(r"secret|credential|token|password|passwd|\.(p8|p12|pem|key|keychain|mobileprovision|cer)$",
                         re.IGNORECASE)
# Folders a report's file must never come from: config, the macOS Library, and any hidden
# folder (.ssh, .aws, .docker, .claude, .config, .hanxin …).
BLOCKED_PARTS = {"config", "configs", "Library", "Keychains"}
SECRET_TEXT = re.compile(
    r"sk-(ant-|proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(api[_-]?key|secret|token|password)\b\s*[:=]\s*\S{12,}",
    re.IGNORECASE)


def attach_root() -> str:
    return str(Path.home().resolve())


def attachable(p: Path, root: str = "") -> bool:
    """A file that may go to the phone: real (symlinks resolved), under the home folder, not
    in a hidden / config / Library folder, an allowed type, not secret-looking by name or content."""
    root = (root or attach_root()).rstrip("/")
    try:
        real = p.resolve(strict=True)
    except (OSError, RuntimeError):      # missing, unreadable, or a symlink loop (3.9)
        return False
    if not str(real).startswith(root + "/") or not real.is_file():
        return False
    parts = real.relative_to(root).parts
    if any(x.startswith(".") for x in parts) or BLOCKED_PARTS & set(parts):
        return False
    ext = real.suffix[1:].lower()
    if ext not in ATTACH_EXTS or SECRET_PATH.search(str(real)):
        return False
    try:
        size = real.stat().st_size
        if size == 0 or size > appapi.MAX_ATTACH:
            return False
        if ext in TEXT_EXTS and SECRET_TEXT.search(real.read_bytes()[:512 * 1024].decode("utf-8", "replace")):
            return False
    except OSError:                    # e.g. a privacy-protected folder the worker cannot read
        return False
    return True


FILES_LINE = re.compile(r"^\s*(?:文件|檔案|Files?)\s*[:：](.*?)(?=^\s*(?:结论|結論|摘要|总结|總結|Summary|要你做的|需要你做的?|For you|To do)\s*[:：]|\Z)",
                        re.MULTILINE | re.DOTALL)


def report_files(text: str, root: str = "") -> list:
    """Files named on the report's Files line that are safe to send to the phone."""
    root = (root or attach_root()).rstrip("/")
    m = FILES_LINE.search(text)
    if not m:
        return []
    out: list = []
    for raw in re.findall(re.escape(root) + r"/[^\s，,、；;）)」』\"'`]+", m[1]):
        p = Path(raw.rstrip("。.：:"))
        if p in out or not attachable(p, root):
            continue
        out.append(p)
        if len(out) >= MAX_ATTACHMENTS:
            break
    return out


def store_attachments(number: int, files: list) -> int:
    """Copy each file into state/attachments/<n>/ (the server serves them). Never raises."""
    sent = 0
    for f in files:
        try:
            appapi.save_attachment_bytes(number, f.name, f.read_bytes())
            sent += 1
        except Exception as e:          # an attachment never blocks the report itself
            log(f"attachment {f.name} for #{number} not stored: {e!r}")
    return sent


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

class Worker:
    def __init__(self, cfg: dict, ledger: tk.Ledger, machine: str, notify_fn=None):
        self.cfg, self.ledger, self.machine = cfg, ledger, machine
        self.max_parallel = int(cfg.get("max_parallel") or 3)
        if notify_fn is None:
            notifier = notify.make_notifier(cfg, log=log)
            notify_fn = lambda text, key=None, tier=None, actions=None: notifier.deliver(
                text, key, tier=tier, actions=actions)
        self.notify = notify_fn
        self.procs: dict = {}            # children started by this process
        self.stopping = False

    @staticmethod
    def run_files() -> list:
        return sorted(tasks_dir().glob("*/run.json"))

    def running_count(self) -> int:
        return len(self.run_files())

    def running_dirs(self) -> set:
        dirs = set()
        for f in self.run_files():
            try:
                dirs.add(json.loads(f.read_text()).get("dir"))
            except (OSError, ValueError):
                pass
        return dirs

    # --- start -------------------------------------------------------------
    def start(self, task: dict) -> None:
        number = int(task["number"])
        session = task.get("session") or ""
        followup, original = task.get("pending") or "", task.get("prompt") or ""
        if session:
            text = followup or original
        else:   # no session yet (e.g. it failed to start): resend the whole task
            text = original + (f"\n\nThe user adds: {followup}" if followup else "")
        approval = task.get("approval") or ""
        approved_key = approval if approval and not approval.startswith(tk.PENDING_PREFIX) else ""
        workdir = Path(task.get("dir") or "")
        d = tasks_dir() / str(number)
        d.mkdir(parents=True, exist_ok=True)

        # Claim first: if we crash after this, startup reconciliation reports it,
        # instead of a second worker loop starting the same task twice.
        self.ledger.update(number, {"state": tk.RUNNING, "pending": "", "approval": "", "result": "", "todo": ""})
        if not workdir.is_dir():
            self.finish(d, {"number": number, "title": task.get("title", ""), "session": session},
                        note=config.t(self.cfg, f"No such folder on this Mac: {workdir}", f"本机没有这个目录：{workdir}"))
            return
        for name in ("out.txt", "err.txt", "rc", "last_block.json", "approval.ticket"):
            try:
                (d / name).unlink()
            except FileNotFoundError:
                pass
        argv = build_command(config.claude_bin(self.cfg), text, session, self.cfg)
        env = dict(os.environ)
        env[guard.BLOCK_FILE_ENV] = str(d / "last_block.json")
        env.pop(guard.APPROVED_ENV, None)
        env.pop(guard.APPROVAL_FILE_ENV, None)
        if approved_key:                 # one-use: the guard deletes the ticket when it passes the call
            (d / "approval.ticket").write_text("1")
            env[guard.APPROVED_ENV] = approved_key
            env[guard.APPROVAL_FILE_ENV] = str(d / "approval.ticket")
        # The shell writes the exit code to `rc` even if this worker is gone by then.
        script = (f'"$@" > {shlex.quote(str(d / "out.txt"))} 2> {shlex.quote(str(d / "err.txt"))}'
                  f' < /dev/null; echo $? > {shlex.quote(str(d / "rc"))}')
        p = subprocess.Popen(["/bin/sh", "-c", script, "sh", *argv], cwd=str(workdir), env=env,
                             start_new_session=True)
        self.procs[p.pid] = p
        (d / "run.json").write_text(json.dumps({
            "pid": p.pid, "number": number, "title": task.get("title", ""), "session": session,
            "dir": str(workdir),
            "started": time.time()}, ensure_ascii=False))
        with (d / "history.md").open("a", encoding="utf-8") as f:
            f.write(f"\n\n## {datetime.now().isoformat(timespec='seconds')} →\n\n{text}\n")
        log(f"started #{number} pid={p.pid} in {workdir}")

    # --- check / finish ----------------------------------------------------
    def check(self, run_file: Path) -> None:
        run = json.loads(run_file.read_text())
        d, pid = run_file.parent, run["pid"]
        if pid in self.procs:
            self.procs[pid].poll()              # reap our own zombie so pid_alive is honest
        if (d / "rc").exists():
            self.finish(d, run)
        elif not pid_alive(pid):
            self.finish(d, run, note=config.t(self.cfg, "The task's process exited unexpectedly (Mac restarted or it was killed).",
                                              "执行进程意外退出（Mac 重启或被杀）。"))
        elif time.time() - run["started"] > TASK_TIMEOUT_S:
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            self.finish(d, run, note=config.t(self.cfg, f"Ran for over {TASK_TIMEOUT_S // 3600} hours, stopped.",
                                              f"跑了超过 {TASK_TIMEOUT_S // 3600} 小时，停了。"))

    def finish(self, d: Path, run: dict, note: str = "") -> None:
        number = run["number"]
        raw = (d / "out.txt").read_text(errors="replace") if (d / "out.txt").exists() else ""
        text, session, ok, parse_note = parse_output(raw) if raw else ("", "", False, "")
        text = trim_to_report(text)
        if note:
            ok = False
        note = note or parse_note
        if not ok and not text and not note:
            err = (d / "err.txt").read_text(errors="replace")[-600:] if (d / "err.txt").exists() else ""
            note = config.t(self.cfg, "The task failed", "执行出错了") + (f":\n{err.strip()}" if err.strip() else ".")
        state = classify(text, ok)
        blocked = None
        if (d / "last_block.json").exists():
            try:
                blocked = json.loads((d / "last_block.json").read_text())
            except ValueError:
                blocked = None
        fields = {"state": tk.WAITING if blocked and state == tk.DONE else state,
                  "result": (note + "\n" + text).strip()[:3000],
                  "todo": extract_todo(text),
                  "session": session or run.get("session", "")}
        if blocked:
            fields["approval"] = tk.PENDING_PREFIX + blocked["key"]
        with (d / "history.md").open("a", encoding="utf-8") as f:
            f.write(f"\n\n## {datetime.now().isoformat(timespec='seconds')} ← {fields['state']}\n\n{note}\n{text}\n")
        try:
            self.ledger.update(number, fields)
        except Exception as e:
            log(f"ledger update failed #{number}: {e!r}")   # still report below
        tier = pacing_tier(fields["state"], text, blocked)
        actions = None
        if fields["state"] == tk.WAITING:
            actions = {"task": number, "options": chat.extract_options(text),
                       "approve": ({"reason": blocked["reason"], "shown": blocked["key"]} if blocked else None)}
        try:
            attached = store_attachments(number, report_files(text))
        except Exception as e:           # an attachment problem never blocks the report
            log(f"attachments for #{number} skipped: {e!r}")
            attached = 0
        try:
            self.notify(report_message(number, run.get("title", ""), fields["state"], text, note, blocked,
                                       self.cfg, attachments=attached),
                        key=f"task{number}-{int(run.get('started', 0))}", tier=tier, actions=actions)
        except Exception as e:
            log(f"notify failed #{number}: {e!r}")
        if (d / "run.json").exists():
            (d / "run.json").replace(d / "run.done.json")
        self.procs.pop(run.get("pid"), None)
        log(f"finished #{number} -> {fields['state']}")

    # --- loop --------------------------------------------------------------
    def reconcile(self) -> None:
        """At startup: the ledger says running on this Mac but nothing local is running."""
        local = set()
        for f in self.run_files():
            try:
                local.add(json.loads(f.read_text())["number"])
            except (ValueError, KeyError, OSError):
                pass
        for t in self.ledger.where(tk.RUNNING, self.machine):
            if int(t["number"]) not in local:
                self.ledger.update(t["number"], {"state": tk.FAILED, "result": config.t(
                    self.cfg, "Found not running when the worker restarted.", "worker 重启时发现它没在跑。")})
                self.notify(notify.headline(f"❌ #{t['number']} {t.get('title', '')}",
                                            config.t(self.cfg, "interrupted", "中断了，没办完"), self.cfg)
                            + "\n\n" + config.t(self.cfg, f"Reply \"#{t['number']} start again\" to retry.",
                                                f"要重来就回「#{t['number']} 重新做」。"), tier="info")

    def tick(self) -> None:
        for run_file in self.run_files():
            try:
                self.check(run_file)
            except Exception as e:     # one bad record must not stop the others
                log(f"check {run_file} failed: {e!r}")
        free = self.max_parallel - self.running_count()
        if free <= 0:
            return
        busy_dirs = self.running_dirs()
        for task in self.ledger.where(tk.QUEUED, self.machine):
            if free <= 0:
                break
            if task.get("dir") in busy_dirs:
                continue                 # one task per folder at a time: they would edit the same files
            try:
                self.start(task)
            except Exception as e:       # e.g. macOS refused access to the folder
                log(f"start #{task.get('number')} failed: {e!r}")
                self.ledger.update(task["number"], {"state": tk.FAILED, "result": f"Could not start: {e}"[:3000]})
                self.notify(notify.headline(f"❌ #{task['number']} {task.get('title', '')}",
                                            config.t(self.cfg, "could not start", "没能启动"), self.cfg)
                            + f"\n\n{str(e)[:300]}", key=f"task{task['number']}-start-{int(time.time())}", tier="info")
            busy_dirs.add(task.get("dir"))
            free -= 1

    def stop(self, *_: object) -> None:
        self.stopping = True     # running tasks keep going; the next worker adopts them


def main() -> int:
    cfg = config.load()
    worker = Worker(cfg, tk.Ledger(), config.this_machine())
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    log(f"worker up pid={os.getpid()} machine={worker.machine}")
    worker.reconcile()
    while not worker.stopping:
        worker.tick()
        for _ in range(POLL_S):
            if worker.stopping:
                break
            time.sleep(1)
    log("worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
