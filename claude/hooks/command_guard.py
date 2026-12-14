"""Run the shell command policies in one hook process."""

import re
import sys

from _common import hooks_home, read_payload


POLICIES = tuple((module, re.compile(pattern, re.I)) for module, pattern in (
    ("gh_account_guard", r"\bgh\b"),
    ("codex_run_guard", r"\bcodex\b"),
    (
        "browser_guard",
        r"\b(?:chrome|msedge|google[- ]chrome(?:-stable)?|chromium(?:-browser)?|"
        r"microsoft(?:-|[\\\x60]? )edge(?:-stable)?)\b",
    ),
    (
        "heredoc_write_guard",
        r"""<<|@['"][ \t]*\r?\n|\bnode(?:\.exe)?\b[^\r\n]*?[ \t]+-e\b|"""
        r"""\b(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?\b[^\r\n]*?[ \t]+-c[ \t]*"""
        r"""(?:"(?:[\\`][^\r\n]|[^"\\`\r\n])*[\\`]?|'[^'\r\n]*)\r?\n""",
    ),
    ("default_branch_commit_guard", r"\bgit\b[\s\S]*\bcommit\b"),
))
CANDIDATE = re.compile("|".join(pattern.pattern for _, pattern in POLICIES), re.I)


def run_policies(command, tool_name, payload, home):
    refusals = []
    for module, pattern in POLICIES:
        if not pattern.search(command):
            continue
        try:
            refusal = __import__(module).check(command, tool_name, payload, home)
            if refusal:
                refusals.append(refusal.rstrip("\n"))
        except Exception as error:
            sys.stderr.write(f"command_guard: {module} internal error {type(error).__name__}\n")
    if not refusals:
        return 0
    sys.stderr.write("\n\n".join(refusals) + "\n")
    return 2


def main():
    payload = read_payload()
    if not isinstance(payload, dict) or payload.get("tool_name") not in ("Bash", "PowerShell"):
        return 0
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not CANDIDATE.search(command):
        return 0
    return run_policies(command, payload["tool_name"], payload, hooks_home())


if __name__ == "__main__":
    raise SystemExit(main())
