#!/usr/bin/env python3
"""`hanxin`: the command-line tool (installed as ~/.hanxin/bin/hanxin).

    hanxin pair [--no-open]     show the pairing link + QR code for the iPhone app
    hanxin status               is the server / worker running, what address, how many tasks
    hanxin logs [-f] [--worker] the last lines of the server (or worker) log
    hanxin restart              restart the server and the worker
    hanxin uninstall [--yes]    stop everything and delete ~/.hanxin
    hanxin task dispatch --title T --dir D [--prompt P | stdin]   queue a background task
    hanxin task list | show <n> | reply <n> <text>

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import socket
import subprocess
import time
import sys
import urllib.request
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402
import tasks as tk  # noqa: E402
import team  # noqa: E402

LABELS = ("dev.jamesai.hanxin.server", "dev.jamesai.hanxin.worker")
TAILSCALE_CLIS = ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale")


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------

def _run(argv: list, timeout: float = 5) -> str:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def is_tailscale_ip(ip: str) -> bool:
    """Tailscale hands out addresses in 100.64.0.0/10 (100.64.x.x – 100.127.x.x)."""
    parts = ip.split(".")
    return len(parts) == 4 and parts[0] == "100" and parts[1].isdigit() and 64 <= int(parts[1]) <= 127


def tailscale_ip() -> str:
    for cli in TAILSCALE_CLIS:
        exe = shutil.which(cli) or (cli if os.path.exists(cli) else "")
        if exe:
            for line in _run([exe, "ip", "-4"]).splitlines():
                if is_tailscale_ip(line.strip()):
                    return line.strip()
    # No CLI (App Store version without it on PATH): look at the interfaces directly.
    for line in _run(["/sbin/ifconfig"]).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "inet" and is_tailscale_ip(parts[1]):
            return parts[1]
    return ""


def lan_ip() -> str:
    for iface in ("en0", "en1", "en2"):
        ip = _run(["/usr/sbin/ipconfig", "getifaddr", iface])
        if ip:
            return ip
    try:                         # the interface the default route uses; no packet is sent
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return ""


def server_address(cfg: dict) -> str:
    port = int(cfg.get("port") or config.DEFAULT_PORT)
    host = cfg.get("public_host") or tailscale_ip() or lan_ip() or "127.0.0.1"
    return f"http://{host}:{port}"


def pair_link(url: str, token: str) -> str:
    """hanxin://pair?u=<url-encoded server URL>&t=<token> (the app's pairing format)."""
    return f"hanxin://pair?u={quote(url, safe='')}&t={quote(token, safe='')}"


# ---------------------------------------------------------------------------
# pair
# ---------------------------------------------------------------------------

PAIR_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pair Han Xin</title>
<style>
 body {{ font: 16px/1.5 -apple-system, system-ui, sans-serif; margin: 0; background: #f6f3ec; color: #1d1b18; }}
 main {{ max-width: 520px; margin: 48px auto; padding: 0 24px; text-align: center; }}
 h1 {{ font-size: 28px; margin: 0 0 8px; }}
 #qr {{ background: #fff; display: inline-block; padding: 16px; border-radius: 12px; margin: 24px 0; }}
 #qr img {{ display: block; width: 300px; height: 300px; image-rendering: pixelated; }}
 code {{ word-break: break-all; font-size: 12px; background: #ebe6db; padding: 6px 8px; border-radius: 6px; display: block; }}
 .muted {{ color: #6b665e; font-size: 14px; }}
</style></head><body><main>
<h1>Scan with the Han Xin app</h1>
<p>用韩信 App 扫这个码，连上这台 Mac。</p>
<div id="qr"></div>
<p class="muted">Server: {server}<br>This page contains your access token. Close it after pairing; don't share screenshots of it.<br>
此页含访问令牌，配对后关掉，别截图外传。</p>
<code>{link_html}</code>
</main>
<script>{qrjs}</script>
<script>
 var qr = qrcode(0, "M");
 qr.addData({link_js});
 qr.make();
 document.getElementById("qr").innerHTML = qr.createImgTag(8, 0);
</script>
</body></html>
"""


def write_pair_page(link: str, server: str) -> Path:
    qrjs = (config.app_dir() / "qrcode.js").read_text(encoding="utf-8")
    page = PAIR_PAGE.format(server=html.escape(server), link_html=html.escape(link),
                            link_js=json.dumps(link), qrjs=qrjs)
    path = config.home() / "pair.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(page, encoding="utf-8")
    path.chmod(0o600)                   # it holds the token
    return path


def cmd_pair(args) -> int:
    cfg = config.load()
    if not cfg.get("token"):
        print("No token in config.json. Run the installer again.", file=sys.stderr)
        return 1
    server = server_address(cfg)
    link = pair_link(server, cfg["token"])
    page = write_pair_page(link, server)
    print(f"Server address: {server}")
    if "127.0.0.1" in server:
        print("Warning: no network address found. Connect this Mac to Wi-Fi or Tailscale, then run `hanxin pair` again.")
    elif not is_tailscale_ip(server.split("//")[1].split(":")[0]):
        print("Tip: this is a local-network address; the phone must be on the same Wi-Fi. "
              "Install Tailscale on both to connect from anywhere.")
    print("\nOn your iPhone, open Han Xin and scan the QR code in the browser window, or open this link:\n")
    print(link + "\n")
    print(f"QR code page: {page}")
    if not args.no_open and not os.environ.get("HANXIN_NO_OPEN"):
        subprocess.run(["open", str(page)], check=False)
    return 0


# ---------------------------------------------------------------------------
# status / logs / restart / uninstall
# ---------------------------------------------------------------------------

def _uid() -> int:
    return os.getuid()


def agent_running(label: str) -> bool:
    return bool(_run(["launchctl", "print", f"gui/{_uid()}/{label}"]))


def health(cfg: dict) -> bool:
    try:
        port = int(cfg.get("port") or config.DEFAULT_PORT)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
            return json.loads(r.read().decode()).get("ok") is True
    except Exception:
        return False


def cmd_status(args) -> int:
    cfg = config.load()
    ok = health(cfg)
    print(f"hanxin home:  {config.home()}")
    for label in LABELS:
        print(f"{label}: {'loaded' if agent_running(label) else 'not loaded'}")
    print(f"API on 127.0.0.1:{cfg.get('port')}: {'answering' if ok else 'NOT answering'}")
    print(f"Pairing address: {server_address(cfg)}")
    print(f"Push notifications: {'on' if config.push_relay(cfg) else 'off (relay not configured)'}")
    try:
        active = tk.Ledger().active()
        print(f"Background tasks running or waiting: {len(active)}")
    except Exception as e:
        print(f"Task ledger unreadable: {e}")
    return 0 if ok else 1


def cmd_logs(args) -> int:
    path = config.logs_dir() / ("worker.log" if args.worker else "server.log")
    if not path.exists():
        print(f"No log yet: {path}")
        return 1
    argv = ["tail", "-n", "80"] + (["-f"] if args.follow else []) + [str(path)]
    return subprocess.call(argv)


def cmd_restart(args) -> int:
    rc = 0
    for label in LABELS:
        r = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{_uid()}/{label}"], capture_output=True, text=True)
        print(f"{label}: {'restarted' if r.returncode == 0 else 'not loaded (' + r.stderr.strip()[:80] + ')'}")
        rc = rc or r.returncode
    return rc


def cmd_uninstall(args) -> int:
    home = config.home().resolve()
    # Never delete something that is not clearly a hanxin folder.
    looks_like_hanxin = (home / "app" / "hanxin" / "server.py").exists() or (
        home.name == ".hanxin" and (home / "config.json").exists())
    if home in (Path("/"), Path.home().resolve()) or not looks_like_hanxin:
        print(f"{home} does not look like a hanxin folder; not deleting it.", file=sys.stderr)
        return 1
    if not args.yes:
        try:
            with open("/dev/tty") as tty:
                print(f"This stops hanxin and deletes {home} (conversation, tasks, token). Type 'yes' to continue: ",
                      end="", flush=True)
                answer = tty.readline().strip().lower()
        except OSError:
            answer = ""
        if answer not in ("yes", "y"):
            print("Cancelled.")
            return 1
    agents = Path.home() / "Library" / "LaunchAgents"
    for label in LABELS:
        subprocess.run(["launchctl", "bootout", f"gui/{_uid()}/{label}"], capture_output=True)
        try:
            (agents / f"{label}.plist").unlink()
        except FileNotFoundError:
            pass
    # `bootout` only signals the processes; they write a last "stopped" line to their logs as they
    # exit, which would recreate ~/.hanxin/logs after we delete it (seen 2026-12-09). Wait until
    # launchd no longer knows either job (≤10 s), then delete, and once more for a straggler.
    for _ in range(20):
        if all(subprocess.run(["launchctl", "print", f"gui/{_uid()}/{label}"],
                              capture_output=True).returncode != 0 for label in LABELS):
            break
        time.sleep(0.5)
    shutil.rmtree(home, ignore_errors=True)
    time.sleep(0.5)
    shutil.rmtree(home, ignore_errors=True)
    print("hanxin is uninstalled. Remove the server from the Han Xin app's settings too.")
    return 0


# ---------------------------------------------------------------------------
# task (used by the main conversation)
# ---------------------------------------------------------------------------

def cmd_task(args) -> int:
    cfg = config.load()
    ledger = tk.Ledger()
    if args.task_cmd == "dispatch":
        prompt = args.prompt if args.prompt is not None else sys.stdin.read()
        try:
            n = tk.dispatch(ledger, args.title, args.dir, prompt)
        except ValueError as e:
            print(f"Not dispatched: {e}", file=sys.stderr)
            return 1
        print(f"Dispatched #{n}: {args.title}. The worker starts it within ~15 s and reports to the phone.")
    elif args.task_cmd == "list":
        print(tk.format_list(ledger.active(), cfg))
    elif args.task_cmd == "show":
        t = ledger.get(args.number)
        print(json.dumps(t, ensure_ascii=False, indent=2) if t else f"No task #{args.number}")
    elif args.task_cmd == "reply":
        if args.text.strip() in tk.APPROVE_WORDS:
            # Approvals come only from the user, in the app: the model may run this tool.
            print("Approvals can only be given in the Han Xin app.", file=sys.stderr)
            return 1
        print(tk.reply(ledger, args.number, args.text, cfg))
    return 0


def cmd_team(args) -> int:
    cfg = config.load()
    try:
        st = (team.connect(cfg, args.token) if args.action == "connect" else
              team.disconnect(cfg) if args.action == "disconnect" else team.status(cfg))
    except ValueError as e:
        print(f"Not connected: {e}")
        return 1
    print(("Connected to Orbit: " + ", ".join(st["projects"]) if st["connected"] else "Not connected to a team board.")
          + ("\nRestart to apply: hanxin restart" if args.action != "status" else ""))
    return 0


def cmd_handoff(args) -> int:
    """Card drafts for teammates (run by Han Xin inside a turn); the user creates them in the app."""
    import handoff as ho
    h = ho.Handoffs()
    try:
        if args.handoff_cmd == "propose":
            desc = args.description if args.description is not None else sys.stdin.read()
            item = h.propose(args.project, args.title, args.assignee, desc, due=args.due,
                             column=args.column, reason=args.reason or "", batch=args.batch)
            print(f"{ho.MARK.format(id=item['id'])} Draft for {item['assignee']['name']} in "
                  f"{item['projectName']} / {item['columnName']}: {item['title']}. "
                  "Nothing is in Orbit yet; the user creates it from the app.")
        elif args.handoff_cmd == "template":
            print(h.template(args.project) or "(this project has no card template)")
        else:
            for item in h.list():
                print(f"{item['id']} {item['state']:9} {item['projectName']} · {item['assignee']['name']} · {item['title']}")
    except ho.HandoffError as e:
        print(f"Not drafted: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="hanxin", description="Han Xin: drive Claude Code on this Mac from your iPhone.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("pair", help="show the pairing link and QR code")
    p.add_argument("--no-open", action="store_true", help="don't open the QR page in the browser")
    sub.add_parser("status", help="is everything running")
    lg = sub.add_parser("logs", help="show the log")
    lg.add_argument("-f", "--follow", action="store_true")
    lg.add_argument("--worker", action="store_true", help="the worker's log instead of the server's")
    sub.add_parser("restart", help="restart the server and the worker")
    un = sub.add_parser("uninstall", help="stop everything and delete ~/.hanxin")
    un.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    t = sub.add_parser("task", help="background tasks")
    tsub = t.add_subparsers(dest="task_cmd", required=True)
    d = tsub.add_parser("dispatch")
    d.add_argument("--title", required=True)
    d.add_argument("--dir", required=True, help="absolute project folder")
    d.add_argument("--prompt", help="instructions; default: read from stdin")
    tsub.add_parser("list")
    s = tsub.add_parser("show")
    s.add_argument("number", type=int)
    r = tsub.add_parser("reply")
    r.add_argument("number", type=int)
    r.add_argument("text")
    tm = sub.add_parser("team", help="connect a team's Orbit board (optional)")
    tm.add_argument("action", choices=["connect", "disconnect", "status"])
    tm.add_argument("token", nargs="?", default="", help="Orbit personal access token (Orbit → Settings → AI access)")
    ho_p = sub.add_parser("handoff", help="card drafts for teammates (created from the app)")
    hsub = ho_p.add_subparsers(dest="handoff_cmd", required=True)
    pr = hsub.add_parser("propose")
    pr.add_argument("--project", required=True)
    pr.add_argument("--assignee", required=True)
    pr.add_argument("--title", required=True)
    pr.add_argument("--due")
    pr.add_argument("--column")
    pr.add_argument("--reason")
    pr.add_argument("--batch")
    pr.add_argument("--description", help="default: read from stdin")
    tp = hsub.add_parser("template")
    tp.add_argument("--project", required=True)
    hsub.add_parser("list")
    args = ap.parse_args(argv)
    handlers = {"pair": cmd_pair, "status": cmd_status, "logs": cmd_logs, "restart": cmd_restart,
                "uninstall": cmd_uninstall, "task": cmd_task, "team": cmd_team,
                "handoff": cmd_handoff}
    if args.cmd not in handlers:
        ap.print_help()
        return 0
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
