"""Contract test: every JSON shape the Han Xin iPhone app decodes, checked against real
server responses.

The schemas below are transcribed from the app's Swift models (HanXin/Model/Models.swift,
APIClient.swift, Parsing.swift, Shared/TroopsAttributes.swift). Swift's JSONDecoder is
strict: a non-optional field that is missing or null, a string where a number is expected,
or 0/1 where a Bool is expected makes the whole response fail to decode. So:

  "Int"    -> a JSON integer (Python int, not bool)
  "Double" -> any JSON number
  "String" -> a JSON string
  "Bool"   -> true / false
  [S]      -> an array of S
  {…}      -> a nested object
  "?"-suffix (e.g. "Int?") -> may be missing or null

If the app changes a model, change the schema here first, then the server.
"""
import json
import os
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import chat as ch
import notify as nt
import server as sv
import tasks as tk
from conftest import write_session
from test_notify import FakePusher

# --- schemas (field -> type), from the Swift models ----------------------------------

CHAT_MESSAGE = {"ts": "Double", "role": "String", "source": "String", "text": "String"}
TASK_SUMMARY = {"number": "Int", "title": "String", "state": "String", "executor": "String",
                "machine": "String", "dir": "String", "updated": "Double?"}
TASK_DETAIL = {"number": "Int", "title": "String", "state": "String", "executor": "String",
               "machine": "String", "prompt": "String", "result": "String", "todo": "String",
               "pending_approval": "Bool", "history": "String?"}
CHANNEL_INFO = {"mode": "String", "last": "String", "current": "String"}
REPLY_RESULT = {"message": "String"}
OK_RESULT = {"ok": "Bool"}
SERVER_HEALTH = {"ok": "Bool", "host": "String"}
CONTENT_STATE = {"busy": "Int", "waiting": "Int", "headline": "String", "detail": "String", "updatedAt": "Double"}
TROOP = {"session_id": "String", "mine": "Bool?", "topic": "String?", "project": "String?",
         "machine": "String?", "state": "String?", "title": "String?", "last_text": "String?",
         "updated": "Double?", "last_instruction": "String?", "first_instruction": "String?"}
TROOPS_RESPONSE = {"troops": [TROOP], "summary": CONTENT_STATE}
TURN = {"role": "String", "text": "String", "ts": "String"}
TROOP_DETAIL = {**TROOP, "turns": [TURN]}
EVENT_META = {"troop": "String?", "topic": "String?", "task": "Int?", "options": "[String]?",
              "approve": "Bool?", "kind": "String?", "waiting": "Bool?"}
INBOX_EVENT = {"id": "String", "ts": "Double?", "task": "Int?", "text": "String?", "tier": "String?",
               "status": "String?", "meta": EVENT_META, "snippet": "String?"}
CHAT_HIT = {"ts": "Double", "role": "String", "snippet": "String", "text": "String"}
SEARCH_RESULTS = {"chat": [CHAT_HIT], "troops": [TROOP], "events": [INBOX_EVENT]}
UPLOAD_RESULT = {"name": "String", "path": "String"}
ATTACHMENT = {"name": "String", "size": "Int", "kind": "String"}
ATTACHMENT_LIST = {"files": [ATTACHMENT]}
COLLAB_RESPONSE = {"items": [{"kind": "String", "where": "String", "text": "String"}], "problems": ["String"]}
BLOCKED = {"reason": "String", "key": "String"}
SSE_DONE = {"type": "String", "answer": "String", "blocked": "Blocked?", "options": ["String"]}


def check(value, schema, path="$"):
    """Raise AssertionError with the JSON path if `value` would not decode as `schema`."""
    if isinstance(schema, list):
        assert isinstance(value, list), f"{path}: expected array, got {value!r}"
        for i, v in enumerate(value):
            check(v, schema[0], f"{path}[{i}]")
        return
    if isinstance(schema, dict):
        assert isinstance(value, dict), f"{path}: expected object, got {value!r}"
        for key, sub in schema.items():
            optional = isinstance(sub, str) and sub.endswith("?")
            if key not in value or value[key] is None:
                assert optional or (isinstance(sub, dict) and key == "meta"), f"{path}.{key}: required, missing/null"
                continue
            check(value[key], sub[:-1] if optional else sub, f"{path}.{key}")
        return
    if schema == "Blocked":
        return check(value, BLOCKED, path)
    if schema.startswith("["):
        return check(value, [schema[1:-1]], path)
    ok = {"Int": isinstance(value, int) and not isinstance(value, bool),
          "Double": isinstance(value, (int, float)) and not isinstance(value, bool),
          "String": isinstance(value, str),
          "Bool": isinstance(value, bool)}[schema]
    assert ok, f"{path}: expected {schema}, got {value!r}"


def test_checker_catches_what_swift_would_reject():
    with pytest.raises(AssertionError):
        check({"ok": 1}, OK_RESULT)                     # 1 is not a Bool for Swift
    with pytest.raises(AssertionError):
        check({"mode": "app", "current": "app"}, CHANNEL_INFO)    # "last" missing
    with pytest.raises(AssertionError):
        check([{"number": "1"}], [TASK_SUMMARY])
    check({"number": 1, "title": "", "state": "", "executor": "", "machine": "", "dir": "", "updated": None},
          TASK_SUMMARY)


# --- a live server with one of everything -----------------------------------------------

@pytest.fixture
def live(monkeypatch, tmp_path, claude_home):
    cfg = {"language": "en", "quiet_hours": ["00:00", "00:00"]}
    ledger = tk.Ledger()
    chat = ch.Chat(cfg, ledger)
    monkeypatch.setattr(chat, "run_claude", lambda text, **kw: "Done.\n1. Ship\n2. Wait")
    store = nt.EventStore()
    hx = sv.HanXin(cfg, chat=chat, notifier=nt.Notifier(store, FakePusher(), cfg, log=lambda *_: None), ledger=ledger)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), sv.make_handler(hx, "tok"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def call(method, path, body=None):
        req = urllib.request.Request(base + path, method=method, headers={"Authorization": "Bearer tok"},
                                     data=json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode()

    # Fill it: a chat turn, a waiting task with history, an event with meta, an attachment, a window.
    call("POST", "/api/chat", {"text": "hello"})
    n = tk.dispatch(ledger, "Fix login", str(tmp_path), "go")
    ledger.update(n, {"state": tk.WAITING, "approval": tk.PENDING_PREFIX + "Bash:git push"})
    hist = tmp_path / "hx" / "state" / "tasks" / str(n)
    hist.mkdir(parents=True)
    (hist / "history.md").write_text("## run\n")
    hx.notifier.deliver("🙋 #1 Fix login: pick an option\n\nWhich?", "e1", tier="red",
                        actions={"task": n, "options": ["A", "B"], "approve": None})
    hx.notifier.deliver("✅ #1 Fix login: done", "e2")
    call("POST", "/api/attachments", {"task": n, "name": "shot.png", "data": "cG5n"})
    write_session(claude_home, os.getpid(), "abcdef01-0000-0000-0000-000000000000", "/w/proj", "busy",
                  [("user", "hello window"), ("assistant", "working on it")])
    yield call, n
    httpd.shutdown()


def test_every_endpoint_decodes_like_the_app(live):
    call, n = live
    cases = [
        ("GET", "/api/health", None, SERVER_HEALTH),
        ("GET", "/api/chat/history?limit=100", None, [CHAT_MESSAGE]),
        ("GET", "/api/tasks", None, [TASK_SUMMARY]),
        ("GET", f"/api/tasks/{n}", None, TASK_DETAIL),
        ("POST", f"/api/tasks/{n}/reply", {"text": "go on"}, REPLY_RESULT),
        ("GET", "/api/channel", None, CHANNEL_INFO),
        ("POST", "/api/channel", {"mode": "auto"}, CHANNEL_INFO),
        ("POST", "/api/device", {"token": "d", "sandbox": True}, OK_RESULT),
        ("GET", "/api/troops", None, TROOPS_RESPONSE),
        ("GET", "/api/troops/abcdef01-0000-0000-0000-000000000000", None, TROOP_DETAIL),
        ("GET", "/api/events?limit=60", None, [INBOX_EVENT]),
        ("GET", "/api/search?q=login", None, SEARCH_RESULTS),
        ("GET", "/api/search?q=hello", None, SEARCH_RESULTS),
        ("POST", "/api/upload", {"data": "aGk=", "ext": "png"}, UPLOAD_RESULT),
        ("GET", f"/api/attachments/{n}", None, ATTACHMENT_LIST),
        ("GET", "/api/collab", None, COLLAB_RESPONSE),
        ("POST", "/api/activity", {"token": "t", "kind": "start", "sandbox": False}, OK_RESULT),
        ("POST", "/api/chat/clear", {}, OK_RESULT),
        ("POST", "/api/chat/cancel", {}, OK_RESULT),
    ]
    for method, path, body, schema in cases:
        check(json.loads(call(method, path, body)), schema, f"{method} {path}")


def test_chat_async_decodes_as_ok(live):
    call, _ = live
    check(json.loads(call("POST", "/api/chat/async", {"text": "later"})), OK_RESULT)
    time.sleep(0.2)


def test_sse_events_match_the_app_parser(live):
    call, _ = live
    raw = call("POST", "/api/chat", {"text": "options please"})
    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
    assert events[-1]["type"] == "done"
    check(events[-1], SSE_DONE)
    assert events[-1]["options"] == ["Ship", "Wait"]
    for e in events:
        assert e["type"] in ("queued", "text", "tool", "done")


def test_states_are_the_strings_the_app_groups_by():
    # TaskSummary.group in Models.swift switches on exactly these.
    assert tk.STATES == ("排队", "进行中", "等James", "完成", "失败")
    # ChatMessage.isFromJames: role "james"; everything else is Han Xin ("enzo").
    ch.append_chat("james", "x")
    ch.append_chat("enzo", "y")
    assert [m["role"] for m in ch.read_chat()] == ["james", "enzo"]


def test_push_payload_fields_the_app_reads():
    # HanXinApp.swift reads userInfo["task"] as Int, ["troop"] as String, ["chat"] as Bool, and
    # aps.category must be one of the categories it registers.
    p = nt.apns_payload("🙋 #4 t: x\n\nbody", None, {**nt.push_extras(None, {"task": 4, "options": ["a", "b"]}, None), "event": "e"})
    assert isinstance(p["task"], int) and p["aps"]["category"] in ("PICK2", "PICK3", "APPROVE", "REPLY")
    c = nt.apns_payload("💬 hi", None, nt.push_extras(None, None, {"kind": "chat"}))
    assert c["chat"] is True and c["task"] is None
