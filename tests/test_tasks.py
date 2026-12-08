"""Background tasks: the SQLite ledger, dispatch / reply, and the worker end to end."""
import json
import os
import time

import pytest

import appapi
import config
import tasks as tk
import worker as wk


@pytest.fixture
def ledger():
    return tk.Ledger()


# --- ledger + dispatch / reply ------------------------------------------------

def test_dispatch_numbers_tasks_and_queues_them(ledger, tmp_path):
    assert tk.dispatch(ledger, "First", str(tmp_path), "do a") == 1
    assert tk.dispatch(ledger, "Second", str(tmp_path), "do b", machine="m1") == 2
    t = ledger.get(1)
    assert t["state"] == tk.QUEUED and t["executor"] == "claude" and t["machine"] == config.this_machine()
    assert ledger.get(2)["machine"] == "m1"
    assert isinstance(t["updated"], int) and t["updated"] > 1_600_000_000_000     # milliseconds
    assert [x["number"] for x in ledger.where(tk.QUEUED)] == [1, 2]
    assert [x["number"] for x in ledger.active()] == [2, 1]


def test_dispatch_rejects_bad_input(ledger, tmp_path):
    for title, d, prompt in (("t", str(tmp_path / "nope"), "x"), ("t", "relative/dir", "x"),
                             ("t", str(tmp_path), "  "), ("", str(tmp_path), "x")):
        with pytest.raises(ValueError):
            tk.dispatch(ledger, title, d, prompt)
    with pytest.raises(ValueError):
        tk.dispatch(ledger, "t", str(tmp_path), "x", executor="codex")


def test_ledger_shared_between_connections(tmp_path):
    a, b = tk.Ledger(), tk.Ledger()
    n = tk.dispatch(a, "t", str(tmp_path), "x")
    assert b.get(n)["title"] == "t"


def test_reply_requeues_with_followup_but_not_while_running(ledger, tmp_path):
    n = tk.dispatch(ledger, "t", str(tmp_path), "x")
    assert "still queued" in tk.reply(ledger, n, "more")
    ledger.update(n, {"state": tk.WAITING})
    assert "back on it" in tk.reply(ledger, n, "use plan A")
    t = ledger.get(n)
    assert t["state"] == tk.QUEUED and t["pending"] == "use plan A"
    assert "no task #9" in tk.reply(ledger, 9, "x")
    ledger.update(n, {"state": tk.WAITING})
    assert "接着做了" in tk.reply(ledger, n, "x", {"language": "zh-Hans"})


def test_reply_approve_turns_pending_block_into_exact_key(ledger, tmp_path):
    n = tk.dispatch(ledger, "t", str(tmp_path), "x")
    ledger.update(n, {"state": tk.WAITING})
    assert "no blocked action" in tk.reply(ledger, n, "/批准")
    ledger.update(n, {"state": tk.WAITING, "approval": tk.PENDING_PREFIX + "Bash:git push"})
    tk.reply(ledger, n, "/approve")
    t = ledger.get(n)
    assert t["approval"] == "Bash:git push" and "git push" in t["pending"] and t["state"] == tk.QUEUED


# --- worker helpers -------------------------------------------------------------

def test_build_command_hooks_guard_and_resumes():
    cmd = wk.build_command("/bin/claude", "do it", "", {"language": "en"})
    assert cmd[:3] == ["/bin/claude", "-p", "do it"] and "--settings" in cmd and "--resume" not in cmd
    assert "guard.py" in cmd[cmd.index("--settings") + 1]
    assert "【回报】" in cmd[cmd.index("--append-system-prompt") + 1]
    cmd = wk.build_command("claude", "more", "S1", {"model": "sonnet"})
    assert cmd[-2:] == ["--resume", "S1"] and cmd[cmd.index("--model") + 1] == "sonnet"


def test_parse_output_and_classify():
    assert wk.parse_output(json.dumps({"result": "【回报】ok", "session_id": "S", "is_error": False})) == ("【回报】ok", "S", True, "")
    assert wk.parse_output("nope")[2] is False
    assert wk.classify("【回报】\nSummary: done", True) == tk.DONE
    assert wk.classify("【求助·🔴】which key?", True) == tk.WAITING
    assert wk.classify("Done. Which one next?\n1. A\n2. B", True) == tk.WAITING
    assert wk.classify("x", False) == tk.FAILED


def test_extract_todo_and_gist_both_languages():
    assert wk.extract_todo("【回报】\nSummary: ok\nFor you: rotate the key\nFiles: none") == "rotate the key"
    assert wk.extract_todo("【回报】\n结论：好了\n要你做的：无") == ""
    assert wk.report_gist(tk.DONE, "【回报】\nSummary: shipped the fix", None, {}) == "shipped the fix"
    assert wk.report_gist(tk.DONE, "【回报】\n结论：修好了", None, {}) == "修好了"
    assert wk.report_gist(tk.WAITING, "【决策·🟡】\n1. A\n2. B", None, {}) == "pick an option"
    assert wk.report_gist(tk.DONE, "x", {"reason": "r", "key": "k"}, {}) == "approve an action?"


def test_trim_to_report_drops_narration():
    assert wk.trim_to_report("thinking...\n【回报】\nSummary: x") == "【回报】\nSummary: x"
    assert wk.trim_to_report("no tag") == "no tag"


def test_report_message_and_tiers():
    msg = wk.report_message(3, "Fix login", tk.WAITING, "【求助·🔴】\nWhich DB?", "",
                            {"reason": "git push", "key": "Bash:git push"}, {}, attachments=2)
    first = msg.splitlines()[0]
    assert first.startswith("🔴 #3 Fix login: approve") and "📎 2" in msg and "`git push`" in msg
    assert wk.pacing_tier(tk.WAITING, "【求助·🟡】", None) == "yellow"
    assert wk.pacing_tier(tk.WAITING, "【求助·🔴】", None) == "red"
    assert wk.pacing_tier(tk.DONE, "【回报】", None) == "info"
    assert wk.pacing_tier(tk.DONE, "【回报】", {"k": 1}) == "red"


def test_report_files_picks_safe_existing_files(tmp_path):
    root = tmp_path / "home"
    (root / "proj").mkdir(parents=True)
    (root / ".ssh").mkdir()
    (root / "proj" / "shot.png").write_bytes(b"png")
    (root / "proj" / "notes.md").write_text("all good")
    (root / "proj" / "leak.txt").write_text("api_key = sk-ant-abcdefghijklmnopqrstuvwxyz123")
    (root / "proj" / "server.pem").write_text("x")
    (root / ".ssh" / "id.txt").write_text("x")
    (root / "proj" / "data.json").write_text("{}")
    text = (f"【回报】\nSummary: ok\nFiles: {root}/proj/shot.png, {root}/proj/notes.md\n"
            f"{root}/proj/leak.txt {root}/proj/server.pem {root}/.ssh/id.txt {root}/proj/data.json /etc/hosts\n"
            f"For you: none")
    got = wk.report_files(text, str(root))
    assert [p.name for p in got] == ["shot.png", "notes.md"]
    assert wk.report_files("【回报】 no files line", str(root)) == []


# --- worker end to end with a fake `claude` -----------------------------------------

@pytest.fixture
def worker(fake_claude, ledger):
    sent = []
    cfg = {"claude_bin": fake_claude, "max_parallel": 2}
    w = wk.Worker(cfg, ledger, config.this_machine(),
                  notify_fn=lambda text, key=None, tier=None, actions=None: sent.append((text, key, tier, actions)))
    return w, sent


def wait_done(w, n, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        w.tick()
        if w.ledger.get(n)["state"] not in (tk.QUEUED, tk.RUNNING):
            return
        time.sleep(0.2)
    raise AssertionError("task did not finish")


def test_worker_runs_task_and_reports(worker, tmp_path):
    w, sent = worker
    n = tk.dispatch(w.ledger, "Write hello", str(tmp_path), "write hello.txt")
    wait_done(w, n)
    t = w.ledger.get(n)
    assert t["state"] == tk.DONE and t["session"] == "S-fake" and "did write hello.txt" in t["result"]
    text, key, tier, actions = sent[-1]
    assert text.startswith(f"✅ #{n} Write hello: did write hello.txt") and key.startswith(f"task{n}-")
    assert tier == "info" and actions is None
    d = config.state_dir() / "tasks" / str(n)
    assert (d / "run.done.json").exists() and "write hello.txt" in (d / "history.md").read_text()


def test_worker_followup_resumes_session_and_waiting_gets_actions(worker, tmp_path, monkeypatch):
    w, sent = worker
    monkeypatch.setenv("FAKE_ANSWER", "【决策·🔴】\nWhich?\n1. Keep\n2. Drop")
    n = tk.dispatch(w.ledger, "Decide", str(tmp_path), "pick")
    wait_done(w, n)
    assert w.ledger.get(n)["state"] == tk.WAITING
    assert sent[-1][3] == {"task": n, "options": ["Keep", "Drop"], "approve": None} and sent[-1][2] == "red"
    monkeypatch.delenv("FAKE_ANSWER")
    tk.reply(w.ledger, n, "keep it")
    wait_done(w, n)
    hist = (config.state_dir() / "tasks" / str(n) / "history.md").read_text()
    assert "keep it" in hist and w.ledger.get(n)["state"] == tk.DONE


def test_worker_blocked_action_asks_for_approval(worker, tmp_path, monkeypatch):
    w, sent = worker
    n = tk.dispatch(w.ledger, "Push", str(tmp_path), "push it")
    # Simulate the guard writing its block file while the task runs.
    real_start = w.start

    def start(task):
        real_start(task)
        d = config.state_dir() / "tasks" / str(task["number"])
        (d / "last_block.json").write_text(json.dumps({"reason": "git push", "key": "Bash:git push"}))
    monkeypatch.setattr(w, "start", start)
    wait_done(w, n)
    t = w.ledger.get(n)
    assert t["state"] == tk.WAITING and t["approval"] == tk.PENDING_PREFIX + "Bash:git push"
    assert sent[-1][3]["approve"]["reason"] == "git push" and sent[-1][2] == "red"


def test_worker_restart_adopts_running_task_without_restarting_it(worker, tmp_path):
    w, sent = worker
    n = tk.dispatch(w.ledger, "t", str(tmp_path), "x")
    w.ledger.update(n, {"state": tk.RUNNING})
    d = config.state_dir() / "tasks" / str(n)
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"pid": os.getpid(), "number": n, "title": "t", "started": time.time()}))
    w.reconcile()
    w.tick()
    assert w.ledger.get(n)["state"] == tk.RUNNING and sent == []     # alive: still watched


def test_worker_reconcile_fails_claimed_task_that_never_started(worker, tmp_path):
    w, sent = worker
    n = tk.dispatch(w.ledger, "t", str(tmp_path), "x")
    w.ledger.update(n, {"state": tk.RUNNING})
    w.reconcile()
    assert w.ledger.get(n)["state"] == tk.FAILED and sent[-1][0].startswith(f"❌ #{n}")


def test_worker_caps_parallel_tasks(worker, tmp_path, monkeypatch):
    w, _ = worker
    started = []
    monkeypatch.setattr(w, "start", lambda task: started.append(task["number"]))
    monkeypatch.setattr(w, "running_count", lambda: 1)
    for i in range(4):
        tk.dispatch(w.ledger, f"t{i}", str(tmp_path), "x")
    w.tick()
    assert started == [1]                  # max_parallel 2, one already running


def test_worker_missing_project_dir_fails_fast(worker, tmp_path):
    w, sent = worker
    n = tk.dispatch(w.ledger, "t", str(tmp_path), "x")
    w.ledger.update(n, {"dir": str(tmp_path / "gone")})
    w.tick()
    assert w.ledger.get(n)["state"] == tk.FAILED and "No such folder" in sent[-1][0]


def test_worker_stores_report_attachments(worker, tmp_path, monkeypatch):
    w, sent = worker
    monkeypatch.setattr(wk, "attach_root", lambda: str(tmp_path))
    shot = tmp_path / "out" / "shot.png"
    shot.parent.mkdir()
    shot.write_bytes(b"png")
    monkeypatch.setenv("FAKE_ANSWER", f"【回报】\nSummary: ok\nFor you: none\nFiles: {shot}")
    n = tk.dispatch(w.ledger, "Shot", str(tmp_path), "screenshot")
    wait_done(w, n)
    assert appapi.list_attachments(n) == [{"name": "shot.png", "size": 3, "kind": "image"}]
    assert "📎 1" in sent[-1][0]


def test_translated_labels_from_a_real_run_are_still_read():
    # Captured from a real task run (2026-12-09): the model translated the labels.
    text = "【回报】\n摘要：已创建 hello.txt。\n需要你做：无\n文件：/tmp/x/hello.txt"
    assert wk.report_gist(tk.DONE, text, None, {}) == "已创建 hello.txt。"
    assert wk.extract_todo(text) == ""
    assert wk.extract_todo("【回报】\n摘要：好了\n需要你做的：重启一下") == "重启一下"
    assert "write them exactly like this" in wk.task_context({"language": "zh-Hans"})


def test_task_prompt_follows_the_language_and_keeps_markers():
    for lang, label, name in (("en", "Summary:", "English"), ("zh-Hans", "结论:", "Simplified Chinese"),
                              ("zh-Hant", "結論:", "Traditional Chinese")):
        ctx = wk.task_context({"language": lang})
        assert label in ctx and f"report in {name}" in ctx
        assert "【回报】" in ctx and "【求助·🔴】" in ctx and "James" not in ctx
    hant = "【回报】\n結論：修好了\n要你做的：無\n檔案：無"
    assert wk.report_gist(tk.DONE, hant, None, {}) == "修好了" and wk.extract_todo(hant) == ""


def test_report_headline_keeps_emoji_and_number_in_every_language():
    for lang, sep in (("en", ": "), ("zh-Hans", "："), ("zh-Hant", "：")):
        msg = wk.report_message(7, "Fix", tk.DONE, "【回报】\nSummary: ok", "", None, {"language": lang})
        assert msg.startswith(f"✅ #7 Fix{sep}")
    msg = wk.report_message(7, "Fix", tk.WAITING, "【求助·🔴】\n?", "", None, {"language": "zh-Hant"})
    assert msg.startswith("🙋 #7 Fix：要你回話")


def test_worker_start_failure_marks_failed_and_notifies(worker, tmp_path, monkeypatch):
    w, sent = worker
    n = tk.dispatch(w.ledger, "t", str(tmp_path), "x")

    def boom(*a, **k):
        raise PermissionError("Operation not permitted")
    monkeypatch.setattr(wk.subprocess, "Popen", boom)
    w.tick()
    assert w.ledger.get(n)["state"] == tk.FAILED and "could not start" in sent[-1][0]


def test_worker_runs_one_task_per_folder(worker, tmp_path, monkeypatch):
    w, _ = worker
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    started = []
    monkeypatch.setattr(w, "start", lambda task: started.append(task["number"]))
    for d in (a, a, b):
        tk.dispatch(w.ledger, "t", str(d), "x")
    w.tick()
    assert started == [1, 3]


def test_attachable_survives_symlink_loops(tmp_path):
    loop = tmp_path / "loop.png"
    loop.symlink_to(loop)
    assert wk.attachable(loop, str(tmp_path)) is False
