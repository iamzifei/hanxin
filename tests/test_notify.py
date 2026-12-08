"""Notifications: once per id, push through the relay, quiet hours, payload shape."""
import json
import time
import urllib.error
from datetime import datetime

import pytest

import notify as nt


class FakePusher:
    configured = True

    def __init__(self, status=200):
        self.status, self.sent = status, []

    def send(self, device, sandbox, payload, collapse_id="", push_type="alert", priority=None):
        self.sent.append({"device": device, "sandbox": sandbox, "payload": payload, "push_type": push_type})
        return self.status


@pytest.fixture
def notifier():
    store = nt.EventStore()
    pusher = FakePusher()
    n = nt.Notifier(store, pusher, {"quiet_hours": ["00:00", "00:00"]}, log=lambda *_: None)   # never quiet
    return n, pusher, store


def test_same_event_is_delivered_once_and_kept_for_the_inbox(notifier):
    n, pusher, store = notifier
    store.add_device("dev1", True)
    assert n.deliver("✅ #3 done", "task3-1") == "app"
    assert n.deliver("✅ #3 done", "task3-1") == "duplicate"
    assert len(pusher.sent) == 1
    ev = store.recent()[0]
    assert ev["task"] == 3 and ev["status"] == "sent" and ev["channel"] == "app" and ev["meta"] == {}


def test_without_phone_or_relay_the_event_is_only_stored(notifier):
    n, pusher, store = notifier
    assert n.deliver("x", "e1") == "stored" and pusher.sent == []
    store.add_device("dev1", False)
    n.pusher = nt.RelayPusher("")
    assert n.deliver("y", "e2") == "stored"
    assert [e["id"] for e in store.recent()] == ["e2", "e1"]


def test_gone_device_is_forgotten(notifier):
    n, pusher, store = notifier
    store.add_device("gone", False)
    pusher.status = 410
    assert n.deliver("x", "e1") == "stored" and store.devices() == []


def test_actions_become_buttons_and_meta(notifier):
    n, pusher, store = notifier
    store.add_device("dev", True)
    n.deliver("🙋 #5 Pick: pick an option\n\nWhich?", "e5", tier="red",
              actions={"task": 5, "options": ["Keep", "Drop"], "approve": None})
    p = pusher.sent[0]["payload"]
    assert p["aps"]["category"] == "PICK2" and p["task"] == 5 and p["aps"]["thread-id"] == "task-5"
    assert p["aps"]["alert"]["title"].startswith("🙋 #5") and "1. Keep" in p["aps"]["alert"]["body"]
    assert store.recent()[0]["meta"] == {"task": 5, "options": ["Keep", "Drop"], "approve": False}


def test_push_extras_categories():
    assert nt.push_extras(None, {"task": 1, "options": [], "approve": {"r": 1}}, None)["category"] == "APPROVE"
    assert nt.push_extras(None, {"task": 1, "options": ["a", "b", "c", "d"]}, None)["category"] == "PICK3"
    assert nt.push_extras(None, {"task": 1, "options": []}, None)["category"] == "REPLY"
    assert nt.push_extras(None, None, {"kind": "chat"}) == {"chat": True, "category": "REPLY"}
    assert nt.push_extras(7, None, None) == {"task": 7}
    assert nt.push_extras(None, None, {"troop": "abc", "topic": "t", "waiting": True})["category"] == "REPLY"


def test_quiet_hours_hold_then_one_summary():
    store = nt.EventStore()
    store.add_device("dev", True)
    pusher = FakePusher()
    n = nt.Notifier(store, pusher, {"quiet_hours": ["22:00", "08:30"]}, log=lambda *_: None)
    night = datetime(2026, 12, 9, 23, 30).timestamp()
    morning = datetime(2026, 12, 10, 9, 0).timestamp()
    assert n.deliver("✅ #1 a: done", "e1", now=night) == "queued"
    assert n.deliver("🙋 #2 b: needs your answer", "e2", tier="yellow", now=night) == "queued"
    assert n.deliver("🔴 #3 c: approve an action?", "e3", tier="red", now=night) == "app"     # urgent goes now
    assert n.deliver("💬 Han Xin: hi", "e4", tier="reply", now=night) == "app"
    assert n.flush(now=night) == "not-due" and len(pusher.sent) == 2
    assert n.flush(now=morning) == "sent" and len(pusher.sent) == 3
    digest = pusher.sent[-1]["payload"]["aps"]["alert"]
    assert "1 waiting for you, 1 done" in digest["title"] and "#2 b" in digest["body"]
    assert n.flush(now=morning + 60) == "nothing"
    assert {e["id"]: e["status"] for e in store.recent()}["e1"] == "sent"


def test_quiet_hours_window_math():
    q = nt.QuietHours(("22:00", "08:30"))
    assert q.is_quiet(datetime(2026, 1, 1, 23, 0).timestamp()) and q.is_quiet(datetime(2026, 1, 1, 7, 0).timestamp())
    assert not q.is_quiet(datetime(2026, 1, 1, 12, 0).timestamp())
    assert not nt.QuietHours(("bad",)).is_quiet(datetime(2026, 1, 1, 12, 0).timestamp())
    day = nt.QuietHours(("13:00", "14:00"))
    assert day.is_quiet(datetime(2026, 1, 1, 13, 30).timestamp())


def test_relay_pusher_sends_the_contract_body():
    seen = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout):
        seen["url"], seen["body"] = req.full_url, json.loads(req.data.decode())
        seen["ua"] = req.get_header("User-agent")
        return Resp()
    p = nt.RelayPusher("https://relay.example/", opener=opener)
    assert p.send("abc", True, {"aps": {}}, "ev-1") == 200
    assert seen["url"] == "https://relay.example/v1/push"
    assert seen["ua"] == "hanxin-server"          # Cloudflare blocks Python's default UA (403 / 1010)
    assert seen["body"] == {"device_token": "abc", "sandbox": True, "payload": {"aps": {}}, "collapse_id": "ev-1"}
    p.send("abc", False, {"aps": {}}, "x" * 100, push_type="liveactivity", priority=10)
    assert seen["body"]["push_type"] == "liveactivity" and seen["body"]["priority"] == 10
    assert len(seen["body"]["collapse_id"]) == 64

    def gone(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, None)
    assert nt.RelayPusher("https://r", opener=gone).send("a", False, {}) == 410

    def down(req, timeout):
        raise urllib.error.URLError("down")
    assert nt.RelayPusher("https://r", opener=down).send("a", False, {}) == 0


def test_relay_override():
    import config
    assert config.push_relay({"push_relay": "https://relay.example/"}) == "https://relay.example"


def test_text_helpers():
    assert nt.task_of("✅ #12 done") == 12 and nt.task_of("hello") is None
    assert nt.first_sentence("**Done.** Then more.") == "Done."
    assert nt.first_sentence("修好了。还有别的") == "修好了。"
    assert len(nt.headline("✅ #1 " + "x" * 80, "y" * 80)) <= nt.TITLE_MAX + 50
    assert nt.tier_of("🙋 #1 x") == "red" and nt.tier_of("【求助·🟡】") == "yellow"
    assert nt.tier_of("💬 hi") == "reply" and nt.tier_of("✅ #1") == "info"


@pytest.mark.parametrize("text,asks", [
    ("Should I push?", True), ("Which one?\n1. A\n2. B", True), ("要继续吗？1. 继续 2. 停下", True),
    ("Done: 1. added cap 2. tests", False), ("Upgraded 1.2 to 2.0.", False), ("", False),
])
def test_asks_user(text, asks):
    assert nt.asks_user(text) is asks


def test_relay_bad_token_counts_as_gone_and_429_remembers_retry_after():
    import io

    def answer(status, body, headers=None):
        def opener(req, timeout):
            raise urllib.error.HTTPError(req.full_url, status, "x", headers or {}, io.BytesIO(json.dumps(body).encode()))
        return opener
    assert nt.RelayPusher("https://r", opener=answer(400, {"source": "apns", "status": 400, "reason": "BadDeviceToken"})).send("a", False, {}) == 410
    assert nt.RelayPusher("https://r", opener=answer(400, {"error": "payload must be an object"})).send("a", False, {}) == 400
    p = nt.RelayPusher("https://r", opener=answer(429, {"error": "rate limited"}, {"Retry-After": "120"}))
    assert p.send("a", False, {}) == 429 and p.retry_after == 120


def test_transient_failure_is_retried_once_later():
    store = nt.EventStore()
    store.add_device("dev", True)
    pusher = FakePusher(status=503)
    pusher.retry_after = 1
    n = nt.Notifier(store, pusher, {"quiet_hours": ["00:00", "00:00"]}, log=lambda *_: None)
    assert n.deliver("✅ #1 x", "e1") == "stored"
    assert len(n.retry_timers) == 1
    timer = n.retry_timers[0]
    timer.cancel()
    pusher.status = 200
    timer.function(*timer.args)                    # run the retry now instead of waiting
    assert len(pusher.sent) == 2 and store.recent()[0]["channel"] == "app"
    pusher.status = 503
    n.deliver("✅ #2 y", "e2")
    n.retry_timers[-1].cancel()
    n.retry_timers[-1].function(*n.retry_timers[-1].args)
    assert len(n.retry_timers) == 1                 # the retry itself never schedules another


def test_rejected_push_is_not_retried():
    store = nt.EventStore()
    store.add_device("dev", True)
    n = nt.Notifier(store, FakePusher(status=413), {"quiet_hours": ["00:00", "00:00"]}, log=lambda *_: None)
    n.deliver("x", "e1")
    assert n.retry_timers == []


def test_default_relay_is_the_live_one():
    import config
    assert config.push_relay({}) == "https://hanxin-push.agent-otp-api.workers.dev"
    assert config.push_relay({"push_relay": "https://hanxin-push.REPLACE.workers.dev"}) == ""


def test_headline_separator_follows_language():
    assert nt.headline("✅ #1 a", "done", {"language": "en"}) == "✅ #1 a: done"
    assert nt.headline("✅ #1 a", "好了", {"language": "zh-Hant"}) == "✅ #1 a：好了"
