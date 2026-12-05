"""Require the checked Codex runner for resumes and write sandboxes."""

from itertools import islice

from _common import command_calls_allowed, command_override_note, installed_tool
from shell_read import executable_spelling, invocations, local_invocations, unquote


OVERRIDE = "raw-codex-ok"
EXECUTABLES = {"codex", "codex.exe", "codex.cmd", "codex.ps1"}
VALUE_OPTIONS = {
    "-m", "--model", "-c", "--config", "-C", "--cd", "-p", "--profile", "-s", "--sandbox",
    "-a", "--ask-for-approval", "-i", "--image",
    "-o", "--output-last-message", "--output-schema", "--add-dir", "--color",
    "--enable", "--disable", "--remote", "--remote-auth-token-env", "--local-provider",
    "--thread-source", "--cyber-access-program",
}
HELP_FLAGS = {"--help", "-h", "--version"}
WRITE_MODES = {"workspace-write", "danger-full-access"}
WRITE_FLAGS = {"--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--yolo"}


def argument_fields(words):
    remaining = iter(enumerate(words))
    for index, word in remaining:
        option, equals, value = word.partition("=")
        if option in VALUE_OPTIONS:
            if not equals:
                _, value = next(remaining, (None, ""))
            yield index, option, value
        else:
            yield index, word, ""


def operands(words):
    for index, word, _ in argument_fields(words):
        if word == "--":
            yield from range(index + 1, len(words))
            return
        if word == "-" or not word.startswith("-"):
            yield index


def write_sandbox(words):
    for _, option, value in argument_fields(words):
        if option in WRITE_FLAGS:
            return True
        if option in {"-s", "--sandbox"} and unquote(value) in WRITE_MODES:
            return True
        if option in {"-c", "--config"}:
            key, _, setting = unquote(value).partition("=")
            if key.strip() == "sandbox_mode" and unquote(setting.strip()) in WRITE_MODES:
                return True
    return False


def refusal_kind(words):
    if not HELP_FLAGS.isdisjoint(words):
        return None
    index = next(operands(words), None)
    if index is None or words[index] not in {"exec", "e"}:
        return None
    arguments = words[index + 1:]
    if any(arguments[index] == "resume" for index in islice(operands(arguments), 2)):
        return "resume"
    return "exec" if write_sandbox(words) else None


def refusal(wrapper, kinds):
    message = (
        "codex-run-guard: blocked a direct codex exec. A direct run can exit 0 with nothing written when "
        "the quota runs out, and a direct resume falls back to an older model unless the model is named; "
        "codex_run.py checks the report file and the model.\nRun instead:\n"
    )
    if "exec" in kinds:
        message += f'  python "{wrapper}" exec --repo <repo> --prompt <brief file> --out <report file> --log <log file>\n'
    if "resume" in kinds:
        message += (
            f'  python "{wrapper}" resume <session id, or --last> --prompt <file> --out <file> --log <file>'
            "   (run it from the task's worktree; resume has no --repo)\n"
        )
    return message + command_override_note("a direct run", OVERRIDE)


def check(command, tool_name, payload, home):
    wrapper = installed_tool(home, "tools/codex_run.py")
    if not wrapper:
        return None
    shell = invocations(command, tool_name, names={"codex"}, prune_unmatched=True)
    calls = []
    kinds = set()
    for call in local_invocations(shell):
        if executable_spelling(call.word) in EXECUTABLES and (kind := refusal_kind(call.words[1:])):
            calls.append(call.arguments)
            kinds.add(kind)
    if command_calls_allowed(home, payload, shell.comments, OVERRIDE, "raw-codex-log.jsonl", calls):
        return None
    return refusal(wrapper, kinds)
