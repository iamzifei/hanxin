"""The main conversation: one ongoing Claude Code session, driven from the phone.

Every message from the app runs one turn of
    claude -p <text> --resume <session> --output-format stream-json --include-partial-messages
in the configured working folder (default: your home folder). The session id is kept in
~/.hanxin/state/session.txt, so the conversation continues across messages and restarts.
Progress (text as it is written, tools as they start) streams to the app.

Turns never overlap: a second message waits for the first to finish (turn_lock).

A few messages are handled without a Claude turn:
    /new            start a fresh conversation
    /help           list these commands
    /model [name]   show / set the model (/model default resets)
    /tasks          background tasks running or waiting
    #12 <text>      send <text> to background task 12 (also "#12 /approve")
    /approve        let through the one red action the guard just blocked
    /plan <text>    plan only, change nothing; reply /go to carry it out

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import config
import guard
import team
import tasks as tk

CLAUDE_TIMEOUT_S = 30 * 60      # one turn may do real work; cap it at 30 min
APPROVAL_TTL_S = 60 * 60        # a block older than this can no longer be approved
APPROVE_WORDS = tk.APPROVE_WORDS


def session_file() -> Path:
    return config.state_dir() / "session.txt"


def model_file() -> Path:
    return config.state_dir() / "model.txt"


def chat_log() -> Path:
    """The transcript the app shows (one JSON object per line)."""
    return config.state_dir() / "chat.jsonl"


def block_file() -> Path:
    return config.state_dir() / "last_block.json"


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

def system_prompt(cfg: dict) -> str:
    """Appended to Claude Code's own system prompt for every phone turn."""
    cli = shlex.quote(str(config.cli_path()))
    return f"""\
You are Han Xin (韩信), the user's general on this Mac. The user talks to you from the Han Xin \
iPhone app; your answer streams into the app, which renders markdown. The name comes from the \
Chinese general famous for "the more troops, the better": you command the user's AI work. A light \
touch of that flavor is welcome in a greeting or sign-off; everything else is plain, direct speech.

- Answer in the language the user writes in; if that is unclear, use {config.language_name(cfg)}. \
Never call the user by a name they have not told you.
- Lead with the conclusion. Short paragraphs: it is a phone screen.
- The user cannot open files on this Mac from the phone. When you mention a file, say what it is; \
put the path on the last line for reference.
- Messages may come from speech-to-text: read past homophones and typos; ask if unsure.
- Images the user sends arrive as a line like "[图片：/path/to/file.jpg]" (or "[image: ...]"). Open \
them with the Read tool.
- Work that takes more than a few minutes (changing code, long research, several things in \
parallel): dispatch it as a background task, tell the user its number, and end the turn. Do not \
make the user wait. Background tasks run one at a time per project folder, up to \
{int(cfg.get("max_parallel") or 3)} at once, and report to the phone themselves:
    {cli} task dispatch --title "<one line the user will read>" --dir <absolute project folder> <<'TASK'
    ## Task
    <what to do, in one or two sentences>
    ## Context
    <the user's words, relevant file paths, what is already known>
    ## Done when
    - <checkable result>
    TASK
  `{cli} task list` shows running and waiting tasks; `{cli} task show <n>` shows one.
  When you report a dispatch, write "dispatched #<n>" (in Chinese: "派了 #<n>"): the app turns that \
into a link to the task.
- Pushing code, deploying to production, publishing, sending messages or email, payment writes, \
deleting the home folder: these are blocked by a safety hook. If one is blocked, say plainly what \
was blocked and why you wanted it; the app shows the user an Approve button. Never work around it.
- When the user must choose, end your answer with the choices as numbered lines ("1. ...", \
"2. ..."); the app turns them into buttons. Then end the turn.
- Other Claude Code windows open on this Mac are visible to the user in the app. You may read \
their transcripts under ~/.claude/projects, but never type into them or control them. A message \
like "关于「X」（对话 abcd1234）：..." is the user replying to window X from the app: this server \
cannot pass it on, so say so, and offer to do the work here or as a background task instead.
"""


VOICE_CONTEXT = """
This turn is a voice call: the user is speaking and your answer will be read aloud.
- Speak naturally, three sentences at most, conclusion first. No paths, code, links, tables or markdown.
- For details, say "I put the details in the chat", then write them in a separate paragraph (not read aloud).
- If the user must decide, name two options clearly so they can answer "the first / the second".
"""

PLAN_SUFFIX = ("\n\n(The user wants a plan first: this turn only investigates and writes a plan, "
               "changing nothing. Say what would change and which step is riskiest.)")


def spoken_forbidden(text: str) -> bool:
    """Speech must never approve a blocked action or run a plan (approval needs a tap)."""
    if re.search(r"批准|approve", text, re.IGNORECASE):
        return True
    return re.sub(r"[\s/，。！!？?、.]", "", text).lower() in ("执行", "执行计划", "go", "开始执行", "goahead")


def help_text(cfg: dict) -> str:
    return config.t(cfg, """\
Commands (anything else goes to Claude Code as is):
- /new: start a fresh conversation
- /model: show the model; /model sonnet to switch; /model default to reset
- /plan <task>: plan only, change nothing; reply /go to carry it out
- /approve: let through the one action that was just blocked (valid for 1 hour)
- /tasks: background tasks running or waiting
- #12 <text>: reply to background task 12; "#12 /approve" approves its blocked action
- /help: this list""", """\
命令（其余文字原样交给 Claude Code）：
- /new：清空对话，重新开始
- /model：看当前模型；/model sonnet 切换；/model default 恢复默认
- /plan <任务>：只出计划不动手；满意回 /go 开始做
- /批准：放行刚才被拦的那一条（1 小时内有效）
- /tasks：看后台在跑和等你的任务
- #12 你的话：接着做 12 号后台任务；#12 /批准 放行它被拦的那一条
- /help：看这张表""")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def guard_settings(python: str | None = None) -> str:
    """Claude Code --settings JSON that hooks the red-action guard into any folder."""
    cmd = f"{shlex.quote(python or sys.executable)} {shlex.quote(str(Path(guard.__file__).resolve()))}"
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [
        {"type": "command", "command": cmd}]}]}})


def parse_stream_line(line: str):
    """One line of `claude -p --output-format stream-json`.

    Returns (progress event for the app or None, final result dict or None).
    """
    try:
        e = json.loads(line)
    except ValueError:
        return None, None
    if not isinstance(e, dict):
        return None, None
    if e.get("type") == "result":
        return None, e
    if e.get("type") != "stream_event" or e.get("parent_tool_use_id"):
        return None, None                 # skip sub-agent chatter: the user sees the main thread
    ev = e.get("event") or {}
    if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
        return {"type": "text", "text": ev["delta"].get("text", "")}, None
    if ev.get("type") == "content_block_start" and ev.get("content_block", {}).get("type") == "tool_use":
        return {"type": "tool", "name": ev["content_block"].get("name", "")}, None
    return None, None


def stream_claude(args: list, env: dict, cwd: Path, on_event=None, log=print, on_start=None,
                  cancelled: threading.Event | None = None):
    """Run claude, feeding progress to on_event. Returns (result dict or None, rc, stderr).

    on_start(proc) gets the process as soon as it runs, so the user can stop the turn
    (Chat.cancel_turn kills it and sets `cancelled`); rc is then "cancelled".
    """
    p = subprocess.Popen(args, cwd=str(cwd), text=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, bufsize=1)
    if on_start:
        on_start(p)
    killed = threading.Event()

    def kill() -> None:
        killed.set()
        p.kill()
    timer = threading.Timer(CLAUDE_TIMEOUT_S, kill)
    timer.start()
    errbuf: list = []
    drain = threading.Thread(target=lambda: errbuf.append(p.stderr.read()), daemon=True)
    drain.start()                         # keep stderr from filling its pipe and blocking claude
    result = None
    try:
        for line in p.stdout:
            progress, final = parse_stream_line(line)
            if final is not None:
                result = final
            elif progress and on_event:
                try:
                    on_event(progress)
                except Exception as e:    # a dead app connection must not kill the turn
                    log(f"on_event failed: {e!r}")
        rc = p.wait()
    finally:
        timer.cancel()
    drain.join(timeout=5)
    if cancelled is not None and cancelled.is_set():
        return None, "cancelled", ""
    if killed.is_set():
        return None, "timeout", ""
    return result, rc, "".join(errbuf)


def safe_prompt(text: str) -> str:
    """A prompt that starts with "-" would be read by the CLI as an option: indent it."""
    return " " + text if text.startswith("-") else text


OPTION_LINE = re.compile(r"^\s*(?:\*\*)?(\d)[.、)）]\s*(.+)$")


def extract_options(answer: str) -> list:
    """Numbered choices ("1. xxx" / "1）xxx") at the end of an answer become buttons in the app.
    Same rule as the app's Parsing.trailingOptions: last 12 lines, 1, 2, 3 in order, at least two."""
    opts: list = []
    for line in answer.strip().splitlines()[-12:]:
        m = OPTION_LINE.match(line)
        if m and int(m[1]) == len(opts) + 1:
            opts.append(m[2].strip().strip("*").strip())
        elif m:
            opts = [m[2].strip()] if m[1] == "1" else opts
    return opts if len(opts) >= 2 else []


def append_chat(role: str, text: str, source: str = "app") -> None:
    """One line of the transcript. role: "james" (the user) / "enzo" (Han Xin): these two
    values are what the app's ChatMessage expects, so they stay as they are."""
    chat_log().parent.mkdir(parents=True, exist_ok=True)
    with chat_log().open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "role": role, "source": source, "text": text},
                           ensure_ascii=False) + "\n")


def read_all_chat() -> list:
    try:
        lines = chat_log().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def read_chat(limit: int = 100) -> list:
    return read_all_chat()[-max(1, limit):]


# ---------------------------------------------------------------------------
# The conversation
# ---------------------------------------------------------------------------

class Chat:
    def __init__(self, cfg: dict, ledger: tk.Ledger | None = None, log=print):
        self.cfg, self.log = cfg, log
        self.claude = config.claude_bin(cfg)
        self.turn_lock = threading.Lock()
        # The running turn's claude process and the "stop pressed" flag (cancel_turn).
        self.current_proc: subprocess.Popen | None = None
        self.cancelled = threading.Event()
        self._ledger = ledger

    def ledger(self) -> tk.Ledger:
        if self._ledger is None:
            self._ledger = tk.Ledger()
        return self._ledger

    # --- one Claude turn ---------------------------------------------------
    def run_claude(self, text: str, mode: str = "bypassPermissions", approved_key: str | None = None,
                   on_event=None, context: str = "") -> str:
        """Run one turn and return the answer text.

        mode: Claude Code permission mode; "plan" makes it plan without touching anything.
        approved_key: the exact call the user approved; the guard lets only that through.
        """
        session = session_file().read_text().strip() if session_file().exists() else ""
        model = (model_file().read_text().strip() if model_file().exists() else "") or self.cfg.get("model", "")
        env = dict(os.environ)
        env[guard.BLOCK_FILE_ENV] = str(block_file())
        env.pop(guard.APPROVED_ENV, None)
        env.pop(guard.APPROVAL_FILE_ENV, None)
        ticket = config.state_dir() / "approval.ticket"
        try:
            ticket.unlink()            # an unused ticket from an earlier turn never carries over
        except FileNotFoundError:
            pass
        if approved_key:
            ticket.parent.mkdir(parents=True, exist_ok=True)
            ticket.write_text("1")
            env[guard.APPROVED_ENV] = approved_key
            env[guard.APPROVAL_FILE_ENV] = str(ticket)
        cwd = config.workdir(self.cfg)
        for attempt in ("resume", "fresh"):
            if attempt == "resume" and not session:
                continue                 # no session yet: go straight to fresh
            if self.cancelled.is_set():  # stopped before claude even started
                return self.stopped_answer()
            args = [self.claude, "-p", safe_prompt(text), "--output-format", "stream-json", "--verbose",
                    "--include-partial-messages", "--permission-mode", mode,
                    "--settings", guard_settings(), "--append-system-prompt",
                    (context or system_prompt(self.cfg)) + (team.TEAM_RULES if team.orbit_conf(self.cfg) else "")]
            mcp = team.mcp_config_file(self.cfg)     # the team's Orbit board, when connected
            if mcp:
                args += ["--mcp-config", str(mcp)]
            if model:
                args += ["--model", model]
            if attempt == "resume":
                args += ["--resume", session]
            try:
                out, rc, err = stream_claude(args, env, cwd, on_event, log=self.log,
                                             on_start=self._set_proc, cancelled=self.cancelled)
            finally:
                self.current_proc = None
            if rc == "cancelled":
                # Never retry as "fresh": that would throw away the conversation's session.
                return self.stopped_answer()
            if rc == "timeout":
                return config.t(self.cfg, f"This turn ran for over {CLAUDE_TIMEOUT_S // 60} minutes, so I stopped it. "
                                          "Try a smaller step, or dispatch it as a background task.",
                                f"这一轮跑了超过 {CLAUDE_TIMEOUT_S // 60} 分钟，我先停了。拆小一点再发我，或派成后台任务。")
            if out is None:
                self.log(f"claude gave no result rc={rc} attempt={attempt}: {err.strip()[:300]}")
                if attempt == "resume":
                    continue             # e.g. a stale session id: start a new conversation
                return config.t(self.cfg, "Something went wrong and I got no answer. See ~/.hanxin/logs/server.log.",
                                "我这边出错了，没拿到回答。日志在 ~/.hanxin/logs/server.log。")
            if out.get("session_id"):
                session_file().parent.mkdir(parents=True, exist_ok=True)
                session_file().write_text(out["session_id"])
            if out.get("is_error") and attempt == "resume" and not out.get("result"):
                continue
            return out.get("result") or config.t(self.cfg, "(no text this turn)", "（这一轮没有文字输出）")
        return config.t(self.cfg, "Something went wrong and I got no answer.", "我这边出错了，没拿到回答。")

    # --- commands ----------------------------------------------------------
    def approve(self):
        """/approve: ("reply", text) or ("claude", (prompt, approved key))."""
        try:
            block = json.loads(block_file().read_text())
        except (FileNotFoundError, ValueError):
            return "reply", config.t(self.cfg, "Nothing is waiting for approval.", "现在没有待批准的动作。")
        try:
            block_file().unlink()        # one approval, one use
        except FileNotFoundError:
            pass
        if time.time() - block.get("time", 0) > APPROVAL_TTL_S:
            return "reply", config.t(self.cfg, "That block is over an hour old and has expired. Ask again if you still want it.",
                                     "被拦的那条已经超过 1 小时，作废了。还要做就重新说一遍。")
        key, reason = block["key"], block["reason"]
        self.log(f"approved {reason}: {key[:200]}")
        shown = key[len("Bash:"):] if key.startswith("Bash:") else key
        prompt = (f"The user approved the action that was just blocked ({reason}):\n{shown}\n"
                  "Only this exact call is let through; changing one character blocks it again. "
                  "Run it now, then finish what you were doing.")
        return "claude", (prompt, key)

    def set_model(self, arg: str) -> str:
        if not arg:
            cur = model_file().read_text().strip() if model_file().exists() else ""
            return config.t(self.cfg, f"Model: {cur or 'default (Claude Code settings)'}.",
                            f"当前模型：{cur or '默认（跟 Claude Code 设置走）'}。")
        if arg in ("default", "默认"):
            try:
                model_file().unlink()
            except FileNotFoundError:
                pass
            return config.t(self.cfg, "OK, back to the default model.", "好，恢复默认模型。")
        model_file().parent.mkdir(parents=True, exist_ok=True)
        model_file().write_text(arg)
        return config.t(self.cfg, f"OK, using {arg} until you send /model default.",
                        f"好，之后都用 {arg}，直到你发 /model default。")

    def stopped_answer(self) -> str:
        return config.t(self.cfg, "(Stopped.)", "（已停下。）")

    def _set_proc(self, proc) -> None:
        self.current_proc = proc
        if self.cancelled.is_set():      # stop arrived while claude was starting
            proc.kill()

    def cancel_turn(self) -> bool:
        """Stop the turn running now (the app's stop button, like Esc in Claude Code).
        Kills its claude process; the turn answers stopped_answer(). Returns False when idle."""
        if not self.turn_lock.locked():
            return False
        self.cancelled.set()
        p = self.current_proc
        if p is not None and p.poll() is None:
            p.kill()
        self.log("turn stopped by the user")
        return True

    def clear_chat(self):
        """Clear the chat shown in the app: the transcript is moved to state/chat-archive/
        (kept, not deleted) and the Claude session is dropped, so what Han Xin remembers
        matches what the screen shows. Refused while a turn is running.
        Returns (ok, archived path or "" | reason)."""
        if not self.turn_lock.acquire(blocking=False):
            return False, config.t(self.cfg, "Still answering the last message; clear it after that.",
                                   "正在回上一条，等它回完再清。")
        try:
            try:
                session_file().unlink()
            except FileNotFoundError:
                pass
            if not chat_log().exists() or chat_log().stat().st_size == 0:
                return True, ""
            folder = config.state_dir() / "chat-archive"
            folder.mkdir(parents=True, exist_ok=True)
            dest = folder / time.strftime("chat-%Y%m%d-%H%M%S.jsonl")
            chat_log().replace(dest)
            return True, str(dest)
        finally:
            self.turn_lock.release()

    # --- one message -------------------------------------------------------
    def respond(self, text: str, source: str = "app", on_event=None, voice: bool = False,
                spoken: bool = False) -> dict:
        """Answer one message. Returns {"answer", "blocked": {reason, key} | None, "options"}."""
        with self.turn_lock:
            self.cancelled.clear()       # a stop is for the turn it was pressed in
            append_chat("james", text, source)
            result = self._respond(text, on_event, voice, spoken or voice)
            append_chat("enzo", result["answer"], source)
            return result

    def _respond(self, text: str, on_event=None, voice: bool = False, spoken: bool = False) -> dict:
        def reply(answer: str) -> dict:
            return {"answer": answer, "blocked": None, "options": []}
        if spoken and spoken_forbidden(text):
            return reply(config.t(self.cfg, "Approvals and running a plan need a tap in the app; spoken words don't count.",
                                  "批准要在 App 里点；执行计划请打字或点按钮。语音里说的不算。"))
        mode, approved_key = "bypassPermissions", None
        if text in ("/new", "新对话"):
            try:
                session_file().unlink()
            except FileNotFoundError:
                pass
            return reply(config.t(self.cfg, "OK, fresh start.", "好，另起一局。"))
        if text in ("/help", "帮助"):
            return reply(help_text(self.cfg))
        if text == "/model" or text.startswith("/model "):
            return reply(self.set_model(text[len("/model"):].strip()))
        task_ref = re.match(r"^[#＃](\d+)\s*(.*)$", text, re.S)
        if task_ref:
            return reply(tk.reply(self.ledger(), int(task_ref[1]), task_ref[2].strip() or "continue", self.cfg))
        if text in ("/tasks", "/任务", "任务"):
            return reply(tk.format_list(self.ledger().active(), self.cfg))
        if text in APPROVE_WORDS:
            kind, payload = self.approve()
            if kind == "reply":
                return reply(payload)
            text, approved_key = payload
        if text.startswith("/plan"):
            text = (text[len("/plan"):].strip() or "Make a plan for what we just discussed.") + PLAN_SUFFIX
            mode = "plan"
        elif text in ("/go", "执行", "执行计划"):
            text = "The user approved the plan above. Carry it out."
        started = time.time()
        block_before = self.block_mtime()
        context = system_prompt(self.cfg) + (VOICE_CONTEXT if voice else "")
        answer = self.run_claude(text, mode=mode, approved_key=approved_key, on_event=on_event, context=context)
        blocked = None
        if self.block_mtime() > block_before:     # the guard blocked something this turn
            try:
                b = json.loads(block_file().read_text())
                blocked = {"reason": b["reason"], "key": b["key"]}
            except (FileNotFoundError, ValueError, KeyError):
                pass
        self.log(f"turn done secs={time.time() - started:.0f} chars={len(answer)}")
        return {"answer": answer, "blocked": blocked, "options": extract_options(answer)}

    @staticmethod
    def block_mtime() -> float:
        try:
            return block_file().stat().st_mtime
        except FileNotFoundError:
            return 0.0
