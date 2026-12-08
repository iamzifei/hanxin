"""The `hanxin` command and the installer."""
import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import cli
import config
import tasks as tk

ROOT = Path(__file__).resolve().parent.parent


def test_pair_link_format():
    link = cli.pair_link("http://100.101.1.2:8790", "a-b_c")
    u = urlparse(link)
    assert u.scheme == "hanxin" and u.netloc == "pair"
    q = parse_qs(u.query)
    assert q == {"u": ["http://100.101.1.2:8790"], "t": ["a-b_c"]}
    assert "u=http%3A%2F%2F100.101.1.2%3A8790" in link


def test_tailscale_range():
    assert cli.is_tailscale_ip("100.64.0.1") and cli.is_tailscale_ip("100.127.255.1")
    assert not cli.is_tailscale_ip("100.128.0.1") and not cli.is_tailscale_ip("192.168.1.2")
    assert not cli.is_tailscale_ip("100.x.1.1")


def test_server_address_prefers_configured_host_then_tailscale(monkeypatch):
    monkeypatch.setattr(cli, "tailscale_ip", lambda: "100.90.1.1")
    monkeypatch.setattr(cli, "lan_ip", lambda: "192.168.1.9")
    assert cli.server_address({"port": 8799}) == "http://100.90.1.1:8799"
    assert cli.server_address({"port": 8790, "public_host": "mac.local"}) == "http://mac.local:8790"
    monkeypatch.setattr(cli, "tailscale_ip", lambda: "")
    assert cli.server_address({}) == "http://192.168.1.9:8790"


def test_pair_writes_private_qr_page(monkeypatch, capsys):
    config.save({"token": "TOKEN123", "port": 8790})
    monkeypatch.setattr(cli, "tailscale_ip", lambda: "")
    monkeypatch.setattr(cli, "lan_ip", lambda: "192.168.1.9")
    assert cli.main(["pair", "--no-open"]) == 0
    out = capsys.readouterr().out
    assert "hanxin://pair?u=http%3A%2F%2F192.168.1.9%3A8790&t=TOKEN123" in out and "same Wi-Fi" in out
    page = config.home() / "pair.html"
    html = page.read_text()
    assert "var qrcode = function" in html and '"hanxin://pair?u=' in html
    assert oct(page.stat().st_mode & 0o777) == "0o600"


def test_task_cli_dispatch_list_show(tmp_path, capsys, monkeypatch):
    assert cli.main(["task", "dispatch", "--title", "Write hello", "--dir", str(tmp_path), "--prompt", "write hello.txt"]) == 0
    assert "Dispatched #1" in capsys.readouterr().out
    assert cli.main(["task", "dispatch", "--title", "x", "--dir", "/nope/nope", "--prompt", "p"]) == 1
    cli.main(["task", "list"])
    assert "#1 排队 · Write hello" in capsys.readouterr().out
    cli.main(["task", "show", "1"])
    assert json.loads(capsys.readouterr().out)["prompt"] == "write hello.txt"
    assert tk.Ledger().get(1)["state"] == tk.QUEUED
    tk.Ledger().update(1, {"state": tk.WAITING, "approval": tk.PENDING_PREFIX + "Bash:git push"})
    assert cli.main(["task", "reply", "1", "/approve"]) == 1      # the model can't approve via the CLI
    assert tk.Ledger().get(1)["approval"].startswith(tk.PENDING_PREFIX)


def test_uninstall_refuses_folders_that_are_not_hanxin(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HANXIN_HOME", str(tmp_path / "random"))
    (tmp_path / "random").mkdir()
    (tmp_path / "random" / "keep.txt").write_text("x")
    assert cli.main(["uninstall", "--yes"]) == 1
    assert (tmp_path / "random" / "keep.txt").exists()


def test_uninstall_removes_hanxin_home(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "LABELS", ("dev.jamesai.hanxin.test-does-not-exist",))
    config.save({"token": "t"})
    assert cli.main(["uninstall", "--yes"]) == 1            # config alone in a non-.hanxin folder: refused
    (config.home() / "app" / "hanxin").mkdir(parents=True)
    (config.home() / "app" / "hanxin" / "server.py").write_text("")
    assert config.home().exists()
    assert cli.main(["uninstall", "--yes"]) == 0
    assert not config.home().exists()


def test_install_script_parses_and_has_no_hardcoded_user_paths():
    assert subprocess.run(["bash", "-n", str(ROOT / "install.sh")]).returncode == 0
    text = (ROOT / "install.sh").read_text()
    assert "/Users/" not in text and "iamzifei/hanxin" in text
    assert "dev.jamesai.hanxin.$role" in text and "8790" in text


def test_config_defaults_and_save_is_private():
    cfg = config.load()
    assert cfg["port"] == 8790 and cfg["workdir"] == "~" and cfg["max_parallel"] == 3
    config.save({**cfg, "token": "x"})
    assert oct(config.config_path().stat().st_mode & 0o777) == "0o600"
    assert config.load()["token"] == "x"
    config.config_path().write_text("{broken")
    assert config.load()["token"] == ""
