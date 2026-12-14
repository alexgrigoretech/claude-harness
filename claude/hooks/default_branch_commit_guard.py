"""Require a branch before committing on the default branch of origin."""

import os
import re
from itertools import count

from _common import append_jsonl, command_calls_allowed, command_override_note, utc_timestamp
from destructive_guard import (
    CHECKOUT_PATH_OPTIONS, COMMIT_VALUE_OPTIONS, LOCATION_PUSH_COMMANDS, LOCATION_STACK_COMMANDS, GitFailure, NotRepository,
    amend_locations_match, bash_group_counts, changed_directory, checkout_path_exists, directory_target, git_arguments,
    git_output, git_run, push_directory_target, ref_exists, resolve_amend_location, resolves_to_commit, split_at_separator,
)
from shell_read import invocations, mask_substitutions, segments, short_flag, without_heredocs


OVERRIDE = "commit-on-default-ok"
LONG = "-" * 2
UNCHANGED = object()
DIRECTORY_COMMANDS = {"cd", "set-location", "sl", "chdir"}
SWITCH_FLAGS = CHECKOUT_PATH_OPTIONS | {
    LONG + name for name in ("force", "merge", "track", "no-track", "guess", "no-guess", "discard-changes")
}


def preview(args):
    words = iter(args)
    for word in words:
        if word == LONG:
            break
        if word in ("-h", LONG + "help", LONG + "dry-run"):
            return True
        if word.startswith(LONG):
            if "=" not in word and any(option.startswith(word) for option in COMMIT_VALUE_OPTIONS):
                next(words, None)
        elif word.startswith("-"):
            for index, flag in enumerate(word[1:], 1):
                if flag in "Su":
                    break
                if flag in "FmcCt":
                    if index == len(word) - 1:
                        next(words, None)
                    break
    return False


def changes_branch(subcommand, args):
    if subcommand not in ("switch", "checkout", "branch"):
        return False
    options, paths = split_at_separator(args)
    if "-h" in options or LONG + "help" in options:
        return False
    if subcommand == "branch":
        return any(short_flag(word, "m") or short_flag(word, "M") or word == LONG + "move" for word in options)
    return not (subcommand == "checkout" and paths)


def switch_target(subcommand, args, default, cwd, options):
    if subcommand == "branch":
        return None
    short = r"-[qfmt]*([cC])(.*)" if subcommand == "switch" else r"-[qfmt]*([bB])(.*)"
    create = {LONG + "orphan"}
    if subcommand == "switch":
        create.update((LONG + "create", LONG + "force-create"))
    target = None
    require_new = False
    operands = []
    words = iter(args)
    for word in words:
        name, equals, value = word.partition("=")
        if match := re.fullmatch(short, word):
            require_new = match[1] in ("c", "b")
            branch = match[2] or next(words, None)
        elif name in create:
            require_new = name == LONG + "create"
            branch = value if equals else next(words, None)
        elif word in SWITCH_FLAGS or re.fullmatch(r"-[qfmt]+", word):
            continue
        elif word.startswith("-"):
            return None
        else:
            operands.append(word)
            continue
        if target is not None or not branch or branch.startswith("-"):
            return None
        target = branch
    try:
        if target is not None:
            if len(operands) > 1:
                return None
            if require_new and ref_exists(cwd, "refs/heads/" + target, options):
                return UNCHANGED
            return target
        if len(operands) != 1:
            return None
        branch = operands[0]
        if subcommand == "checkout" and branch != default:
            if not ref_exists(cwd, "refs/heads/" + branch, options):
                if resolves_to_commit(branch, cwd, options):
                    return None
                return UNCHANGED if checkout_path_exists(branch, cwd) else None
    except (GitFailure, NotRepository):
        return None
    return branch


def git_calls(shell, command, tool_name, cwd):
    # Match the reader's outer scope so substitutions cannot change the directory or supply a commit.
    source = without_heredocs(command) if tool_name == "Bash" else command
    scope = mask_substitutions(source, tool_name, {}, count())
    calls = {call.context.offset: call for call in shell.calls if not call.remote and call.context.scope == scope}
    stack = []
    groups = []
    closes = 0
    for offset, segment in segments(scope, tool_name, with_offsets=True):
        if tool_name == "Bash":
            for _ in range(min(closes, len(groups))):
                cwd, stack = groups.pop()
            opens, closes = bash_group_counts(segment, offset, ())
            groups.extend((cwd, stack.copy()) for _ in range(opens))
        call = calls.get(offset)
        if not call:
            continue
        words = call.words
        name = words[0]
        if name == "git":
            arguments, directory, options = git_arguments(words, cwd)
            if arguments:
                yield call.arguments, arguments, directory, tuple(options)
        elif name in DIRECTORY_COMMANDS:
            cwd = changed_directory(directory_target(words), cwd, False)
        elif name in LOCATION_PUSH_COMMANDS:
            target = push_directory_target(words, tool_name)
            destination = changed_directory(target, cwd, False)
            if destination is None:
                stack.clear()
            else:
                stack.append(cwd)
            cwd = destination
        elif stack and (len(words) == 1 or (tool_name == "Bash" and words[1:] == [LONG])):
            cwd = stack.pop()
        else:
            stack.clear()
            cwd = None


def default_branch(cwd, options):
    try:
        root = git_output(cwd, ["rev-parse", LONG + "show-toplevel"], options)
        symbolic = ["symbolic-ref", "-q"]
        head = git_run(cwd, [*symbolic, "HEAD"], options)
        if head.returncode == 1:
            branch = None
        elif head.returncode == 0 and head.stdout.startswith("refs/heads/"):
            branch = head.stdout.strip().removeprefix("refs/heads/")
        else:
            return None
        default = git_output(cwd, [*symbolic, "refs/remotes/origin/HEAD"], options)
        config = git_run(cwd, ["config", LONG + "get", "harness.commitOnDefault"], options)
    except (GitFailure, NotRepository):
        return None
    # Git returns 1 for an unset key.
    if config.returncode not in (0, 1) or config.stdout.strip().lower() == "allow":
        return None
    if root and default.startswith("refs/remotes/origin/"):
        return root, branch, default.removeprefix("refs/remotes/origin/")
    return None


def effective_branch(location, branch, default, changes, resolved):
    if not changes:
        return branch
    current = resolve_amend_location(location, resolved)
    if current is None:
        return None
    for prior, subcommand, args in reversed(changes):
        previous = resolve_amend_location(prior, resolved)
        if previous is None:
            return None
        if amend_locations_match(previous, current, False):
            target = switch_target(subcommand, args, default, *prior)
            if target is not UNCHANGED:
                return target
    return branch


def refused_calls(invoked):
    changes = []
    resolved = {}
    for call, arguments, cwd, options in invoked:
        subcommand, *args = arguments
        location = (cwd, options) if cwd is not None else None
        if changes_branch(subcommand, args):
            changes.append((location, subcommand, args))
        if subcommand != "commit" or preview(args) or cwd is None:
            continue
        repository = default_branch(cwd, options)
        if not repository:
            continue
        root, branch, default = repository
        if effective_branch(location, branch, default, changes, resolved) == default:
            yield call, (root, default)


def log_refusal(home, payload, tool_name, calls):
    session = payload.get("session_id")
    try:
        append_jsonl(home / ".claude" / "commit-on-default-refused.jsonl", {
            "timestamp": utc_timestamp(),
            "cwd": payload.get("cwd") or os.getcwd(),
            "session": session if isinstance(session, str) else None,
            "tool": tool_name,
            "calls": calls,
        })
    except Exception:
        pass


def check(command, tool_name, payload, home):
    try:
        names = {"git"} | DIRECTORY_COMMANDS | LOCATION_STACK_COMMANDS
        shell = invocations(command, tool_name, names=names, skip_nested=lambda _: True)
        invoked = git_calls(shell, command, tool_name, payload.get("cwd") or os.getcwd())
        refused = list(refused_calls(invoked))
        calls = [call for call, _ in refused]
        if command_calls_allowed(home, payload, shell.comments, OVERRIDE, "commit-on-default-log.jsonl", calls):
            return None
        log_refusal(home, payload, tool_name, calls)
        repositories = dict.fromkeys(repository for _, repository in refused)
        return (
            "default-branch-commit-guard: refused, this commit would land on the default branch.\n"
            + "".join(f"- {root}: on {branch}, the default branch of origin\n" for root, branch in repositories)
            + "Create a branch first, the staged work comes along: git switch -c <type>/<short-name>\n"
            "If this repository commits on its default branch on purpose, opt it out once: git config harness.commitOnDefault allow\n"
            + command_override_note("a commit on the default branch", OVERRIDE)
        )
    except Exception:
        return None
