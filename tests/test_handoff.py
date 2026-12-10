"""派活建卡: drafts first, a card only after the user's tap (handoff.py, CLI, server routes)."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

import config
import handoff as ho
import server as sv
import team


class FakeOrbit:
    """Just enough of Orbit's MCP tools, with the shapes the real server returns."""

    def __init__(self):
        self.url = "https://orbitboard.app"
        self.calls = []
        self.card_column = "进行中"

    def call(self, tool, args):
        self.calls.append((tool, args))
        if tool == "list_projects":
            return {"projects": [{"id": "p1", "name": "官网"}, {"id": "p2", "name": "App"}, {"id": "p0", "name": "旧的", "archived": True}]}
        if tool == "list_members":
            return {"members": [{"id": "u1", "name": "阿青"}, {"id": "u2", "name": "小林"},
                                {"id": "u3", "name": "老板", "projectRole": "viewer"}]}
        if tool == "get_board":
            return {"columns": [{"id": "c1", "name": "要做"}, {"id": "c9", "name": "做完了"}],
                    "project": {"cardTemplate": "## 要做什么\n"}}
        if tool == "create_card":
            return {"card": {"id": "PF-7", "title": args["title"], "column": "要做", "projectId": args["projectId"]}}
        if tool == "update_card":
            return {"card": {"id": args["cardId"]}}
        if tool == "get_card":
            return {"card": {"id": args["cardId"], "column": {"id": "c?", "name": self.card_column}}}
        raise AssertionError(tool)


@pytest.fixture
def orbit():
    return FakeOrbit()


@pytest.fixture
def ho_store(orbit, tmp_path):
    return ho.Handoffs(cfg={}, path=tmp_path / "handoffs.json", orbit_factory=lambda cfg: orbit)


def test_propose_stores_a_draft_and_touches_nothing_in_orbit(ho_store, orbit):
    item = ho_store.propose("官网", "把筛选做了", "阿青", "首页加按标签筛选。", due="2026-12-12", reason="她做过首页")
    assert item["id"] == "P1" and item["state"] == "proposed"
    assert item["assignee"] == {"id": "u1", "name": "阿青"}
    assert item["column"] == "c1" and item["columnName"] == "要做"
    assert [c["id"] for c in item["candidates"]] == ["u1", "u2"]           # viewers can't take cards
    assert not any(t in ("create_card", "update_card") for t, _ in orbit.calls)
    assert ho.MARK.format(id=item["id"]) == "〔待建卡片 P1〕"


@pytest.mark.parametrize("kwargs, words", [
    ({"project": "没这个", "title": "x", "assignee": "阿青"}, "对不上"),
    ({"project": "官网", "title": "x", "assignee": "谁"}, "没有「谁」"),
    ({"project": "官网", "title": "x", "assignee": "阿青", "due": "周五"}, "2026-12-16"),
    ({"project": "官网", "title": "x", "assignee": "阿青", "description": "看 /Users/me/notes.md"}, "文件路径"),
    ({"project": "官网", "title": "x", "assignee": "阿青", "description": "api_key: sk-abcdefghijklmnopqrstuvwxyz"}, "密钥"),
    ({"project": "官网", "title": " ", "assignee": "阿青"}, "标题"),
])
def test_propose_refuses(ho_store, kwargs, words):
    with pytest.raises(ho.HandoffError) as e:
        ho_store.propose(**kwargs)
    assert words in str(e.value)


def test_confirm_creates_then_assigns_once(ho_store, orbit):
    ho_store.propose("官网", "把筛选做了", "阿青", "首页加按标签筛选。", due="2026-12-12", reason="她做过首页")
    done = ho_store.confirm("P1")
    assert done["state"] == "created" and done["cardId"] == "PF-7"
    assert done["url"] == "https://orbitboard.app/t/PF-7"
    create = next(a for t, a in orbit.calls if t == "create_card")
    assert create == {"projectId": "p1", "column": "c1", "title": "把筛选做了", "description": "首页加按标签筛选。", "due": "2026-12-12"}
    upd = next(a for t, a in orbit.calls if t == "update_card")
    assert upd == {"cardId": "PF-7", "assignees": ["u1"], "assignReason": "她做过首页"}
    # Idempotent: a second tap does not make a second card.
    ho_store.confirm("P1")
    assert sum(1 for t, _ in orbit.calls if t == "create_card") == 1


def test_switching_the_person_needs_a_reason_and_a_member(ho_store, orbit):
    ho_store.propose("官网", "改文案", "阿青")
    with pytest.raises(ho.HandoffError):
        ho_store.confirm("P1", assignee="u2")                  # no reason
    with pytest.raises(ho.HandoffError):
        ho_store.confirm("P1", assignee="u3", why="x")         # a viewer
    item = ho_store.confirm("P1", assignee="u2", why="她这周出差")
    assert item["assignee"]["id"] == "u2" and item["override"]["why"] == "她这周出差"
    upd = next(a for t, a in orbit.calls if t == "update_card")
    assert upd["assignees"] == ["u2"] and upd["assignReason"] == "改派：她这周出差"


def test_drop_batch_and_done_watch(ho_store, orbit):
    ho_store.propose("官网", "一", "阿青", batch="周会-12-10")
    ho_store.propose("官网", "二", "小林", batch="周会-12-10")
    ho_store.propose("App", "三", "阿青")
    ho_store.drop("P3")
    with pytest.raises(ho.HandoffError):
        ho_store.confirm("P3")
    made = ho_store.confirm_batch("周会-12-10")
    assert [m["id"] for m in made] == ["P1", "P2"]
    told = []
    assert ho_store.poll(lambda text, eid: told.append(eid)) == 0          # still 进行中
    orbit.card_column = "做完了"
    assert ho_store.poll(lambda text, eid: told.append(eid)) == 2
    assert told == ["handoff-P1-done", "handoff-P2-done"]
    assert ho_store.poll(lambda text, eid: told.append(eid)) == 0          # told once


def test_not_connected_says_where_to_connect(tmp_path):
    h = ho.Handoffs(cfg={}, path=tmp_path / "h.json")
    with pytest.raises(ho.HandoffError) as e:
        h.propose("官网", "x", "阿青")
    assert "团队看板" in str(e.value)
    assert h.poll(lambda *a: None) == 0


def test_team_rules_tell_han_xin_to_draft_not_create():
    rules = team.rules()
    assert "handoff propose" in rules and "〔待建卡片" in rules and "create_card" in rules


def test_server_routes(orbit, tmp_path, monkeypatch):
    cfg = {"token": "secret", "team": {"orbit_token": "pat_x"}}
    config.save(cfg)
    hx = sv.HanXin(cfg)
    hx.handoffs.orbit_factory = lambda cfg: orbit         # never the real Orbit in tests
    hx.handoffs.propose("官网", "把筛选做了", "阿青")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), sv.make_handler(hx, "secret"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def req(path, body=None):
        r = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Authorization": "Bearer secret", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        code, _ = req("/api/handoffs")                   # older apps: still "no handoffs here"
        assert code == 404
        code, rows = req("/api/handoffs?client=2")
        assert code == 200 and rows[0]["id"] == "P1"
        code, item = req("/api/handoffs/P1/confirm", {})
        assert code == 200 and item["state"] == "created"
        code, err = req("/api/handoffs/P9/drop", {})
        assert code == 422 and "P9" in err["error"]
        code, err = req("/api/handoffs/batch/none/confirm", {})
        assert code == 422
    finally:
        httpd.shutdown()
