"""Shared test setup.

Every test gets its own HANXIN_HOME and CLAUDE_CONFIG_DIR under a temporary folder, so no
test ever reads or writes the real ~/.hanxin or ~/.claude.
"""
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hanxin"))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "hx"
    claude_home = tmp_path / "claude"
    (claude_home / "sessions").mkdir(parents=True)
    (claude_home / "projects").mkdir(parents=True)
    monkeypatch.setenv("HANXIN_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("HANXIN_NO_OPEN", "1")
    monkeypatch.delenv("HANXIN_APPROVED_KEY", raising=False)
    monkeypatch.delenv("HANXIN_BLOCK_FILE", raising=False)
    return home


@pytest.fixture
def fake_claude(tmp_path):
    """A stand-in for the `claude` CLI. It answers `claude -p <text> ... --output-format json`
    with a result whose text is FAKE_ANSWER (env) or "【回报】\\nSummary: did <text>"."""
    script = tmp_path / "fake_claude.py"
    script.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, sys
        args = sys.argv[1:]
        text = args[args.index("-p") + 1]
        answer = os.environ.get("FAKE_ANSWER") or "【回报】\\nSummary: did " + text[:40]
        if "stream-json" in args:
            print(json.dumps({{"type": "stream_event", "parent_tool_use_id": None, "event": {{
                "type": "content_block_delta", "delta": {{"type": "text_delta", "text": answer}}}}}}))
            print(json.dumps({{"type": "result", "result": answer, "session_id": "S-fake", "is_error": False}}))
        else:
            print(json.dumps({{"result": answer, "session_id": "S-fake", "is_error": False}}))
        """))
    script.chmod(0o755)
    return str(script)


def write_session(claude_home: Path, pid: int, session_id: str, cwd: str, status: str, texts):
    """A Claude Code session card + transcript, as Claude Code writes them."""
    (claude_home / "sessions" / f"{pid}.json").write_text(json.dumps({
        "pid": pid, "sessionId": session_id, "cwd": cwd, "kind": "interactive",
        "status": status, "updatedAt": 1_700_000_000_000}))
    proj = claude_home / "projects" / cwd.strip("/").replace("/", "-")
    proj.mkdir(parents=True, exist_ok=True)
    lines = []
    for role, text in texts:
        lines.append(json.dumps({"type": role, "timestamp": "2026-12-09T00:00:00Z",
                                 "message": {"role": role, "content": [{"type": "text", "text": text}]}}))
    (proj / f"{session_id}.jsonl").write_text("\n".join(lines) + "\n")


@pytest.fixture
def claude_home():
    return Path(os.environ["CLAUDE_CONFIG_DIR"])
