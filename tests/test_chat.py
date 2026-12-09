"""The main conversation: streaming turns, commands, approvals, the guard hook."""
import json
import os
import subprocess
import sys
import time

import pytest

import chat as ch
import config
import guard
import tasks as tk


def stream_lines(*events):
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"


TEXT = {"type": "stream_event", "parent_tool_use_id": None,
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}}
TOOL = {"type": "stream_event", "parent_tool_use_id": None,
        "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Bash"}}}
RESULT = {"type": "result", "result": "Hello.", "session_id": "S9", "is_error": False}


# --- stream parsing ---------------------------------------------------------

def test_parse_stream_line_text_tool_result_and_subagent():
    assert ch.parse_stream_line(json.dumps(TEXT)) == ({"type": "text", "text": "Hello"}, None)
    assert ch.parse_stream_line(json.dumps(TOOL)) == ({"type": "tool", "name": "Bash"}, None)
    assert ch.parse_stream_line(json.dumps(RESULT))[1]["session_id"] == "S9"
    assert ch.parse_stream_line(json.dumps({**TEXT, "parent_tool_use_id": "t1"})) == (None, None)
    assert ch.parse_stream_line("garbage") == (None, None)
    assert ch.parse_stream_line("[1, 2]") == (None, None)


def test_stream_claude_feeds_progress_and_returns_result(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text(f"import sys\nsys.stdout.write({stream_lines(TEXT, TOOL, RESULT)!r})\n")
    seen = []
    out, rc, _ = ch.stream_claude([sys.executable, str(script)], {}, tmp_path, seen.append)
    assert rc == 0 and out["result"] == "Hello."
    assert seen == [{"type": "text", "text": "Hello"}, {"type": "tool", "name": "Bash"}]


def test_extract_options():
    ans = "Two ways:\n\n1. Fix refunds first\n2. Ship first\n\nWhich one?"
    assert ch.extract_options(ans) == ["Fix refunds first", "Ship first"]
    assert ch.extract_options("1. A\n2. B\n" + "body\n" * 20) == []      # options long before the end
    assert ch.extract_options("**1. A**\n**2. B**\n3）C") == ["A", "B", "C"]
    assert ch.extract_options("两个方案：\n1、先修\n2、先发") == ["先修", "先发"]
    assert ch.extract_options("just one sentence") == []


def test_guard_settings_hooks_this_guard_with_this_python():
    s = json.loads(ch.guard_settings("/usr/bin/python3"))
    cmd = s["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert cmd.startswith("/usr/bin/python3 ") and cmd.endswith("guard.py")
    assert s["hooks"]["PreToolUse"][0]["matcher"] == ".*"


# --- respond ----------------------------------------------------------------

@pytest.fixture
def chat():
    return ch.Chat({"language": "en"}, tk.Ledger())


def test_respond_streams_records_transcript_and_reports_block(chat, monkeypatch):
    def fake_run(text, mode="bypassPermissions", approved_key=None, on_event=None, context=""):
        on_event({"type": "text", "text": "pushing"})
        guard.record_block("git push (publishing code)", "Bash:git push", "claude", ch.block_file())
        assert "Han Xin" in context and "task dispatch" in context
        return "Blocked.\n1. Approve it\n2. Don't push"
    monkeypatch.setattr(chat, "run_claude", fake_run)
    events = []
    r = chat.respond("push it", source="app", on_event=events.append)
    assert r["blocked"] == {"reason": "git push (publishing code)", "key": "Bash:git push"}
    assert r["options"] == ["Approve it", "Don't push"]
    assert events == [{"type": "text", "text": "pushing"}]
    hist = ch.read_chat()
    assert [m["role"] for m in hist] == ["james", "enzo"] and {m["source"] for m in hist} == {"app"}


def test_run_claude_against_fake_cli_keeps_session_and_workdir(tmp_path, fake_claude, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    c = ch.Chat({"claude_bin": fake_claude, "workdir": str(work)}, tk.Ledger())
    seen = []
    r = c.respond("hello there", on_event=seen.append)
    assert "did hello there" in r["answer"] and seen[0]["type"] == "text"
    assert ch.session_file().read_text() == "S-fake"
    c.respond("again")                     # second turn resumes the stored session
    assert ch.session_file().read_text() == "S-fake"


def test_approve_runs_exact_key_once_and_expires(chat, monkeypatch):
    calls = []
    monkeypatch.setattr(chat, "run_claude", lambda text, **kw: calls.append(kw.get("approved_key")) or "done")
    assert "Nothing" in chat.respond("/approve")["answer"]
    guard.record_block("git push (publishing code)", "Bash:git push origin main", "claude", ch.block_file())
    assert chat.respond("/批准")["answer"] == "done" and calls == ["Bash:git push origin main"]
    assert "Nothing" in chat.respond("/approve")["answer"]          # one approval, one use
    guard.record_block("x", "Bash:git push", "claude", ch.block_file())
    old = json.loads(ch.block_file().read_text())
    old["time"] = time.time() - 2 * 3600
    ch.block_file().write_text(json.dumps(old))
    assert "expired" in chat.respond("/approve")["answer"] and len(calls) == 1


def test_commands_without_a_claude_turn(chat, monkeypatch):
    monkeypatch.setattr(chat, "run_claude", lambda *a, **k: pytest.fail("no claude turn expected"))
    ch.session_file().parent.mkdir(parents=True, exist_ok=True)
    ch.session_file().write_text("S1")
    assert "fresh" in chat.respond("/new")["answer"] and not ch.session_file().exists()
    assert "/approve" in chat.respond("/help")["answer"]
    assert "sonnet" in chat.respond("/model sonnet")["answer"] and ch.model_file().read_text() == "sonnet"
    assert "default" in chat.respond("/model default")["answer"] and not ch.model_file().exists()
    assert "No tasks" in chat.respond("/tasks")["answer"]
    assert "no task #4" in chat.respond("#4 go on")["answer"]


def test_plan_mode_and_go(chat, monkeypatch):
    seen = []
    monkeypatch.setattr(chat, "run_claude", lambda text, mode="bypassPermissions", **kw: seen.append((text, mode)) or "ok")
    chat.respond("/plan refactor the parser")
    chat.respond("/go")
    assert seen[0][1] == "plan" and "refactor the parser" in seen[0][0]
    assert seen[1][1] == "bypassPermissions" and "approved the plan" in seen[1][0]


def test_spoken_words_never_approve_or_run_a_plan(chat, monkeypatch):
    ran = []
    monkeypatch.setattr(chat, "run_claude", lambda text, **kw: ran.append(text) or "ok")
    for words in ("#12 批准", "批准吧", "please approve", "执行", "Go.", "执行计划。"):
        r = chat.respond(words, source="app", spoken=True)
        assert "tap" in r["answer"], words
    assert ran == []
    chat.respond("what's up", voice=True)
    assert ran == ["what's up"]


def test_voice_turn_gets_spoken_context(chat, monkeypatch):
    seen = {}
    monkeypatch.setattr(chat, "run_claude", lambda text, context="", **kw: seen.update(context=context) or "ok")
    chat.respond("how are the refunds", voice=True)
    assert "voice call" in seen["context"]
    assert ch.read_chat()[-2]["text"] == "how are the refunds"


def test_clear_chat_archives_transcript_and_starts_fresh(chat, monkeypatch):
    monkeypatch.setattr(chat, "run_claude", lambda *a, **k: "ok")
    chat.respond("hi")
    ch.session_file().write_text("S1")
    ok, dest = chat.clear_chat()
    assert ok and os.path.exists(dest) and ch.read_chat() == [] and not ch.session_file().exists()
    assert chat.clear_chat() == (True, "")


def test_clear_chat_refuses_during_a_turn(chat):
    chat.turn_lock.acquire()
    try:
        ok, why = chat.clear_chat()
        assert not ok and "answering" in why
    finally:
        chat.turn_lock.release()


def test_chinese_messages_when_lang_is_zh(monkeypatch):
    c = ch.Chat({"language": "zh-Hans"}, tk.Ledger())
    assert "没有待批准" in c.respond("/批准")["answer"]


# --- the guard hook ---------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "git push origin main", "git -C repo push", "cd x && git push --force", "gh pr merge 3",
    "vercel deploy --prod", "npx wrangler deploy", "npm publish", "rm -rf ~", "rm -rf $HOME/",
    "curl -X POST https://api.stripe.com/v1/refunds -d charge=ch_1", "firebase deploy --only hosting",
])
def test_guard_blocks_red_bash(cmd):
    assert guard.check("Bash", {"command": cmd})


@pytest.mark.parametrize("cmd", ["git status", "git log --oneline", "ls ~", "rm -rf build", "npm test",
                                 "git commit -m 'push later'", "vercel deploy"])
def test_guard_allows_normal_bash(cmd):
    assert guard.check("Bash", {"command": cmd}) is None


def test_guard_blocks_sending_mcp_tools_only():
    assert guard.check("mcp__gmail__send_message", {})
    assert guard.check("mcp__social__x_publish", {})
    assert guard.check("mcp__mail__reply", {})
    assert guard.check("mcp__gmail__search_threads", {}) is None
    assert guard.check("Read", {"file_path": "/x"}) is None


def run_hook(payload, env_extra, tmp_path):
    env = {**os.environ, "HANXIN_BLOCK_FILE": str(tmp_path / "block.json"), **env_extra}
    return subprocess.run([sys.executable, guard.__file__], input=json.dumps(payload), text=True,
                          capture_output=True, env=env)


def test_guard_hook_exit_codes_and_block_record(tmp_path):
    ok = run_hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}, {}, tmp_path)
    assert ok.returncode == 0 and not (tmp_path / "block.json").exists()
    bad = run_hook({"tool_name": "Bash", "tool_input": {"command": "git push"}}, {}, tmp_path)
    assert bad.returncode == 2 and "Blocked by hanxin" in bad.stderr
    rec = json.loads((tmp_path / "block.json").read_text())
    assert rec["key"] == "Bash:git push" and rec["reason"].startswith("git push")
    assert run_hook("not json", {}, tmp_path).returncode == 0


def test_guard_lets_through_only_the_approved_call_and_only_once(tmp_path):
    ticket = tmp_path / "approval.ticket"
    ticket.write_text("1")
    env = {"HANXIN_APPROVED_KEY": "Bash:git push origin main", "HANXIN_APPROVAL_FILE": str(ticket)}
    push = {"tool_name": "Bash", "tool_input": {"command": "git push origin main"}}
    assert run_hook({"tool_name": "Bash", "tool_input": {"command": "git push origin dev"}}, env, tmp_path).returncode == 2
    assert ticket.exists()                                  # a different call does not use the ticket
    assert run_hook(push, env, tmp_path).returncode == 0 and not ticket.exists()
    assert run_hook(push, env, tmp_path).returncode == 2    # the same call again: blocked
    assert run_hook(push, {"HANXIN_APPROVED_KEY": "Bash:git push origin main"}, tmp_path).returncode == 2


def test_guard_fails_closed_when_it_cannot_record(tmp_path):
    env = {"HANXIN_BLOCK_FILE": "/dev/null/nope/block.json"}
    r = run_hook({"tool_name": "Bash", "tool_input": {"command": "git push"}}, env, tmp_path)
    assert r.returncode == 2


@pytest.mark.parametrize("cmd", [
    "curl -X POST https://api.stripe.com/v1/refunds", 'rm -rf "$HOME"', "rm -r -f ~", "rm -rf ~/*",
    "gh api -X PUT repos/a/b/pulls/1/merge", "cat ~/.hanxin/config.json", "cat ~/.hanxin/pair.html",
    "~/.hanxin/bin/hanxin pair --no-open", "hanxin uninstall --yes",
    "sqlite3 ~/.hanxin/state/tasks.db \"update tasks set approval='x'\"",
])
def test_guard_closes_known_gaps(cmd):
    assert guard.check("Bash", {"command": cmd}), cmd


def test_guard_protects_hanxins_own_files_but_not_uploads():
    assert guard.check("Read", {"file_path": "/u/.hanxin/config.json"})
    assert guard.check("Write", {"file_path": "/u/.hanxin/state/tasks/3/approval.ticket"})
    assert guard.check("Edit", {"file_path": "/u/.hanxin/state/events.db"})
    assert guard.check("Read", {"file_path": "/u/.hanxin/state/uploads/0f.jpg"}) is None
    assert guard.check("Bash", {"command": "~/.hanxin/bin/hanxin task list"}) is None


def test_prompt_starting_with_dash_is_not_an_option():
    assert ch.safe_prompt("-v please") == " -v please" and ch.safe_prompt("hi") == "hi"


def test_approved_turn_gets_a_one_use_ticket(tmp_path, monkeypatch):
    seen = {}

    def fake_stream(args, env, cwd, on_event=None, log=print, **_):
        seen["env"] = env
        return {"result": "ok", "session_id": "S"}, 0, ""
    monkeypatch.setattr(ch, "stream_claude", fake_stream)
    c = ch.Chat({}, tk.Ledger())
    c.run_claude("go", approved_key="Bash:git push")
    ticket = seen["env"]["HANXIN_APPROVAL_FILE"]
    assert seen["env"]["HANXIN_APPROVED_KEY"] == "Bash:git push" and os.path.exists(ticket)
    c.run_claude("next")                                    # a later turn: no ticket, no key
    assert "HANXIN_APPROVED_KEY" not in seen["env"] and not os.path.exists(ticket)


def test_guard_default_block_file_is_under_hanxin_home():
    assert str(guard.block_file()).startswith(str(config.home()))


def test_protected_files_can_never_be_approved(tmp_path, monkeypatch):
    payload = {"tool_name": "Read", "tool_input": {"file_path": "/u/.hanxin/config.json"}}
    key = guard.block_key("Read", payload["tool_input"])
    ticket = tmp_path / "t"
    ticket.write_text("1")
    r = run_hook(payload, {"HANXIN_APPROVED_KEY": key, "HANXIN_APPROVAL_FILE": str(ticket)}, tmp_path)
    assert r.returncode == 2 and "can't be approved" in r.stderr
    assert not (tmp_path / "block.json").exists() and ticket.exists()    # nothing recorded to approve


def test_protected_files_follow_a_custom_hanxin_home(monkeypatch):
    monkeypatch.setenv("HANXIN_HOME", "/opt/hx-test")
    assert guard.check("Bash", {"command": "cat /opt/hx-test/config.json"})
    assert guard.check("Read", {"file_path": "/opt/hx-test/state/tasks.db"})
    assert guard.check("Read", {"file_path": "/opt/hx-test/state/uploads/a.jpg"}) is None


# --- stop a running turn (the app's stop button, like Esc in Claude Code) ----------------

def _fake_claude(tmp_path, body):
    script = tmp_path / "fake_claude.py"
    script.write_text(body)
    wrapper = tmp_path / "fake-claude-bin"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script}\n")
    wrapper.chmod(0o755)
    return str(wrapper)


def test_cancel_stops_the_running_turn_and_keeps_the_session(chat, tmp_path):
    import threading
    chat.claude = _fake_claude(tmp_path, "import time\ntime.sleep(60)\n")
    ch.session_file().parent.mkdir(parents=True, exist_ok=True)
    ch.session_file().write_text("keep-me")
    out = {}
    t = threading.Thread(target=lambda: out.update(chat.respond("big job")))
    t.start()
    for _ in range(100):
        if chat.current_proc is not None:
            break
        time.sleep(0.05)
    assert chat.current_proc is not None
    started = time.time()
    assert chat.cancel_turn() is True
    t.join(timeout=10)
    assert not t.is_alive() and time.time() - started < 5
    assert out["answer"] == "(Stopped.)"
    assert ch.session_file().read_text() == "keep-me"    # no "fresh" retry
    assert chat.current_proc is None


def test_cancel_when_idle_and_no_leak_into_next_turn(chat, tmp_path):
    assert chat.cancel_turn() is False
    chat.cancelled.set()
    chat.claude = _fake_claude(tmp_path, "import json\nprint(json.dumps({'type':'result','result':'done','session_id':'S1','is_error':False}))\n")
    assert chat.respond("next")["answer"] == "done"
