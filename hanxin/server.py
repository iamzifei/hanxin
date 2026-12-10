#!/usr/bin/env python3
"""hanxin server: the HTTP API the Han Xin iPhone app talks to.

Runs as a launchd agent (dev.jamesai.hanxin.server) on port 8790. Every request except
/api/health needs "Authorization: Bearer <token>" (token in ~/.hanxin/config.json).
Requests from public internet addresses are refused: only this Mac, the local network
and Tailscale (100.64.0.0/10) are served.

API (JSON unless noted)
  GET  /api/health                         {"ok", "host"}  (no token needed)
  GET  /api/chat/history?limit=100         the transcript the app shows
  POST /api/chat {"text","voice","spoken"} text/event-stream: queued / text / tool / done
  POST /api/chat/async {"text"}            202 at once; the answer arrives as a push
  POST /api/chat/cancel                    stop the running turn (its answer becomes "(Stopped.)")
  POST /api/chat/clear                     archive the transcript, next turn starts fresh (409 mid-turn)
  GET  /api/tasks                          recent background tasks
  GET  /api/tasks/<n>                      one task (+ its history)
  POST /api/tasks/<n>/reply {"text"}       follow-up into a task, or "/批准" to approve its blocked action
  GET  /api/troops                         Claude Code windows open on this Mac (read-only) + summary
  GET  /api/troops/<session_id>            one window and its last turns
  GET  /api/troops/<session_id>/page?before=&limit=  the whole conversation, page by page (with tool steps)
  GET  /api/orbit/cards/<id>               one card of the connected team board, in full
  GET  /api/handoffs                       card drafts for teammates and the cards made from them
  POST /api/handoffs/<P3>/confirm|drop     create the Orbit card from a draft (idempotent) / drop it;
                                           confirm takes {"assignee","why"} to switch the person
  POST /api/handoffs/batch/<name>/confirm  every waiting draft of one batch becomes a card
  GET  /api/events?limit=50                notifications, newest first
  POST /api/events {"id","text","tier"}    store / push one notification (local tools)
  GET  /api/search?q=                      chat + windows + notifications
  POST /api/upload {"data": base64, "ext"} a photo / screenshot -> {"name", "path"}
  GET  /api/uploads/<name>                 the stored image
  GET  /api/attachments/<n>                files a task's report named
  GET  /api/attachments/<n>/<name>         one of them
  POST /api/attachments {"task","name","data"}  store one (local tools)
  POST /api/device {"token","sandbox"}     register the phone for push
  POST /api/activity {"token","kind","sandbox"}  Live Activity push tokens
  GET|POST /api/channel                    always the app: {"mode","last","current"} = "app"
  GET  /api/collab                         not part of this server: {"items": [], "problems": []}
  POST /api/tts {"text","voice"}           audio/wav, only with your own OpenAI key; else 404

Must run on the macOS system Python 3.9.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import appapi as aa  # noqa: E402
import chat as ch  # noqa: E402
import handoff as ho  # noqa: E402
import config  # noqa: E402
import notify as nt  # noqa: E402
import presence  # noqa: E402
import tasks as tk  # noqa: E402
import team  # noqa: E402

HEARTBEAT_S = 15          # SSE comment so the phone's connection is not idle-closed
CHANNEL = {"mode": "app", "last": "app", "current": "app"}
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")

log = config.make_logger("server")


def allowed_client(addr: str) -> bool:
    """Only this Mac, private networks (LAN) and Tailscale may talk to the server."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local or (ip.version == 4 and ip in TAILSCALE_NET)


class HanXin:
    """Everything the HTTP handler needs, built once."""

    def __init__(self, cfg: dict, chat: ch.Chat | None = None, notifier: nt.Notifier | None = None,
                 ledger: tk.Ledger | None = None):
        self.cfg = cfg
        self.ledger = ledger or tk.Ledger()
        self.chat = chat or ch.Chat(cfg, self.ledger, log=log)
        self.notifier = notifier or nt.make_notifier(cfg, log=log)
        self.store = self.notifier.store
        self.activity = aa.ActivityPusher(self.store, self.notifier.pusher, log=log, cfg=cfg)
        self.machine = config.this_machine()
        self.handoffs = ho.Handoffs(cfg)          # card drafts → the user's 建卡 → Orbit
        self._troops = (0.0, [])
        self._troops_lock = threading.Lock()

    # --- windows on this Mac -------------------------------------------------
    def troops(self, ttl: float = 10) -> list:
        """Open Claude Code windows, cached briefly (each read touches every transcript tail)."""
        with self._troops_lock:
            at, rows = self._troops
            if time.time() - at > ttl:
                rows = aa.troops(presence.collect(), self.machine)
                self._troops = (time.time(), rows)
            return rows

    def summary(self) -> dict:
        return aa.summary(self.troops(), self.ledger.active(), self.cfg)

    def troop(self, sid: str, turns: int = 8) -> dict | None:
        row = next((r for r in self.troops() if r["session_id"] == sid), None)
        if row is None:                                   # closed: rebuild from its transcript
            t = presence.find_transcript(sid)
            if not t:
                return None
            info = presence.transcript_summary(t)
            row = {"session_id": sid, "mine": False, "topic": info.get("title", ""),
                   "project": t.parent.name, "machine": self.machine, "state": "closed",
                   "title": info.get("title", ""), "last_text": info.get("last_text", ""),
                   "updated": t.stat().st_mtime, "last_instruction": "", "first_instruction": ""}
        return {**row, "turns": presence.read_turns(sid, turns)}

    # --- tasks ------------------------------------------------------------------
    def tasks(self) -> list:
        return [tk.summary(t) for t in self.ledger.recent(30)]

    def task(self, number: int) -> dict | None:
        t = self.ledger.get(number)
        if not t:
            return None
        hist = config.state_dir() / "tasks" / str(number) / "history.md"
        return {**tk.summary(t), "prompt": t.get("prompt") or "", "result": t.get("result") or "",
                "todo": t.get("todo") or "", "pending_approval": (t.get("approval") or "").startswith(tk.PENDING_PREFIX),
                "history": hist.read_text(encoding="utf-8")[-20000:] if hist.exists() else None}

    # --- answers by push ---------------------------------------------------------
    def push_answer(self, answer: str) -> None:
        lead = "💬 " + config.t(self.cfg, "Han Xin", "韩信")
        gist = nt.first_sentence(answer) or config.t(self.cfg, "replied", "回复了")
        self.notifier.deliver(nt.headline(lead, gist, self.cfg) + "\n\n" + answer[:300],
                              tier="reply", meta={"kind": "chat"})

    def chat_async(self, text: str) -> None:
        """A reply typed on the lock screen: run the turn in the background, answer by push."""
        def run() -> None:
            try:
                answer = self.chat.respond(text, source="app")["answer"]
            except Exception as e:
                log(f"async turn error: {e!r}")
                answer = config.t(self.cfg, "That one failed; details are in the server log.", "这条处理时出错了，我记在日志里了。")
            self.push_answer(answer)
        threading.Thread(target=run, daemon=True).start()

    def refresh_activity(self) -> None:
        try:
            self.activity.refresh(self.summary())
        except Exception as e:
            log(f"live activity refresh failed: {e!r}")


def make_handler(hx: HanXin, token: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # --- plumbing ------------------------------------------------------
        def log_message(self, fmt, *args) -> None:   # keep launchd logs quiet
            pass

        def _json(self, code: int, data) -> None:
            body = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(code)
            if code >= 400:
                # The request body may not have been read: don't reuse this connection.
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _bytes(self, data: bytes, ctype: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > 24 * 1024 * 1024:       # a 15 MB file in base64 fits
                self.close_connection = True
                return {}
            try:
                data = json.loads(self.rfile.read(n).decode())
            except (ValueError, UnicodeDecodeError):
                return {}
            return data if isinstance(data, dict) else {}

        def _gate(self, need_token: bool = True) -> bool:
            """Refuse public addresses always, and missing / wrong tokens where needed."""
            if not allowed_client(self.client_address[0]):
                self._json(403, {"error": "only this Mac, its local network and Tailscale may connect"})
                return False
            if not need_token:
                return True
            got = self.headers.get("Authorization", "")
            got = got[len("Bearer "):].strip() if got.startswith("Bearer ") else ""
            if got and hmac.compare_digest(got.encode(), token.encode()):
                return True
            self._json(401, {"error": "unauthorized"})
            return False

        @staticmethod
        def _int(q: dict, name: str, default: int) -> int:
            try:
                return max(1, min(1000, int(q.get(name, [str(default)])[0])))
            except ValueError:
                return default

        # --- routes --------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path == "/api/health":
                if self._gate(need_token=False):
                    self._json(200, {"ok": True, "host": os.uname().nodename})
                return
            if not self._gate():
                return
            if url.path == "/api/team":
                return self._json(200, team.status(hx.cfg))
            if url.path == "/api/chat/history":
                return self._json(200, ch.read_chat(self._int(q, "limit", 100)))
            if url.path == "/api/tasks":
                return self._json(200, hx.tasks())
            m = re.fullmatch(r"/api/tasks/(\d+)", url.path)
            if m:
                t = hx.task(int(m[1]))
                return self._json(200, t) if t else self._json(404, {"error": "no such task"})
            if url.path == "/api/events":
                return self._json(200, hx.store.recent(self._int(q, "limit", 50)))
            if url.path == "/api/channel":
                return self._json(200, CHANNEL)
            if url.path == "/api/handoffs":
                # Apps before build 2026-12-10 took ANY answer here to mean "James's full
                # server" and then hid the Team board settings. Only apps that say they
                # know the difference (?client=2) get the drafts; older ones see 404 as before.
                if parse_qs(url.query).get("client") != ["2"]:
                    return self._json(404, {"error": "not found"})
                return self._json(200, hx.handoffs.list())
            if url.path == "/api/collab":
                return self._json(200, {"items": [], "problems": []})
            if url.path == "/api/troops":
                rows = hx.troops()
                return self._json(200, {"troops": rows, "summary": aa.summary(rows, hx.ledger.active(), hx.cfg)})
            m = re.fullmatch(r"/api/troops/([0-9a-f-]{8,64})/page", url.path)
            if m:
                t = presence.find_transcript(m[1])
                if not t:
                    return self._json(404, {"error": "no such conversation"})
                before = q.get("before", [""])[0]
                limit = max(5, min(100, self._int(q, "limit", 30)))
                return self._json(200, presence.read_page(t, int(before) if before.isdigit() else None, limit))
            m = re.fullmatch(r"/api/orbit/cards/([A-Za-z0-9]{1,12}-\d{1,6})", url.path)
            if m:
                try:
                    return self._json(200, team.card_detail(hx.cfg, m[1]))
                except (ValueError, OSError) as e:
                    return self._json(404 if "not connected" in str(e) else 502, {"error": str(e)[:200]})
            m = re.fullmatch(r"/api/troops/([0-9a-f-]{8,64})", url.path)
            if m:
                row = hx.troop(m[1], self._int(q, "turns", 8))
                return self._json(200, row) if row else self._json(404, {"error": "no such conversation"})
            m = re.fullmatch(r"/api/uploads/([\w.]+)", url.path)
            if m:
                f = aa.upload_file(m[1])
                if not f:
                    return self._json(404, {"error": "no such image"})
                return self._bytes(f.read_bytes(), aa.UPLOAD_TYPES[f.suffix[1:]])
            m = re.fullmatch(r"/api/attachments/(\d+)", url.path)
            if m:
                return self._json(200, {"files": aa.list_attachments(int(m[1]))})
            m = re.fullmatch(r"/api/attachments/(\d+)/(.+)", url.path)
            if m:
                f = aa.attachment_file(int(m[1]), unquote(m[2]))
                if not f:
                    return self._json(404, {"error": "no such file"})
                return self._bytes(f.read_bytes(), aa.ATTACH_TYPES[f.suffix[1:].lower()])
            if url.path == "/api/search":
                rows = hx.troops()
                return self._json(200, aa.search(q.get("q", [""])[0], ch.read_all_chat(), rows, hx.store.recent(500)))
            self._json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            if not self._gate():
                return
            body = self._body()
            try:
                if url.path == "/api/chat":
                    return self._chat(str(body.get("text") or "").strip(), voice=bool(body.get("voice")),
                                      spoken=bool(body.get("spoken")))
                if url.path == "/api/chat/cancel":
                    return self._json(200, {"ok": True, "stopped": hx.chat.cancel_turn()})
                if url.path == "/api/chat/clear":
                    ok, info = hx.chat.clear_chat()
                    return self._json(200, {"ok": True, "archived": info}) if ok else self._json(409, {"error": info})
                if url.path == "/api/chat/async":
                    text = (body.get("text") or "").strip()
                    if not text:
                        return self._json(400, {"error": "text required"})
                    # Lock-screen replies arrive without unlocking the phone: they must never
                    # approve a blocked action (only the APPROVE button, which needs Face ID,
                    # or the open app may).
                    if any(tok.lstrip("#＃0123456789") in tk.APPROVE_WORDS or tok in tk.APPROVE_WORDS
                           for tok in text.split()):
                        return self._json(400, {"error": config.t(hx.cfg, "Approve in the app, or with the Approve button on the notification.",
                                                                  "批准要在 App 里点，或点通知上的「批准」")})
                    hx.chat_async(text)
                    return self._json(202, {"ok": True})
                if url.path == "/api/team":
                    # Connect the team's Orbit board (token checked against Orbit first);
                    # {"token": ""} disconnects.
                    tok = str(body.get("token") or "").strip()
                    if not tok:
                        return self._json(200, team.disconnect(hx.cfg))
                    try:
                        return self._json(200, team.connect(hx.cfg, tok, str(body.get("url") or team.DEFAULT_ORBIT)))
                    except ValueError as e:
                        return self._json(422, {"error": str(e)[:200]})
                m = re.fullmatch(r"/api/handoffs/batch/([^/]{1,80})/confirm", url.path)
                if m:
                    try:
                        return self._json(200, hx.handoffs.confirm_batch(unquote(m[1])))
                    except ho.HandoffError as e:
                        return self._json(422, {"error": str(e)})
                    except Exception as e:                # Orbit down: the drafts stay, try again later
                        log(f"handoff batch failed: {e!r}")
                        return self._json(502, {"error": "Orbit 没接上，草稿还在，过一会儿再点"})
                m = re.fullmatch(r"/api/handoffs/(P\d+)/(confirm|drop)", url.path)
                if m:
                    try:
                        item = (hx.handoffs.confirm(m[1], body.get("assignee") or None, str(body.get("why") or ""))
                                if m[2] == "confirm" else hx.handoffs.drop(m[1]))
                        return self._json(200, item)
                    except ho.HandoffError as e:
                        return self._json(422, {"error": str(e)})
                    except Exception as e:
                        log(f"handoff {m[1]} {m[2]} failed: {e!r}")
                        return self._json(502, {"error": "Orbit 没接上，草稿还在，过一会儿再点"})
                if url.path == "/api/upload":
                    f = aa.save_upload(body.get("data") or "", body.get("ext") or "")
                    return self._json(200, {"name": f.name, "path": str(f)})
                if url.path == "/api/tts":
                    key = (hx.cfg.get("openai_api_key") or "").strip()
                    if not key:
                        return self._json(404, {"error": "no cloud voice configured"})
                    persona = body.get("voice") if body.get("voice") in aa.VOICES else "male"
                    try:
                        wav = aa.tts_wav(body.get("text") or "", persona, aa.openai_synth(key))
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                    except Exception as e:            # network, quota: the app falls back to the phone's voice
                        return self._json(502, {"error": f"cloud voice failed: {str(e)[:120]}"})
                    return self._bytes(wav, "audio/wav")
                if url.path == "/api/attachments":
                    try:
                        task = int(body.get("task"))
                    except (TypeError, ValueError):
                        return self._json(400, {"error": "task required"})
                    f = aa.save_attachment(task, body.get("name") or "", body.get("data") or "")
                    return self._json(200, {"name": f.name})
                if url.path == "/api/activity":
                    if not body.get("token"):
                        return self._json(400, {"error": "token required"})
                    hx.activity.add(body["token"], body.get("kind", ""), bool(body.get("sandbox")))
                    threading.Thread(target=hx.refresh_activity, daemon=True).start()
                    return self._json(200, {"ok": True})
                m = re.fullmatch(r"/api/tasks/(\d+)/reply", url.path)
                if m:
                    return self._json(200, {"message": tk.reply(hx.ledger, int(m[1]), body.get("text") or "continue", hx.cfg)})
                if url.path == "/api/events":
                    if not isinstance(body.get("text"), str) or not body["text"].strip():
                        return self._json(400, {"error": "text required"})
                    actions = body.get("actions") if isinstance(body.get("actions"), dict) else None
                    event_id = body.get("id") if isinstance(body.get("id"), str) else None
                    tier = body.get("tier") if isinstance(body.get("tier"), str) else None
                    used = hx.notifier.deliver(body["text"], event_id, tier=tier, actions=actions)
                    return self._json(200, {"channel": used})
                if url.path == "/api/device":
                    if not body.get("token"):
                        return self._json(400, {"error": "token required"})
                    hx.store.add_device(str(body["token"]), bool(body.get("sandbox")))
                    return self._json(200, {"ok": True})
                if url.path == "/api/channel":
                    return self._json(200, CHANNEL)      # there is only one channel: the app
            except (ValueError, TypeError, AttributeError) as e:     # malformed input
                return self._json(400, {"error": str(e)[:200]})
            self._json(404, {"error": "not found"})

        # --- streaming chat ------------------------------------------------
        def _chat(self, text: str, voice: bool = False, spoken: bool = False) -> None:
            if not text:
                return self._json(400, {"error": "text required"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")      # one turn per connection
            self.end_headers()
            self.close_connection = True
            wlock, gone, done = threading.Lock(), threading.Event(), threading.Event()

            def emit(data) -> None:
                if gone.is_set():
                    return
                chunk = (": ping\n\n" if data is None
                         else "data: " + json.dumps(data, ensure_ascii=False) + "\n\n")
                with wlock:
                    try:
                        self.wfile.write(chunk.encode())
                        self.wfile.flush()
                    except OSError:                       # the app was closed mid-turn
                        gone.set()

            def heartbeat() -> None:
                while not done.wait(HEARTBEAT_S):
                    emit(None)
            threading.Thread(target=heartbeat, daemon=True).start()
            if hx.chat.turn_lock.locked():
                emit({"type": "queued"})
            try:
                result = hx.chat.respond(text, source="app", on_event=emit, voice=voice, spoken=spoken)
            except Exception as e:                        # report, never hang the phone
                log(f"app turn error: {e!r}")
                result = {"answer": config.t(hx.cfg, "That one failed; details are in the server log.",
                                             "这条处理时出错了，我记在日志里了。"), "blocked": None, "options": []}
            done.set()
            emit({"type": "done", **result})
            if gone.is_set():
                hx.push_answer(result["answer"])          # the app was closed: say it is ready
    return Handler


def main() -> int:
    cfg = config.load()
    if not cfg.get("token"):
        print(f"{config.config_path()} has no token; run the installer again.", file=sys.stderr)
        return 2
    hx = HanXin(cfg)
    port = int(os.environ.get("HANXIN_PORT") or cfg.get("port") or config.DEFAULT_PORT)
    httpd = ThreadingHTTPServer((cfg.get("bind") or "0.0.0.0", port), make_handler(hx, cfg["token"]))
    httpd.daemon_threads = True

    def stop(*_: object) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def housekeeping() -> None:
        """Once a minute: send what quiet hours held back; keep the Live Activity current."""
        while True:
            time.sleep(60)
            try:
                hx.notifier.flush()
            except Exception as e:
                log(f"flush failed: {e!r}")
            hx.refresh_activity()
            try:                                  # cards handed to teammates that got done
                hx.handoffs.poll(lambda text, eid: hx.notifier.deliver(text, eid, tier="info", meta={"kind": "handoff"}))
            except Exception as e:
                log(f"handoff watch failed: {e!r}")
    threading.Thread(target=housekeeping, daemon=True).start()
    log(f"server up pid={os.getpid()} port={port} workdir={config.workdir(cfg)}")
    httpd.serve_forever()
    log("server stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
