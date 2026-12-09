"""Optional team board (Orbit): connect, and every turn gets the Orbit MCP server + rules."""
import io
import json
import os
import stat

import pytest

import chat as ch
import config
import team


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_ok(req, timeout=20):
    assert req.full_url == "https://orbitboard.app/api/mcp"
    assert req.headers["Authorization"] == "Bearer pat_good"
    body = {"result": {"content": [{"type": "text", "text": json.dumps({"projects": [
        {"name": "Cue", "archived": False}, {"name": "Old", "archived": True}]})}]}}
    return FakeResp(("event: message\ndata: " + json.dumps(body) + "\n\n").encode())


def opener_401(req, timeout=20):
    raise OSError("HTTP Error 401: Unauthorized")


def test_connect_checks_the_token_then_saves_it_and_never_shows_it():
    cfg = {}
    st = team.connect(cfg, " pat_good ", opener=opener_ok)
    assert st == {"connected": True, "url": "https://orbitboard.app", "projects": ["Cue"]}
    assert "pat_good" not in json.dumps(st)
    assert config.load()["team"]["orbit_token"] == "pat_good"
    with pytest.raises(ValueError, match="did not accept"):
        team.connect({}, "pat_bad", opener=opener_401)
    assert team.disconnect(cfg)["connected"] is False and "team" not in config.load()


def test_mcp_config_file_is_owner_only_and_absent_when_not_connected():
    assert team.mcp_config_file({}) is None
    p = team.mcp_config_file({"team": {"orbit_token": "pat_x"}})
    srv = json.loads(p.read_text())["mcpServers"]["orbit"]
    assert srv == {"type": "http", "url": "https://orbitboard.app/api/mcp", "headers": {"Authorization": "Bearer pat_x"}}
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_a_turn_gets_orbit_and_the_team_rules_only_when_connected(monkeypatch, tmp_path):
    seen = []

    def fake_stream(args, env, cwd, on_event=None, **kw):
        seen.append(args)
        return {"result": "ok", "session_id": "s1"}, 0, ""
    monkeypatch.setattr(ch, "stream_claude", fake_stream)
    c = ch.Chat({"workdir": str(tmp_path)})
    c.run_claude("hi")
    assert "--mcp-config" not in seen[-1] and "Team board" not in " ".join(seen[-1])
    c.cfg["team"] = {"orbit_token": "pat_x"}
    c.run_claude("发到团队：白板明天能交")
    args = seen[-1]
    assert args[args.index("--mcp-config") + 1].endswith("orbit-mcp.json")
    assert "发到团队" in args[args.index("--append-system-prompt") + 1]
