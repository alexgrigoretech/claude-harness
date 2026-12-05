"""Require folder-routed GitHub CLI calls when account routing is configured."""

from _common import command_calls_allowed, command_override_note, installed_tool, load_machine
from shell_read import UnreadInvocation, after_find_exec, executable_spelling, invocations, unread_option_value


OVERRIDE = "plain-gh-ok"
TOKEN_NAMES = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"}
EXEMPT_COMMANDS = {"auth", "help", "version", "completion", "config", "alias", "extension"}
EXEMPT_FLAGS = {"--help", "-h", "--version"}
NON_LAUNCHERS = {"apt", "apt-get", "brew", "gh", "git", "ls", "py", "python", "python3", "scoop", "winget"}
PATH_LAUNCHERS = {"coproc", "docker", "podman", "start", "start-process", "xargs"}


def installed_ghx(home):
    machine = load_machine(home) or {}
    accounts = machine.get("gh_accounts")
    if not isinstance(accounts, dict) or not accounts:
        return None
    return installed_tool(home, "tools/ghx.py")


def has_token_prefix(prefix_assignments):
    """Return whether the reader's prefix assignment words specify a GitHub token."""
    return any(word.partition("=")[0] in TOKEN_NAMES for word in prefix_assignments)


def unread_gh(record):
    head = record.call.head
    if executable_spelling(record.word) not in {"gh", "gh.exe"}:
        return False
    if head == "find":
        return after_find_exec(record)
    if head in NON_LAUNCHERS:
        return False
    if "/" in record.word or "\\" in record.word:
        return (not head or head in PATH_LAUNCHERS) and not unread_option_value(record)
    return True


def refused_calls(records):
    for call in records:
        if isinstance(call, UnreadInvocation):
            if not unread_gh(call):
                continue
            call = call.call
        if call.remote or call.words[0] != "gh" or has_token_prefix(call.prefix_assignments):
            continue
        arguments = call.words[1:]
        auth_switch = arguments[:2] == ["auth", "switch"]
        if arguments and (auth_switch or arguments[0] not in EXEMPT_COMMANDS) and EXEMPT_FLAGS.isdisjoint(arguments):
            yield call.arguments, auth_switch


def refusal(ghx, calls):
    message = (
        "gh-account-guard: blocked a plain gh call. Plain gh acts as whichever account is active "
        "on this machine; ghx.py uses the account that belongs to the folder.\n"
    )
    replacements = [arguments for arguments, auth_switch in calls if not auth_switch]
    if replacements:
        message += "Run instead:\n" + "".join(f'  python "{ghx}" {arguments}\n' for arguments in replacements)
    if any(auth_switch for _, auth_switch in calls):
        message += (
            "gh auth switch changes the active account for every session on this machine. Do not switch; "
            f'run the gh command you need as python "{ghx}" --user <login> <gh arguments>.\n'
        )
    message += (
        "Keep the rest of the command as it was. For another account add --user <login> right "
        "after ghx.py. "
    )
    return message + command_override_note("plain gh", OVERRIDE)


def check(command, tool_name, payload, home):
    ghx = installed_ghx(home)
    if not ghx:
        return None
    shell = invocations(command, tool_name, names={"gh"}, prune_unmatched=True, skip_nested=has_token_prefix)
    calls = list(refused_calls(shell.records))
    if command_calls_allowed(
        home, payload, shell.comments, OVERRIDE, "plain-gh-log.jsonl", [arguments for arguments, _ in calls],
    ):
        return None
    return refusal(ghx, calls)
