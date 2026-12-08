#!/usr/bin/env python3
"""Claude Code PreToolUse hook: stop "red" actions before they run.

hanxin lets you drive Claude Code on your Mac from your phone, with permissions
bypassed so it can work while you are away. A few actions must always come back to
you first: pushing code, deploying to production, publishing packages, sending email
or messages on your behalf, writing to payment systems, deleting your home folder.
They are blocked here, in code, instead of trusting the model to remember a rule.

How it is wired: every `claude -p` hanxin starts gets
    --settings '{"hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [<this script>]}]}}'
so the hook applies in whatever folder the conversation or task runs.

Contract (Claude Code hooks): the tool call arrives as JSON on stdin. Exit code 2
blocks the call and stderr is shown to the model, so it can tell you what it wanted
to do. Exit code 0 lets the call through.

Approval: the blocked call is written to HANXIN_BLOCK_FILE. When you tap "Approve"
in the app (or send "/approve"), hanxin runs the next turn with HANXIN_APPROVED_KEY
set to exactly that call; only that identical call passes, once.

This is a speed bump, not a sandbox: a determined command can be rewritten to dodge
a regex. It stops honest mistakes and prompt-injected commands that use the obvious forms.

Must run on the macOS system Python 3.9: lazy annotations, no 3.10+ syntax.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

APPROVED_ENV = "HANXIN_APPROVED_KEY"
BLOCK_FILE_ENV = "HANXIN_BLOCK_FILE"


def block_file() -> Path:
    """Where the last blocked call is recorded (per task, or the main conversation's)."""
    explicit = os.environ.get(BLOCK_FILE_ENV)
    if explicit:
        return Path(explicit)
    home = Path(os.environ.get("HANXIN_HOME") or (Path.home() / ".hanxin")).expanduser()
    return home / "state" / "last_block.json"


# (pattern, reason). Matched case-insensitively against the full Bash command.
BASH_RULES: list = [
    # `push` must be git's subcommand; global options such as `-C repo` may sit in between.
    (r"\bgit(\s+-[Cc]\s+\S+|\s+--?[\w-]+(=\S+)?)*\s+push\b", "git push (publishing code)"),
    (r"\bgh\s+pr\s+merge\b", "merging a pull request"),
    (r"\bgh\s+repo\s+(delete|archive)\b", "deleting / archiving a GitHub repository"),
    (r"\bgh\s+release\s+create\b", "publishing a GitHub release"),
    (r"\bvercel\b[^\n|;&]*(--prod\b|\bpromote\b)", "Vercel production deploy"),
    (r"\bwrangler\b[^\n|;&]*\b(deploy|publish)\b", "Cloudflare deploy"),
    (r"\bnetlify\b[^\n|;&]*\bdeploy\b[^\n|;&]*--prod\b", "Netlify production deploy"),
    (r"\bfirebase\b[^\n|;&]*\bdeploy\b", "Firebase deploy"),
    (r"\bflyctl?\b[^\n|;&]*\bdeploy\b", "Fly.io deploy"),
    (r"\b(npm|pnpm|yarn)\b[^\n|;&]*\bpublish\b", "publishing a package"),
    (r"\btwine\s+upload\b", "publishing a Python package"),
    (r"\bcargo\s+publish\b", "publishing a crate"),
    (r"api\.sendgrid\.com/v3/mail/send", "sending email (SendGrid)"),
    (r"api\.resend\.com/emails", "sending email (Resend)"),
    (r"\bcurl\b[^\n]*api\.stripe\.com[^\n]*(-X\s*(POST|DELETE)|\s-d\s|--data)", "Stripe write"),
    (r"\bstripe\b\s+[^\n]*\b(create|update|delete|refund|cancel)\b", "Stripe CLI write"),
    (r"\brm\s+-[a-z]*r[a-z]*\s+(/|~|\$HOME)(\s|/?$)", "deleting the root or home folder"),
]

# MCP tools that send or publish on your behalf, by tool name (mcp__<server>__<tool>).
BLOCKED_TOOLS: list = [
    (r"^mcp__.*__(send_message|send_email|send_mail|send)$", "sending a message / email"),
    (r"^mcp__.*__(reply|forward)$", "replying / forwarding a message"),
    (r"^mcp__.*__\w*publish\w*$", "publishing a post"),
    (r"^mcp__.*__request_promote$", "production release"),
    (r"^mcp__.*__apply_migration$", "changing a production database schema"),
]


def check(tool_name: str, tool_input: dict) -> str | None:
    """Return a reason if the call must be blocked, else None."""
    for pattern, reason in BLOCKED_TOOLS:
        if re.search(pattern, tool_name):
            return reason
    if tool_name == "Bash":
        command = str(tool_input.get("command", ""))
        for pattern, reason in BASH_RULES:
            if re.search(pattern, command, re.IGNORECASE):
                return reason
    return None


def block_key(tool_name: str, tool_input: dict) -> str:
    """Identity of one call: "Bash:<exact command>", or the MCP tool name plus its input.

    Approval is matched on this exact string, so a reworded command needs a new approval.
    """
    if tool_name == "Bash":
        return "Bash:" + str(tool_input.get("command", ""))
    return tool_name + ":" + json.dumps(tool_input, sort_keys=True, ensure_ascii=False)


def record_block(reason: str, key: str, source: str, path: Path | None = None) -> None:
    """Remember the last blocked call for the approval flow."""
    path = path or block_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"reason": reason, "key": key, "source": source, "time": time.time()},
                               ensure_ascii=False))


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0  # Not our business to break tool calls on malformed input.
    if not isinstance(payload, dict):
        return 0
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    reason = check(tool_name, tool_input)
    if reason is None:
        return 0
    key = block_key(tool_name, tool_input)
    if os.environ.get(APPROVED_ENV) == key:
        return 0  # The user approved exactly this call from the phone.
    record_block(reason, key, "claude")
    print(f"Blocked by hanxin: {reason}. This kind of action needs the user's own approval. "
          "Do not work around it with a different command: stop, tell the user exactly what you "
          "wanted to run and why. They can approve this exact call from the hanxin app.",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
