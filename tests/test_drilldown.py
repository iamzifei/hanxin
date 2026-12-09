"""Whole-conversation paging and the Orbit card page (app drill-down, 12-09)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hanxin"))
import presence  # noqa: E402
import team  # noqa: E402


def test_pages_walk_back_without_gaps(tmp_path, monkeypatch):
    rows = []
    for i in range(120):
        rows.append({"type": "user", "message": {"content": "q%d" % i}})
        rows.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "a%d" % i}, {"type": "tool_use", "name": "Read", "input": {"file_path": "/x/%d" % i}}]}})
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    monkeypatch.setattr(presence, "PAGE_CHUNK", 2048)
    seen, before = [], None
    while True:
        page = presence.read_page(p, before, 25)
        seen = page["entries"] + seen
        before = page["before"]
        if before is None:
            break
    assert [e["text"] for e in seen[:3]] == ["q0", "a0", "Read: /x/0"]
    assert len(seen) == 360 and len({e["text"] for e in seen}) == 360


def test_card_detail_needs_a_connected_board_and_names_people():
    import pytest
    with pytest.raises(ValueError):
        team.card_detail({}, "PF-1")
    calls = []

    def fake_call(url, tok, tool, args, opener=None):
        calls.append(tool)
        if tool == "get_card":
            return {"card": {"id": "PF-1", "projectId": "p"}, "comments": [{"author": "u1", "text": "hi"}]}
        if tool == "list_members":
            return {"members": [{"id": "u1", "name": "Viper"}]}
        return {"activities": [{"at": "t", "actor": "u1", "verb": "moved", "metadata": {"to": "Done"}}]}
    orig = team._call
    team._call = fake_call
    try:
        d = team.card_detail({"team": {"orbit_token": "x", "orbit_url": "https://orbitboard.app"}}, "PF-1")
    finally:
        team._call = orig
    assert d["comments"][0]["author"] == {"id": "u1", "name": "Viper"}
    assert d["history"] == [{"at": "t", "who": "Viper", "verb": "moved", "metadata": {"to": "Done"}}]
    assert d["url"] == "https://orbitboard.app/t/PF-1"
