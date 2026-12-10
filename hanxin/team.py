"""Optional: connect this hanxin to a team's Orbit board (https://orbitboard.app).

Orbit is the team's shared place: cards, comments, decisions. Each teammate's own hanxin
writes there as that teammate (with their own Orbit token), and only what they ask it to
post; whoever leads the team reads Orbit. Two hanxin servers never talk to each other, and
nothing from this Mac's private conversations leaves unless the user says to post it.

- Connect: the app's Settings (POST /api/team) or `hanxin team connect <token>`. The token is
  an Orbit personal access token (Orbit → Settings → AI access). It is checked against Orbit
  before it is saved.
- Each phone turn then gets Orbit as an MCP server (--mcp-config) plus TEAM_RULES in the prompt.

This file must run on the macOS system Python (3.9): no `match`, no `X | Y` at runtime.
"""
from __future__ import annotations

import json
import os
import shlex
import urllib.request
from pathlib import Path
from typing import Optional

import config

DEFAULT_ORBIT = "https://orbitboard.app"

TEAM_RULES = """
Team board (Orbit) is connected as the MCP server "orbit"; you act as the user there, and teammates \
see everything you write.
- Reading the board is fine whenever it helps (my_tasks, get_board, get_card, list_comments).
- The project brief (get_brief) is the team's shared context: where things stand, each teammate's current state (the 「各人近况」 block, refreshed daily), decisions already made, and open questions. Read it before answering anything about the team or the project, and don't re-ask what it already says.
- Write to Orbit only when the user asks to post or tell the team ("发到团队", "告诉团队", "写到卡上", \
"post this to the team"). A message starting with "发到团队：" / "發到團隊：" / "Post to team:" (the app's button) is \
such a request.
- To post: find the card it belongs to (start with my_tasks). One clear match: add the text as a \
comment on that card, then reply with the card id and its link (https://orbitboard.app/t/<id>). \
Not sure which card: ask with numbered choices. A decision only someone else can make goes in as \
a pending item for that person (add_pending with deciderId), not a comment.
- Post the user's words, tidied but not changed in meaning. Never post file paths on this Mac, \
secrets, money figures, or anything from other conversations the user did not ask to share.
- Moving a card or marking it done: only when the user says so.
"""


HANDOFF_RULES = """
- Handing work to a PERSON on the team ("让阿青周五前把筛选做了", "give the filter to Ann by Friday"): \
never call create_card yourself; a card is seen by others, so the user confirms it first. Make a draft:
    {cli} handoff propose --project <project name> --assignee <teammate> --title "<card title>" \\
        [--due YYYY-MM-DD] [--column <column name>] [--reason "<why this person>"] [--batch <name>] <<'DESC'
    <what to do, what done looks like, links: written for the teammate to read>
    DESC
  It prints a marker like 〔待建卡片 P3〕. Put that marker in your answer exactly as printed; the app shows \
the draft under it with a 建卡 (create) button. Turn relative dates ("周五") into YYYY-MM-DD. \
Several cards cut from one message or meeting: give them the same --batch so the app can create them in one tap. \
If the project has a card template, `{cli} handoff template --project <name>` prints it; fill it in. \
If propose refuses (unknown person, a file path or secret in the text), fix it and try again, or ask.
"""


def rules() -> str:
    """Team rules for a turn when the board is connected: reading, posting, and handing work out."""
    cli = shlex.quote(str(config.cli_path()))
    return TEAM_RULES + HANDOFF_RULES.replace("{cli}", cli)


def orbit_conf(cfg: dict) -> Optional[dict]:
    t = cfg.get("team") or {}
    return t if t.get("orbit_token") else None


def mcp_config_file(cfg: dict) -> Optional[Path]:
    """The --mcp-config file for this turn (owner-only, it holds the token), or None."""
    t = orbit_conf(cfg)
    if not t:
        return None
    p = config.state_dir() / "orbit-mcp.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    body = {"mcpServers": {"orbit": {"type": "http", "url": (t.get("orbit_url") or DEFAULT_ORBIT) + "/api/mcp",
                                     "headers": {"Authorization": "Bearer " + t["orbit_token"]}}}}
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(body, f)
    return p


def _call(url: str, token: str, tool: str, args: dict, opener=urllib.request.urlopen) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}).encode()
    req = urllib.request.Request(url + "/api/mcp", data=body, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    with opener(req, timeout=20) as r:
        raw = r.read().decode()
    if raw.lstrip().startswith("event:") or "\ndata:" in raw:          # SSE framing
        raw = next(l[5:] for l in raw.splitlines() if l.startswith("data:"))
    msg = json.loads(raw)
    if msg.get("error"):
        raise ValueError(str(msg["error"].get("message") or msg["error"]))
    res = msg.get("result") or {}
    text = ((res.get("content") or [{}])[0]).get("text", "")
    if res.get("isError"):
        raise ValueError(text or "Orbit refused")
    return json.loads(text) if text else {}


def connect(cfg: dict, token: str, url: str = DEFAULT_ORBIT, opener=urllib.request.urlopen) -> dict:
    """Check the token against Orbit, then save it. Returns status(); raises ValueError."""
    token = token.strip()
    if not token:
        raise ValueError("empty token")
    url = url.rstrip("/")
    try:
        projects = _call(url, token, "list_projects", {}, opener).get("projects") or []
    except ValueError:
        raise
    except Exception as e:                       # 401, network ...
        raise ValueError(f"Orbit did not accept this token ({str(e)[:120]})") from None
    cfg["team"] = {"orbit_url": url, "orbit_token": token,
                   "projects": [p.get("name", "") for p in projects if not p.get("archived")][:20]}
    config.save(cfg)
    return status(cfg)


def disconnect(cfg: dict) -> dict:
    cfg.pop("team", None)
    config.save(cfg)
    try:
        (config.state_dir() / "orbit-mcp.json").unlink()
    except FileNotFoundError:
        pass
    return status(cfg)


def status(cfg: dict) -> dict:
    """What the app shows; never the token."""
    t = orbit_conf(cfg)
    return {"connected": bool(t), "url": (t or {}).get("orbit_url") or DEFAULT_ORBIT,
            "projects": (t or {}).get("projects") or []}


def card_detail(cfg: dict, card_id: str, opener=urllib.request.urlopen) -> dict:
    """One Orbit card in full for the app's card page (read-only): the card, checklist,
    comments with names, recent history with names, and the web link. Raises ValueError
    when the board isn't connected or Orbit refuses."""
    t = orbit_conf(cfg)
    if not t:
        raise ValueError("team board not connected")
    url, tok = t.get("orbit_url", DEFAULT_ORBIT).rstrip("/"), t["orbit_token"]
    raw = _call(url, tok, "get_card", {"cardId": card_id}, opener)
    card = raw.get("card") or {}
    pid = card.get("projectId", "")
    names = {}
    history = []
    if pid:
        for m in _call(url, tok, "list_members", {"projectId": pid}, opener).get("members") or []:
            names[m.get("id")] = m.get("name")
        page = _call(url, tok, "list_activity", {"projectId": pid, "cardId": card_id, "limit": 40}, opener)
        for a in page.get("activities") or []:
            history.append({"at": a.get("at", ""), "who": names.get(a.get("actor"), a.get("actor", "")),
                            "verb": a.get("verb", ""), "metadata": a.get("metadata") or {}})
    comments = raw.get("comments") or []
    for c in comments:
        if isinstance(c.get("author"), str):
            c["author"] = {"id": c["author"], "name": names.get(c["author"], c["author"])}
    return {"card": card, "checklist": raw.get("checklist") or [], "comments": comments,
            "attachments": raw.get("attachments") or [], "relations": raw.get("relations") or {},
            "history": history, "url": url + "/t/" + card_id}
