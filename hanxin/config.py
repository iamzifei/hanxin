"""Where hanxin keeps its files, and how it reads its configuration.

Everything lives under one folder, HANXIN_HOME (default ~/.hanxin):

    ~/.hanxin/
      app/            the code (this repository, replaced on upgrade)
      bin/hanxin      the command-line tool
      config.json     token, port, working directory ... (kept on upgrade)
      state/          conversation, task ledger, notifications, uploads ...
      logs/           server.log, worker.log

Paths are computed on every call (not frozen at import time), so tests and the
installer can point HANXIN_HOME somewhere else just by setting the variable.

This file must run on the macOS system Python (3.9): no `match`, no `X | Y` at runtime.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_PORT = 8790

# The push relay forwards notifications to Apple (APNs) for every hanxin server, so no
# user ever needs an Apple signing key. The real address is filled in by the maintainer;
# while it still contains "REPLACE" push notifications are simply switched off.
DEFAULT_PUSH_RELAY = "https://hanxin-push.REPLACE.workers.dev"


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def home() -> Path:
    """The hanxin folder (HANXIN_HOME, else ~/.hanxin)."""
    return Path(os.environ.get("HANXIN_HOME") or (Path.home() / ".hanxin")).expanduser()


def state_dir() -> Path:
    return home() / "state"


def logs_dir() -> Path:
    return home() / "logs"


def config_path() -> Path:
    return home() / "config.json"


def cli_path() -> Path:
    """The `hanxin` command the model calls to dispatch background tasks."""
    return home() / "bin" / "hanxin"


def app_dir() -> Path:
    """The folder this code runs from (…/app/hanxin)."""
    return Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULTS = {
    "token": "",                 # bearer token the iPhone app sends with every request
    "port": DEFAULT_PORT,
    "bind": "0.0.0.0",           # requests from non-private addresses are refused anyway
    "workdir": "~",              # where the main conversation runs
    "claude_bin": "",            # absolute path of the `claude` CLI (launchd has a tiny PATH)
    "model": "",                 # empty = whatever Claude Code is set to
    "lang": "en",                # language of the few messages the server writes itself
    "push_relay": "",            # empty = DEFAULT_PUSH_RELAY
    "openai_api_key": "",        # optional: enables /api/tts (cloud voice); otherwise 404
    "quiet_hours": ["22:00", "08:30"],   # only urgent notifications in this window
    "max_parallel": 3,           # background tasks running at once
}


def load() -> dict:
    """config.json merged over the defaults. A missing or broken file gives the defaults."""
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(config_path().read_text()))
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg: dict) -> None:
    """Write config.json atomically and readable only by this user (it holds the token)."""
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)


def push_relay(cfg: dict) -> str:
    """The relay URL to use, or "" when push is not available yet."""
    url = (cfg.get("push_relay") or DEFAULT_PUSH_RELAY).rstrip("/")
    return "" if "REPLACE" in url else url


def workdir(cfg: dict) -> Path:
    return Path(os.path.expanduser(cfg.get("workdir") or "~"))


def claude_bin(cfg: dict) -> str:
    import shutil
    return cfg.get("claude_bin") or shutil.which("claude") or "claude"


def t(cfg: dict, en: str, zh: str) -> str:
    """Pick the English or Chinese version of a message the server writes itself."""
    return zh if str(cfg.get("lang", "en")).startswith("zh") else en


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def this_machine() -> str:
    """macOS LocalHostName (stable, no .local suffix); falls back to the hostname."""
    try:
        r = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True,
                           text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return socket.gethostname().split(".")[0]


def make_logger(name: str):
    """log(msg) -> appends a timestamped line to logs/<name>.log and echoes it to stderr."""
    def log(msg: str) -> None:
        line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
        print(line, file=sys.stderr, flush=True)
        try:
            logs_dir().mkdir(parents=True, exist_ok=True)
            with (logs_dir() / f"{name}.log").open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    return log
