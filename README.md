# Han Xin server (hanxin-server)

[中文说明](README.zh-CN.md)

Drive Claude Code on your Mac from your iPhone.

Han Xin is an iPhone app plus this small server that runs on your own Mac. You talk to one
ongoing Claude Code conversation from your phone; it answers with your Mac's files, tools and
your own Claude Code login. Longer jobs become background tasks that run on the Mac while you
are away and notify your phone when they finish or need an answer. Risky actions (pushing code,
deploying, sending email) are blocked until you tap Approve.

Nothing runs in the cloud except push notifications: the server lives on your Mac and only
answers your phone over your local network or Tailscale.

## Requirements

- A Mac with a recent macOS, switched on while you want to use it.
- Python 3.9+ — the one that comes with Apple's Command Line Tools is enough
  (`xcode-select --install` if you have never installed them).
- [Claude Code](https://claude.com/claude-code) installed **and signed in** on that Mac
  (run `claude` once in Terminal and log in).
- The Han Xin iPhone app: join the TestFlight beta at
  <https://testflight.apple.com/join/3cMe7sUc>.
- Optional: [Tailscale](https://tailscale.com) on the Mac and the phone, to connect from anywhere
  (without it the phone must be on the same Wi-Fi as the Mac).

## Install

```bash
curl -fsSL https://jamesai.dev/hanxin/install.sh | bash
```

The installer checks the requirements (one plain sentence for anything missing), installs into
`~/.hanxin`, starts two background services, and opens a page with a QR code.

## Pair your phone

Open the Han Xin app and scan the QR code. To show it again at any time:

```bash
~/.hanxin/bin/hanxin pair
```

The QR code holds a link like `hanxin://pair?u=http%3A%2F%2F100.x.y.z%3A8790&t=<token>`:
your Mac's address (Tailscale if available, otherwise its local-network address) and the
access token.

## Everyday commands

```bash
~/.hanxin/bin/hanxin status      # is it running, which address, how many tasks
~/.hanxin/bin/hanxin logs -f     # follow the server log (--worker for the task worker)
~/.hanxin/bin/hanxin restart     # restart both services
~/.hanxin/bin/hanxin pair        # show the pairing QR code again
```

In the chat you can also send `/new` (fresh conversation), `/tasks`, `/model sonnet`,
`/plan <task>` then `/go`, and `#12 <text>` to reply to background task 12. `/help` lists them.

## Team board (optional)

If your team uses [Orbit](https://orbitboard.app), Han Xin can post to it as you. No Orbit account yet? Sign up at [orbitboard.app](https://orbitboard.app) with your email and a code (free); you get a board of your own to try.

1. In Orbit, open Settings → AI access (`orbitboard.app/settings/agents`) and make a key.
2. In the app: Settings → Team board → paste the key → Connect. (Or on the Mac: `hanxin team connect <key>` then `hanxin restart`.)
3. Long-press any message → **Post to team**. Han Xin finds the right card and adds it as your comment; a decision someone else must make becomes a pending item for them.
4. Hand work to a teammate: say "give the filter to Ann by Friday". Han Xin drafts the card (title, what done looks like, due date, who); the app shows the draft with **Create**. Only your tap puts it on the board and notifies Ann, and Han Xin tells you when the card is done. Several cards from one message come as one batch you can create in one tap.

Han Xin reads the board whenever it helps, but writes only when you ask. Your conversations stay on your Mac; nothing goes to the team that you did not tell it to post. `hanxin team disconnect` removes the key.

Before answering about the team it reads the project brief (where things stand, each teammate's current state, decisions). Card links open in the app as a full card page (description, checklist, comments, history).

## Open anything in full

Tap any Claude Code window in the app to read the whole conversation, page by page: what was said, every step it ran (commands, files read or changed) and errors.

## How it works

| Piece | What it does |
|---|---|
| `server.py` | HTTP API for the app on port 8790; streams each chat turn of `claude -p --resume` |
| `worker.py` | Runs background tasks (`claude -p` in the task's folder), up to 3 at once |
| `guard.py` | Claude Code hook that blocks red actions until you approve them |
| `tasks.db` | Local SQLite ledger of background tasks |
| push relay | Forwards notifications to Apple; sees only the notification text, stores nothing |

Files: code in `~/.hanxin/app`, settings in `~/.hanxin/config.json`, conversation and tasks in
`~/.hanxin/state`, logs in `~/.hanxin/logs`. launchd services: `dev.jamesai.hanxin.server`
and `dev.jamesai.hanxin.worker`.

Settings you may want to change in `config.json` (then `hanxin restart`):
`workdir` (folder the main conversation runs in, default your home folder), `model`,
`quiet_hours` (default 22:00–08:30: only urgent notifications), `max_parallel`,
`language` (`en`, `zh-Hans` or `zh-Hant`, set from macOS at install: the server's own messages and notifications), and `openai_api_key`
(optional: lets the app read answers aloud with OpenAI's voice; without it the phone's own voice is used).

## Security model

- **Token.** A random token (`secrets.token_urlsafe(32)`) is created at install. Every API request
  needs it. It is stored only in `~/.hanxin/config.json` (readable by you only) and in the app.
  Anyone with the token can drive Claude Code on your Mac: don't share the QR code. To change it,
  delete the `token` line from `config.json`, re-run the installer and pair again.
- **Network.** The server refuses requests from public internet addresses; only this Mac, private
  local networks and Tailscale (100.64.0.0/10) are served. Don't port-forward it. Traffic on your
  LAN is plain HTTP, so prefer Tailscale (encrypted) on networks you don't trust.
- **Red-action guard.** Claude Code runs with permissions bypassed so it can work unattended. A
  PreToolUse hook blocks `git push`, merging PRs, production deploys (Vercel, Cloudflare, Netlify,
  Firebase, Fly), publishing packages, sending email/messages through tools, Stripe writes and
  `rm -rf ~`. A blocked action shows an Approve button in the app; approving lets through exactly
  that one call, once, within an hour. Approvals are never accepted from spoken input or from a
  lock-screen reply, and the guard stops Claude Code from reading Han Xin's own token,
  task ledger or pairing page, so it cannot approve its own blocked actions. The guard is a speed bump, not a sandbox: a determined command can dodge a
  pattern. Only connect it to Claude Code you would trust at the keyboard.
- **Push.** Notifications go through a relay that holds the Apple push key. It receives the
  notification text and your device token, forwards them to Apple, and keeps neither.
- **Your own login.** Everything runs as you, with your Claude Code subscription or API key. No
  keys are shipped with this server.

## Uninstall

```bash
~/.hanxin/bin/hanxin uninstall
```

It stops both services, removes them from launchd, and deletes `~/.hanxin` (after you type `yes`).
Remove the server from the app's settings too.

## Troubleshooting

- **The phone can't connect.** Same Wi-Fi (or Tailscale on both)? Run `hanxin status`. If macOS
  asks whether "python3" may accept incoming connections, choose Allow.
- **macOS asks for access to Documents / Desktop.** Claude Code is reading files there on your behalf;
  allow it if you want it to work in those folders.
- **Answers never arrive.** Run `claude` in Terminal and check you are signed in; see `hanxin logs`.

## Development

```bash
python3 -m pytest -q          # tests (pytest needed only for development)
HANXIN_SRC=$PWD HANXIN_HOME=/tmp/hx-test bash install.sh --no-launchd --port 8799 --no-open
```

The server itself uses only the Python standard library and must keep running on Python 3.9.

## License

MIT. The QR code library (`hanxin/qrcode.js`) is © Kazuhiko Arase, MIT.
