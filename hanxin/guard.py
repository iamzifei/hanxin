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
set to exactly that call and a one-use ticket file (HANXIN_APPROVAL_FILE); only that
identical call passes, and only once. The model itself cannot approve: reading Han Xin's
token or editing its task ledger is blocked here too.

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
# One-use ticket: the approved call passes only while this file exists, and passing deletes
# it. So the same call retried later in the turn is blocked again ("once" really means once).
APPROVAL_FILE_ENV = "HANXIN_APPROVAL_FILE"
BLOCK_FILE_ENV = "HANXIN_BLOCK_FILE"


def block_file() -> Path:
    """Where the last blocked call is recorded (per task, or the main conversation's)."""
    explicit = os.environ.get(BLOCK_FILE_ENV)
    if explicit:
        return Path(explicit)
    home = Path(os.environ.get("HANXIN_HOME") or (Path.home() / ".hanxin")).expanduser()
    return home / "state" / "last_block.json"


# Han Xin's token, task ledger, notification store and approval records. Uploads, attachments
# and the chat transcript under state/ stay readable (images the user sends live there).
PROTECTED_FILES = (r"(config\.json|pair\.html|state/(tasks\.db|events\.db|last_block\.json|approval"
                   r"|tasks/\d+/(last_block\.json|approval)))")
HARD_REASON = "touching Han Xin's own token, task ledger or approvals"


def protected_pattern() -> str:
    """Han Xin's files under the default ~/.hanxin and under HANXIN_HOME, wherever that is."""
    homes = [r"\.hanxin/"]
    if os.environ.get("HANXIN_HOME"):
        homes.append(re.escape(os.environ["HANXIN_HOME"].rstrip("/")) + "/")
    return "(" + "|".join(homes) + ")" + PROTECTED_FILES


def hard_check(tool_name: str, tool_input: dict) -> str | None:
    """Calls that are blocked and can NOT be approved: reading Han Xin's token, editing its
    ledger or approval records, showing the pairing link, uninstalling. If the model could do
    these, it could approve its own blocked actions; there is no Approve button for them."""
    pattern = protected_pattern()
    path = str(tool_input.get("file_path") or tool_input.get("path") or tool_input.get("notebook_path") or "")
    if path and re.search(pattern, path):
        return HARD_REASON
    if tool_name == "Bash":
        command = str(tool_input.get("command", ""))
        if re.search(pattern, command) or re.search(r"\bhanxin\s+(pair|uninstall)\b", command):
            return HARD_REASON
    return None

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
    (r"\bcurl\b(?=[^\n]*api\.stripe\.com)(?=[^\n]*(-X\s*(POST|DELETE)|--request\s+(POST|DELETE)|\s-d\s|--data))",
     "Stripe write"),
    (r"\bstripe\b\s+[^\n]*\b(create|update|delete|refund|cancel)\b", "Stripe CLI write"),
    (r"\brm\s+(-[a-zA-Z-]+\s+)*-[a-zA-Z]*[rR][a-zA-Z]*\s+(-[a-zA-Z-]+\s+)*[\"']?(/|~|\$HOME|\$\{HOME\})/?\*?[\"']?(\s|;|&|\||$)",
     "deleting the root or home folder"),
    (r"\bgh\s+api\b[^\n]*/merge\b", "merging a pull request"),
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
    hard = hard_check(tool_name, tool_input)
    if hard:
        return hard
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


def use_ticket() -> bool:
    """Consume the one-use approval ticket. True if it was there (this call may pass)."""
    ticket = os.environ.get(APPROVAL_FILE_ENV)
    if not ticket:
        return False
    try:
        os.unlink(ticket)          # atomic: of two racing calls only one succeeds
        return True
    except OSError:
        return False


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
    if hard_check(tool_name, tool_input):
        # Not recorded, so there is nothing to approve: no Approve button, no env key opens it.
        print(f"Blocked by hanxin: {reason}. This can't be approved; Han Xin's own files are off limits. "
              "Do not try another way.", file=sys.stderr)
        return 2
    key = block_key(tool_name, tool_input)
    if os.environ.get(APPROVED_ENV) == key and use_ticket():
        return 0  # The user approved exactly this call from the phone (and it is now used up).
    try:
        record_block(reason, key, "claude")
    except OSError:
        pass       # never fail open: without the record it cannot be approved, but it is blocked
    print(f"Blocked by hanxin: {reason}. This kind of action needs the user's own approval. "
          "Do not work around it with a different command: stop, tell the user exactly what you "
          "wanted to run and why. They can approve this exact call from the hanxin app.",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:      # a crash must never let a call through: exit 2 blocks it
        print(f"hanxin guard error ({e!r}); blocked to be safe.", file=sys.stderr)
        sys.exit(2)
