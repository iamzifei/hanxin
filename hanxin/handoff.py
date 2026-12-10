"""Hand a piece of work to a teammate as an Orbit card (拆 + 派), with the user's nod first.

The user says "让阿青周五前把筛选做了". Han Xin decides this is for a person, not an AI, and runs
`hanxin handoff propose` during the turn. That only stores a DRAFT (P1, P2, ...): nothing reaches
Orbit yet, because a card is seen by other people. The answer carries the marker 〔待建卡片 P3〕;
the app shows the draft under it with 建卡 / 不建. Only the user's tap
(POST /api/handoffs/P3/confirm) creates the card and assigns it, which notifies the teammate.
The server then watches the card and tells the user once it reaches a done column.

Drafts cut from one source (a meeting, a long message) can share a batch; the app then offers
one button that creates all of them.

The draft's text is what the teammate reads, so it is checked first: no file paths on this Mac
and nothing that looks like a secret.
"""
from __future__ import annotations

import fcntl
import json
import re
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Callable, Optional

import config
import team

MARK = "〔待建卡片 {id}〕"            # the app looks for exactly this marker in an answer
DONE_WORDS = ("完成", "做完", "已完成", "Done", "done")

LOCAL_PATH = re.compile(r"(/Users/[^\s)）]+|~/[^\s)）]+|[A-Za-z]:\\Users\\\S+)")
SECRET = re.compile(
    r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}|\bsk-[A-Za-z0-9_\-]{20,}|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bAKIA[0-9A-Z]{16}\b|\borb_[A-Za-z0-9_\-]{8,}|(?i:\b(?:api[_\- ]?key|secret|token|password)\s*[:=]\s*\S{6,})")


class HandoffError(Exception):
    """A draft that cannot be made or confirmed; the message is for Han Xin / the user to read."""


def problems(text: str) -> list[str]:
    """What must never reach a teammate."""
    out = []
    if LOCAL_PATH.search(text):
        out.append("有这台 Mac 上的文件路径（队友打不开），改成说是什么文件")
    if SECRET.search(text):
        out.append("像是密钥或密码，不能写进卡片")
    return out


class OrbitClient:
    """The connected board, called as the user (their own Orbit key)."""

    def __init__(self, url: str, token: str, call=team._call):
        self.url, self.token, self._call = url.rstrip("/"), token, call

    @classmethod
    def from_config(cls, cfg: dict) -> Optional["OrbitClient"]:
        t = team.orbit_conf(cfg)
        return cls(t.get("orbit_url") or team.DEFAULT_ORBIT, t["orbit_token"]) if t else None

    def call(self, tool: str, args: dict) -> dict:
        return self._call(self.url, self.token, tool, args)


class Handoffs:
    """Drafts and the cards made from them, in one JSON file shared by the CLI (run inside a
    turn) and the server (confirm / watch), so every change holds a file lock."""

    def __init__(self, cfg: dict | None = None, path: Path | None = None,
                 orbit_factory: Callable[[dict], Optional[OrbitClient]] = OrbitClient.from_config):
        self.cfg = cfg if cfg is not None else config.load()
        self.path = path or (config.state_dir() / "handoffs.json")
        self.orbit_factory = orbit_factory

    # --- storage ---------------------------------------------------------------
    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                data = json.loads(self.path.read_text()) if self.path.exists() else {"next": 1, "items": []}
                yield data
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                tmp.replace(self.path)
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)

    def list(self, limit: int = 30) -> list[dict]:
        data = json.loads(self.path.read_text()) if self.path.exists() else {"items": []}
        return data["items"][-limit:][::-1]

    def _orbit(self) -> OrbitClient:
        o = self.orbit_factory(self.cfg)
        if o is None:
            raise HandoffError("团队看板没连上：在 App 的「设置 → 团队看板」贴上 Orbit 钥匙")
        return o

    # --- Han Xin: make a draft ---------------------------------------------------
    def propose(self, project: str, title: str, assignee: str, description: str = "",
                due: str | None = None, column: str | None = None, reason: str = "",
                batch: str | None = None) -> dict:
        title, description = title.strip(), description.strip()
        if not title:
            raise HandoffError("标题不能空")
        if due:
            try:
                date.fromisoformat(due)
            except ValueError:
                raise HandoffError(f"截止日期要写成 2026-12-16 这样：{due}") from None
        orbit = self._orbit()
        p = self._find_project(orbit, project)
        members = orbit.call("list_members", {"projectId": p["id"]}).get("members") or []
        member = self._find_member(members, assignee)
        cols = orbit.call("get_board", {"projectId": p["id"]}).get("columns") or []
        if not cols:
            raise HandoffError(f"「{p['name']}」看板上没有栏")
        if column:
            col = next((c for c in cols if column in (c.get("id"), c.get("name"))), None)
            if col is None:
                raise HandoffError(f"「{p['name']}」没有「{column}」这一栏，有：" + "、".join(c.get("name", "") for c in cols))
        else:
            col = next((c for c in cols if not any(w in (c.get("name") or "") for w in DONE_WORDS)), cols[0])
        bad = problems(f"{title}\n\n{description}")
        if bad:
            raise HandoffError("这段卡片文字不能给队友看，改了再拟：\n- " + "\n- ".join(bad))
        with self._locked() as data:
            hid = f"P{data['next']}"
            data["next"] += 1
            item = {"id": hid, "state": "proposed", "projectId": p["id"], "projectName": p["name"],
                    "column": col.get("id"), "columnName": col.get("name", ""), "title": title,
                    "description": description, "assignee": member, "due": due, "reason": reason.strip(),
                    "batch": (batch or "").strip() or None,
                    # Whom the user may switch to in the app.
                    "candidates": [{"id": m["id"], "name": m.get("name") or m["id"]} for m in members
                                   if m.get("projectRole") != "viewer"],
                    "createdAt": time.time()}
            data["items"].append(item)
        return item

    @staticmethod
    def _find_project(orbit: OrbitClient, wanted: str) -> dict:
        projects = [p for p in orbit.call("list_projects", {}).get("projects") or [] if not p.get("archived")]
        exact = [p for p in projects if wanted in (p.get("id"), p.get("name"))]
        hits = exact or [p for p in projects if wanted.lower() in (p.get("name") or "").lower()]
        if len(hits) != 1:
            names = "、".join(p.get("name", "") for p in (hits or projects))
            raise HandoffError(f"项目「{wanted}」{'对不上' if not hits else '有好几个'}，有：{names}")
        return hits[0]

    @staticmethod
    def _find_member(members: list, wanted: str) -> dict:
        w = wanted.strip().lower()

        def keys(m):
            return [(m.get("id") or "").lower(), (m.get("name") or "").lower(), (m.get("email") or "").lower()]
        exact = [m for m in members if w in keys(m)]
        hits = exact or [m for m in members if w and w in (m.get("name") or "").lower()]
        if len(hits) != 1:
            names = "、".join(m.get("name", "") for m in (hits or members))
            raise HandoffError(f"这个项目里{'没有' if not hits else '有好几个'}「{wanted}」，成员有：{names}")
        return {"id": hits[0]["id"], "name": hits[0].get("name") or hits[0]["id"]}

    def template(self, project: str) -> str:
        """The project's card template (if the team set one), to fill in per card."""
        orbit = self._orbit()
        p = self._find_project(orbit, project)
        board = orbit.call("get_board", {"projectId": p["id"]})
        return ((board.get("project") or {}).get("cardTemplate") or "").strip()

    # --- the user: 建卡 / 不建 ------------------------------------------------------
    def confirm(self, hid: str, assignee: str | None = None, why: str = "") -> dict:
        """Create the card (idempotent: a draft that already became a card is returned as is).
        assignee + why: the user switched the person in the app; the reason goes to Orbit."""
        with self._locked() as data:
            item = next((h for h in data["items"] if h["id"] == hid), None)
            if item is None:
                raise HandoffError(f"没有草稿 {hid}")
            if item["state"] in ("created", "done"):
                return item
            if item["state"] != "proposed":
                raise HandoffError(f"{hid} 已经不建了")
            orbit = self._orbit()
            if assignee and assignee != item["assignee"]["id"]:
                chosen = next((c for c in item.get("candidates") or [] if c["id"] == assignee), None)
                if chosen is None:
                    raise HandoffError("这个人不在项目里")
                if not why.strip():
                    raise HandoffError("换人要写一句为什么")
                item["override"] = {"from": item["assignee"], "to": chosen, "why": why.strip()}
                item["assignee"] = chosen
            args = {"projectId": item["projectId"], "column": item["column"], "title": item["title"],
                    "description": item["description"] or item["title"]}
            if item.get("due"):
                args["due"] = item["due"]
            card = orbit.call("create_card", args)["card"]
            item.update(state="created", cardId=card["id"], url=f"{orbit.url}/t/{card['id']}", confirmedAt=time.time())
            # Assign AFTER creating: Orbit notifies the person on update_card, not at creation.
            try:
                ov = item.get("override")
                reason = f"改派：{ov['why']}" if ov else item.get("reason") or ""
                args = {"cardId": card["id"], "assignees": [item["assignee"]["id"]]}
                if reason:
                    args["assignReason"] = reason[:300]
                orbit.call("update_card", args)
            except Exception as e:                # the card exists; say so instead of failing
                item["assignError"] = str(e)[:200]
            return item

    def confirm_batch(self, batch: str) -> list[dict]:
        """Every draft still waiting in one batch becomes a card."""
        ids = [h["id"] for h in self.list(1000)[::-1] if h.get("batch") == batch and h["state"] == "proposed"]
        if not ids:
            raise HandoffError(f"批次 {batch} 里没有待建的卡")
        return [self.confirm(i) for i in ids]

    def drop(self, hid: str) -> dict:
        with self._locked() as data:
            item = next((h for h in data["items"] if h["id"] == hid), None)
            if item is None:
                raise HandoffError(f"没有草稿 {hid}")
            if item["state"] == "proposed":
                item.update(state="dropped", droppedAt=time.time())
            return item

    # --- server: watch the cards ------------------------------------------------
    def poll(self, notify: Callable[[str, str], None]) -> int:
        """Cards made from drafts that reached a done column: mark them and tell the user once.
        notify(text, event_id). Returns how many finished this time."""
        open_items = [h for h in self.list(1000) if h["state"] == "created"]
        if not open_items or self.orbit_factory(self.cfg) is None:
            return 0
        orbit = self._orbit()
        finished = []
        for h in open_items:
            try:
                col = (orbit.call("get_card", {"cardId": h["cardId"]}).get("card") or {}).get("column") or {}
            except Exception:
                continue                          # deleted card, network: try again next round
            if any(w in (col.get("name") or "") for w in DONE_WORDS):
                finished.append(h["id"])
        if not finished:
            return 0
        with self._locked() as data:
            for h in data["items"]:
                if h["id"] in finished and h["state"] == "created":
                    h.update(state="done", doneAt=time.time())
                    notify(f"✅ {h['assignee']['name']} 把「{h['title']}」做完了（{h['projectName']}）\n{h['url']}",
                           f"handoff-{h['id']}-done")
        return len(finished)
