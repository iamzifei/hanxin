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
# user ever needs an Apple signing key. It sees the notification text and the device token,
# forwards them, and keeps neither. Override with "push_relay" in config.json; a URL that
# contains "REPLACE" (or an empty override plus no default) switches push off.
DEFAULT_PUSH_RELAY = "https://hanxin-push.agent-otp-api.workers.dev"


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
    "language": "en",            # en | zh-Hans | zh-Hant: messages and notifications the server writes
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


LANGUAGES = ("en", "zh-Hans", "zh-Hant")

# Simplified -> Traditional, for exactly the characters this server's own Chinese messages
# use (generated with ICU's Hans-Hant transform, then checked by hand: 啟 not 啓).
# Character-by-character is enough for these short, plain sentences.
_S2T = str.maketrans(dict(pair for pair in (w.split(":") for w in (
    "个:個 传:傳 关:關 内:內 决:決 刚:剛 别:別 办:辦 务:務 动:動 发:發 号:號 后:後 启:啟 图:圖 处:處 "
    "复:復 对:對 帮:幫 废:廢 开:開 张:張 当:當 录:錄 总:總 执:執 扫:掃 报:報 拦:攔 换:換 攒:攢 断:斷 "
    "无:無 时:時 机:機 杀:殺 条:條 来:來 样:樣 没:沒 满:滿 点:點 现:現 着:著 码:碼 经:經 结:結 给:給 "
    "计:計 认:認 记:記 论:論 设:設 访:訪 话:話 详:詳 语:語 说:說 请:請 败:敗 轮:輪 输:輸 边:邊 过:過 "
    "还:還 这:這 进:進 连:連 选:選 钟:鐘 钮:鈕 错:錯 长:長 问:問 队:隊 韩:韓 页:頁 摘:摘 档:檔 "
    "库:庫 应:應 种:種 类:類 显:顯 签:簽 灵:靈 体:體 将:將 为:為 从:從 两:兩 写:寫 读:讀 让:讓 "
    "钥:鑰 并:並 么:麼 们:們 会:會 阅:閱 签:簽 层:層 弃:棄 仅:僅 状:狀 态:態 统:統 线:線 网:網 "
    "终:終 双:雙 头:頭 单:單 里:裡 志:誌 余:餘 划:劃").split())))


def language(cfg: dict) -> str:
    """The user's language: "en", "zh-Hans" or "zh-Hant" (older configs had "lang": "zh")."""
    lang = str(cfg.get("language") or "")
    if lang in LANGUAGES:
        return lang
    return "zh-Hans" if str(cfg.get("lang", "")).startswith("zh") else "en"


def to_hant(text: str) -> str:
    return text.translate(_S2T)


def t(cfg: dict, en: str, zh: str) -> str:
    """A message the server writes itself, in the user's language. `zh` is written in
    Simplified Chinese; Traditional is derived from it."""
    lang = language(cfg)
    if lang == "zh-Hans":
        return zh
    if lang == "zh-Hant":
        return to_hant(zh)
    return en


def language_name(cfg: dict) -> str:
    return {"en": "English", "zh-Hans": "Simplified Chinese", "zh-Hant": "Traditional Chinese"}[language(cfg)]


def mac_language() -> str:
    """macOS's first preferred language mapped to en / zh-Hans / zh-Hant."""
    try:
        out = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return "en"
    return map_language(next((ln.strip(' ",()') for ln in out.splitlines() if ln.strip(' ",()')), ""))


def map_language(code: str) -> str:
    c = code.replace("_", "-").lower()
    if c.startswith("zh-hant") or c.startswith("zh-tw") or c.startswith("zh-hk") or c.startswith("zh-mo"):
        return "zh-Hant"
    if c.startswith("zh"):
        return "zh-Hans"
    return "en"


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
