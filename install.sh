#!/bin/bash
# Han Xin server installer for macOS.
#
#   curl -fsSL https://jamesai.dev/hanxin/install.sh | bash
#
# What it does (every step prints one plain sentence if it fails):
#   1. checks this is a Mac, Python 3.9+ is there, and Claude Code is installed and signed in;
#   2. downloads the latest release from GitHub (iamzifei/hanxin) into ~/.hanxin/app;
#   3. writes ~/.hanxin/config.json with a fresh random token (kept as is when upgrading);
#   4. installs two launchd agents (server on port 8790, background-task worker);
#   5. shows the pairing link + QR code for the iPhone app (`hanxin pair`).
# Running it again upgrades in place and keeps your config, conversation and tasks.
#
# Options:   --no-launchd   install files only, don't start anything (for testing)
#            --port N       use port N instead of 8790 (new installs only)
#            --no-open      don't open the QR page in the browser
# Env:       HANXIN_SRC=<folder>   install from a local checkout instead of GitHub
#            HANXIN_HOME=<folder>  install somewhere other than ~/.hanxin
#            HANXIN_PYTHON=<path>  use another python3 (default /usr/bin/python3)
set -euo pipefail

# Everything is inside main(), called on the last line: if the download is cut off half-way
# under `curl | bash`, nothing runs. Commands that could read stdin get </dev/null, because
# under `curl | bash` stdin is the rest of this script.
main() {
REPO="iamzifei/hanxin"
HX="${HANXIN_HOME:-$HOME/.hanxin}"
PY="${HANXIN_PYTHON:-/usr/bin/python3}"
PORT=8790
LAUNCHD=1
OPEN_FLAG=""

while [ $# -gt 0 ]; do
  case "$1" in
    --no-launchd) LAUNCHD=0 ;;
    --port) PORT="${2:?--port needs a number}"; shift ;;
    --no-open) OPEN_FLAG="--no-open" ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

say()  { printf '%s\n' "$*"; }
fail() { printf '\n✗ %s\n' "$*" >&2; exit 1; }

# --- 1. checks ---------------------------------------------------------------
[ "$(uname -s)" = "Darwin" ] || fail "Han Xin's server runs on macOS only."

if [ "$PY" = "/usr/bin/python3" ] && ! /usr/bin/xcode-select -p >/dev/null 2>&1; then
  fail "Python 3 is missing: run  xcode-select --install  , wait for it to finish, then run this command again."
fi
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1 \
  || fail "Python 3.9 or newer is needed: run  xcode-select --install  , then run this command again."

CLAUDE="$(command -v claude 2>/dev/null || true)"
for c in "$HOME/.local/bin/claude" "$HOME/.claude/local/claude" /opt/homebrew/bin/claude /usr/local/bin/claude; do
  [ -n "$CLAUDE" ] && break
  [ -x "$c" ] && CLAUDE="$c"
done
[ -n "$CLAUDE" ] || fail "Claude Code is not installed: install it (https://claude.com/claude-code), open it once, then run this command again."

AUTH="$("$CLAUDE" auth status --json </dev/null 2>/dev/null || true)"
if [ -z "$AUTH" ]; then
  say "! Could not check the Claude Code sign-in (older version?). If replies never come, run  claude  once and sign in."
elif ! printf '%s' "$AUTH" | "$PY" -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("loggedIn") else 1)' 2>/dev/null; then
  fail "Claude Code is not signed in: run  claude  in Terminal once, sign in, then run this command again."
fi
say "✓ macOS, Python $("$PY" -c 'import platform; print(platform.python_version())'), Claude Code at $CLAUDE"

# --- 2. code -----------------------------------------------------------------
mkdir -p "$HX"
STAGE="$HX/app.new"
rm -rf "$STAGE"
mkdir -p "$STAGE"
if [ -n "${HANXIN_SRC:-}" ]; then
  [ -f "$HANXIN_SRC/hanxin/server.py" ] || fail "HANXIN_SRC=$HANXIN_SRC is not a hanxin checkout."
  (cd "$HANXIN_SRC" && tar -cf - --exclude .git --exclude __pycache__ --exclude .pytest_cache .) | (cd "$STAGE" && tar -xf -)
  say "✓ Copied from $HANXIN_SRC"
else
  META="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null)" \
    || fail "Could not reach GitHub to download Han Xin. Check the internet connection and try again."
  TARBALL="$(printf '%s' "$META" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("tarball_url",""))')"
  VERSION="$(printf '%s' "$META" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("tag_name",""))')"
  [ -n "$TARBALL" ] || fail "No Han Xin release found on GitHub yet. Try again later."
  curl -fsSL "$TARBALL" | tar -xzf - -C "$STAGE" --strip-components=1 \
    || fail "The download from GitHub failed. Try again in a minute."
  [ -f "$STAGE/hanxin/server.py" ] || fail "The downloaded release looks broken. Try again later."
  say "✓ Downloaded Han Xin $VERSION"
fi
rm -rf "$HX/app.old"
[ -d "$HX/app" ] && mv "$HX/app" "$HX/app.old"
mv "$STAGE" "$HX/app"
rm -rf "$HX/app.old"

# --- 3. config (kept when upgrading; token generated once) -------------------
mkdir -p "$HX/state" "$HX/logs" "$HX/bin"
chmod 700 "$HX"
# Language for the server's own messages: macOS's first preferred language
# (zh-Hant / zh-TW / zh-HK -> zh-Hant, other zh -> zh-Hans, everything else -> en).
HANXIN_HOME="$HX" HX_PORT="$PORT" HX_CLAUDE="$CLAUDE" "$PY" - <<'PY'
import json, os, secrets, sys
from pathlib import Path
sys.path.insert(0, str(Path(os.environ["HANXIN_HOME"]) / "app" / "hanxin"))
import config
path = Path(os.environ["HANXIN_HOME"]) / "config.json"
try:
    cfg = json.loads(path.read_text())
    new = False
except (OSError, ValueError):
    cfg, new = {}, True
if not cfg.get("token"):
    cfg["token"] = secrets.token_urlsafe(32)
if new:
    cfg["port"] = int(os.environ["HX_PORT"])
    cfg.setdefault("workdir", "~")
if cfg.get("language") not in config.LANGUAGES:     # new install, or an older config ("lang")
    cfg["language"] = config.mac_language()
cfg.pop("lang", None)
cfg["claude_bin"] = os.environ["HX_CLAUDE"]      # refreshed on every install: it may have moved
tmp = path.with_suffix(".tmp")
tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
tmp.chmod(0o600)
tmp.replace(path)
print("✓ Config " + ("created" if new else "kept") + f": {path} (language: {cfg['language']})")
PY
PORT="$(HANXIN_HOME="$HX" "$PY" -c 'import json,os; print(json.load(open(os.environ["HANXIN_HOME"]+"/config.json")).get("port", 8790))')"

# --- the `hanxin` command ------------------------------------------------------
cat > "$HX/bin/hanxin" <<EOF
#!/bin/bash
# hanxin command-line tool (written by install.sh)
export HANXIN_HOME="$HX"
exec "$PY" "$HX/app/hanxin/cli.py" "\$@"
EOF
chmod 755 "$HX/bin/hanxin"

# --- 4. launchd ---------------------------------------------------------------
if [ "$LAUNCHD" = "1" ]; then
  AGENTS="$HOME/Library/LaunchAgents"
  mkdir -p "$AGENTS"
  CLAUDE_DIR="$(dirname "$CLAUDE")"
  for role in server worker; do
    label="dev.jamesai.hanxin.$role"
    plist="$AGENTS/$label.plist"
    cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>$HX/app/hanxin/$role.py</string></array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HANXIN_HOME</key><string>$HX</string>
    <key>PATH</key><string>$CLAUDE_DIR:$HX/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>WorkingDirectory</key><string>$HOME</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$HX/logs/$role.launchd.log</string>
  <key>StandardErrorPath</key><string>$HX/logs/$role.launchd.log</string>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)/$label" </dev/null >/dev/null 2>&1 || true
    # bootout finishes in the background: retry bootstrap for a few seconds on upgrades.
    started=0
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      if launchctl bootstrap "gui/$(id -u)" "$plist" </dev/null >/dev/null 2>&1; then started=1; break; fi
      sleep 0.5
    done
    [ "$started" = "1" ] || fail "macOS refused to start $label. Run  launchctl bootstrap gui/\$(id -u) $plist  to see why."
  done
  ok=0
  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:$PORT/api/health" </dev/null >/dev/null 2>&1; then ok=1; break; fi
    sleep 0.5
  done
  [ "$ok" = "1" ] || fail "The server did not start. See  $HX/logs/server.launchd.log  (port $PORT may be in use)."
  say "✓ Server running on port $PORT, worker running"
else
  say "✓ Files installed (launchd agents skipped: --no-launchd)"
fi

# --- 5. pair ------------------------------------------------------------------
say ""
"$HX/bin/hanxin" pair $OPEN_FLAG </dev/null
say ""
say "Commands: $HX/bin/hanxin status | logs | restart | pair | uninstall"
}

main "$@"
