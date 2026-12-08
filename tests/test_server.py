"""The HTTP API end to end, plus the app-data helpers behind it."""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import appapi as aa
import chat as ch
import config
import notify as nt
import server as sv
import tasks as tk
from conftest import write_session
from test_notify import FakePusher


@pytest.fixture
def api(monkeypatch):
    cfg = {"language": "en", "quiet_hours": ["00:00", "00:00"]}
    ledger = tk.Ledger()
    store = nt.EventStore()
    pusher = FakePusher()
    chat = ch.Chat(cfg, ledger)

    def fake_run(text, mode="bypassPermissions", approved_key=None, on_event=None, context=""):
        if on_event:
            on_event({"type": "tool", "name": "Read"})
            on_event({"type": "text", "text": "Fine"})
        return "Fine."
    monkeypatch.setattr(chat, "run_claude", fake_run)
    hx = sv.HanXin(cfg, chat=chat, notifier=nt.Notifier(store, pusher, cfg, log=lambda *_: None), ledger=ledger)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), sv.make_handler(hx, "secret"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(method, path, body=None, token="secret", raw=False):
        req = urllib.request.Request(base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read()
                return r.status, (data if raw else data.decode(errors="replace"))
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()
    yield call, hx, pusher
    httpd.shutdown()


def js(resp):
    return json.loads(resp[1])


def test_allowed_client_addresses():
    for ok in ("127.0.0.1", "192.168.1.20", "10.0.0.5", "172.20.1.1", "100.101.102.103", "::1",
               "fd7a:115c:a1e0::1", "169.254.3.4", "::ffff:192.168.1.2"):
        assert sv.allowed_client(ok), ok
    for bad in ("8.8.8.8", "1.2.3.4", "2001:4860::8888", "100.128.0.1", "nonsense"):
        assert not sv.allowed_client(bad), bad


def test_auth_and_health(api):
    call, _, _ = api
    code, body = call("GET", "/api/health", token=None)
    assert code == 200 and json.loads(body)["ok"] is True and json.loads(body)["host"]
    assert call("GET", "/api/tasks", token=None)[0] == 401
    assert call("GET", "/api/tasks", token="wrong")[0] == 401
    assert call("POST", "/api/chat", {"text": "x"}, token="wrong")[0] == 401
    assert call("GET", "/api/nope")[0] == 404


def test_chat_streams_and_records(api):
    call, hx, _ = api
    code, raw = call("POST", "/api/chat", {"text": "you there?"})
    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
    assert code == 200 and [e["type"] for e in events] == ["tool", "text", "done"]
    assert events[-1] == {"type": "done", "answer": "Fine.", "blocked": None, "options": []}
    history = js(call("GET", "/api/chat/history?limit=10"))
    assert [(m["role"], m["source"]) for m in history] == [("james", "app"), ("enzo", "app")]
    assert call("POST", "/api/chat", {"text": "  "})[0] == 400


def test_chat_async_answers_by_push_and_refuses_approvals(api):
    call, hx, pusher = api
    hx.store.add_device("dev", True)
    assert call("POST", "/api/chat/async", {"text": "#3 批准"})[0] == 400
    assert call("POST", "/api/chat/async", {"text": "/approve"})[0] == 400
    code, body = call("POST", "/api/chat/async", {"text": "status?"})
    assert code == 202 and json.loads(body) == {"ok": True}
    for _ in range(50):
        if pusher.sent:
            break
        time.sleep(0.05)
    p = pusher.sent[0]["payload"]
    assert p["aps"]["category"] == "REPLY" and p["chat"] is True and p["aps"]["alert"]["title"].startswith("💬")


def test_chat_clear(api):
    call, hx, _ = api
    call("POST", "/api/chat", {"text": "hi"})
    code, body = call("POST", "/api/chat/clear", {})
    assert code == 200 and json.loads(body)["ok"] is True and js(call("GET", "/api/chat/history")) == []
    hx.chat.turn_lock.acquire()
    try:
        assert call("POST", "/api/chat/clear", {})[0] == 409
    finally:
        hx.chat.turn_lock.release()


def test_tasks_routes(api, tmp_path):
    call, hx, _ = api
    assert js(call("GET", "/api/tasks")) == []
    n = tk.dispatch(hx.ledger, "Fix it", str(tmp_path), "go")
    hx.ledger.update(n, {"state": tk.WAITING, "approval": tk.PENDING_PREFIX + "Bash:git push"})
    row = js(call("GET", "/api/tasks"))[0]
    assert row["number"] == n and row["state"] == "等James" and row["dir"] == str(tmp_path)
    detail = js(call("GET", f"/api/tasks/{n}"))
    assert detail["prompt"] == "go" and detail["pending_approval"] is True and detail["history"] is None
    assert call("GET", "/api/tasks/99")[0] == 404
    msg = js(call("POST", f"/api/tasks/{n}/reply", {"text": "/批准"}))["message"]
    assert "back on it" in msg and hx.ledger.get(n)["approval"] == "Bash:git push"


def test_events_device_channel_collab_tts(api):
    call, hx, pusher = api
    assert call("POST", "/api/device", {"token": "abc", "sandbox": True})[0] == 200
    assert hx.store.devices() == [("abc", True)]
    ev = {"id": "a1", "text": "🙋 #1 t: needs your answer", "tier": "red"}
    assert js(call("POST", "/api/events", ev))["channel"] == "app"
    assert js(call("POST", "/api/events", ev))["channel"] == "duplicate"
    assert js(call("GET", "/api/events?limit=5"))[0]["id"] == "a1"
    assert js(call("GET", "/api/channel")) == {"mode": "app", "last": "app", "current": "app"}
    assert js(call("POST", "/api/channel", {"mode": "other"}))["current"] == "app"
    assert js(call("GET", "/api/collab")) == {"items": [], "problems": []}
    assert call("POST", "/api/tts", {"text": "hi", "voice": "male"})[0] == 404     # no key: phone voice


def test_tts_with_own_key(api, monkeypatch):
    call, hx, _ = api
    hx.cfg["openai_api_key"] = "sk-test"
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b"\x01\x00" * 100)
    monkeypatch.setattr(aa, "openai_synth", lambda key: (lambda text, persona: buf.getvalue() + b"JUNKTAIL"))
    code, data = call("POST", "/api/tts", {"text": "hello", "voice": "female"}, raw=True)
    assert code == 200 and data[:4] == b"RIFF" and b"JUNKTAIL" not in data
    assert call("POST", "/api/tts", {"text": "", "voice": "male"})[0] == 400


def test_upload_and_attachments(api):
    call, hx, _ = api
    up = js(call("POST", "/api/upload", {"data": base64.b64encode(b"jpegdata").decode(), "ext": "jpeg"}))
    assert up["name"].endswith(".jpg") and os.path.exists(up["path"])
    code, data = call("GET", f"/api/uploads/{up['name']}", raw=True)
    assert code == 200 and data == b"jpegdata"
    assert call("GET", "/api/uploads/..%2Fconfig.json")[0] == 404
    assert call("POST", "/api/upload", {"data": "!!", "ext": "jpg"})[0] == 400
    assert call("POST", "/api/upload", {"data": "aGk=", "ext": "exe"})[0] == 400
    assert js(call("POST", "/api/attachments", {"task": 4, "name": "r.md", "data": base64.b64encode(b"# hi").decode()}))["name"] == "r.md"
    assert js(call("GET", "/api/attachments/4")) == {"files": [{"name": "r.md", "size": 4, "kind": "file"}]}
    assert call("GET", "/api/attachments/4/r.md", raw=True)[1] == b"# hi"
    assert call("GET", "/api/attachments/4/..%2F..%2Fconfig.json")[0] == 404
    assert call("POST", "/api/attachments", {"task": 4, "name": ".env", "data": "aGk="})[0] == 400


def test_troops_search_and_detail(api, claude_home, tmp_path):
    call, hx, _ = api
    sid = "0f0e0d0c-1111-2222-3333-444455556666"
    write_session(claude_home, os.getpid(), sid, "/home/someone/proj", "idle",
                  [("user", "fix the parser"), ("assistant", "Fixed. Should I also add tests?")])
    (claude_home / "sessions" / "999999.json").write_text(json.dumps(
        {"pid": 999999, "sessionId": "dead", "kind": "interactive"}))           # not running: left out
    data = js(call("GET", "/api/troops"))
    assert [t["session_id"] for t in data["troops"]] == [sid]
    t = data["troops"][0]
    assert t["mine"] is False and t["state"] == "waiting" and t["project"] == "proj" and t["title"] == "fix the parser"
    assert data["summary"]["busy"] == 0 and data["summary"]["headline"] == "都办完了"
    detail = js(call("GET", f"/api/troops/{sid}"))
    assert detail["session_id"] == sid and [x["role"] for x in detail["turns"]] == ["user", "assistant"]
    assert call("GET", "/api/troops/ffffffff-0000")[0] == 404
    call("POST", "/api/chat", {"text": "about the parser"})
    found = js(call("GET", "/api/search?q=parser"))
    assert found["chat"][0]["role"] == "james" and found["troops"][0]["session_id"] == sid
    assert js(call("GET", "/api/search?q=")) == {"chat": [], "troops": [], "events": []}


def test_summary_counts_background_tasks(tmp_path):
    rows = [{"mine": False, "state": "busy", "topic": "x", "last_text": ""}]
    tasks = [{"number": 2, "title": "Ship", "state": tk.RUNNING}, {"number": 3, "title": "Ask", "state": tk.WAITING}]
    s = aa.summary(rows, tasks, {}, now=100)
    # "等你：" / "在办：" / "都办完了" are protocol values the app translates itself.
    assert s == {"busy": 1, "waiting": 1, "headline": "等你：#3 Ask", "detail": "", "updatedAt": 100.0}
    assert aa.summary([], [], {"language": "en"})["headline"] == "都办完了"
    assert aa.summary([], [{"number": 2, "title": "Ship", "state": tk.RUNNING}], {})["headline"] == "在办：#2 Ship"
    assert aa.readable_headline("等你：#3 Ask", {"language": "en"}) == "Waiting: #3 Ask"
    assert aa.readable_headline("都办完了", {"language": "zh-Hant"}) == "都辦完了"


def test_activity_tokens_and_live_activity_pushes(api):
    call, hx, pusher = api
    assert call("POST", "/api/activity", {"token": "st", "kind": "start", "sandbox": True})[0] == 200
    assert call("POST", "/api/activity", {"token": "x", "kind": "weird"})[0] == 400
    act = aa.ActivityPusher(hx.store, pusher, log=lambda *_: None)
    busy = {"busy": 1, "waiting": 0, "headline": "Working: #1", "detail": "", "updatedAt": 1.0}
    assert act.refresh(busy, now=1000) == "start"
    assert pusher.sent[-1]["push_type"] == "liveactivity" and pusher.sent[-1]["payload"]["aps"]["event"] == "start"
    act.add("up", "update", True)
    assert act.refresh(busy, now=1001) == "unchanged"          # the start already showed this
    waiting = {**busy, "waiting": 1}
    assert act.refresh(waiting, now=1002) == "update" and pusher.sent[-1]["payload"]["aps"]["event"] == "update"
    done = {**busy, "busy": 0, "headline": "All done"}
    assert act.refresh(done, now=1003) == "end" and act.tokens("update") == []


def test_malformed_bodies_get_400_not_a_dead_connection(api):
    call, hx, _ = api
    assert call("POST", "/api/events", {"text": 5})[0] == 400
    assert call("POST", "/api/events", {"text": "ok", "actions": "nope", "id": 3})[0] == 200
    assert call("POST", "/api/tasks/1/reply", {"text": ["x"]})[0] in (200, 400)
    assert call("POST", "/api/chat/async", {"text": 7})[0] in (202, 400)
