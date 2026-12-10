"""Require measured confirmation counts before destructive shell commands run.

DESTRUCTIVE_GUARD_TEMP_ROOTS is meant for the test suite; in a real session it replaces the temp exemption (empty means no exemption), and both configured and default temp roots ignore relative paths, drive or filesystem roots, the home folder and its ancestors; a home folder inside a temp root drops that root so the guard asks for counts there.
"""

import os
import re
import sys
from collections import namedtuple

from _common import read_payload


AMEND_PATTERN = r"\bgit\b[\s\S]*\bcommit\b[\s\S]*--am"
AMEND_CANDIDATE = re.compile(AMEND_PATTERN, re.I)
CANDIDATE = re.compile(
    r"\b(?:rm|ri|rd|rmdir|del|erase|Remove-Item)\b|"
    r"\bgit\b[\s\S]*\b(?:clean|reset|branch|push|checkout|restore|stash)\b|\bfind\b[\s\S]*\s-delete\b|"
    + AMEND_PATTERN, re.I
)
TOKENS = re.compile(r"confirm-(delete|discard|drop|overwrite)=(\S+)")
KINDS = ("delete", "discard", "drop", "overwrite")
DELETE_NAMES = {"rm", "ri", "rd", "rmdir", "del", "erase", "remove-item"}
GUARDED_NAMES = DELETE_NAMES | {"git"}
RM_SUBCOMMANDS = {
    "git", "docker", "podman", "npm", "pnpm", "yarn", "kubectl", "helm", "gh", "az", "aws",
    "gcloud", "dvc", "conda", "pip", "uv", "cargo", "brew", "apt", "apt-get",
    "gsutil", "rclone", "mc", "s3cmd", "hdfs", "hadoop", "databricks", "dbfs",
}
CHECKOUT_PATH_OPTIONS = {
    "-q", "--quiet", "--progress", "--no-progress", "--overlay", "--no-overlay",
    "--recurse-submodules", "--no-recurse-submodules", "--ignore-skip-worktree-bits",
}
CHECKOUT_EXPLICIT_PATH_OPTION = r"--force|-[qf]+"
CHECKOUT_CONFLICT_OPTIONS = {"--ours", "--theirs", "--merge", "-m"}
LOCATION_PUSH_COMMANDS = {"pushd", "push-location"}
LOCATION_POP_COMMANDS = {"popd", "pop-location"}
LOCATION_STACK_COMMANDS = LOCATION_PUSH_COMMANDS | LOCATION_POP_COMMANDS
BRANCH_NON_MOVE_OPTIONS = {
    "--all", "--remotes", "--list", "--show-current", "--verbose", "--contains",
    "--no-contains", "--merged", "--no-merged", "--points-at", "--format", "--sort",
    "--move", "--copy", "--edit-description", "--set-upstream-to", "--unset-upstream",
}
PUSH_BULK_OPTIONS = {"--all", "--branches", "--mirror", "--tags"}
PUSH_VALUE_OPTIONS = {"--repo", "--receive-pack", "--exec", "-o", "--push-option"}
GIT_CONTEXT_OPTIONS = {"-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"}
GIT_CONTEXT_FLAGS = {
    "--bare", "--no-replace-objects", "--literal-pathspecs", "--glob-pathspecs",
    "--noglob-pathspecs", "--icase-pathspecs",
}
AMEND_SHARED_REF_SUBCOMMANDS = {"push", "update-ref", "symbolic-ref"}
AMEND_INVALIDATING_SUBCOMMANDS = {
    "commit", "checkout", "switch", "reset", "merge", "rebase", "cherry-pick", "pull", "revert", "am",
} | AMEND_SHARED_REF_SUBCOMMANDS
COMMIT_VALUE_OPTIONS = {
    "--file", "--author", "--date", "--message", "--reedit-message", "--reuse-message", "--fixup",
    "--squash", "--trailer", "--template", "--cleanup", "--pathspec-from-file",
}
AMEND_OPTIONS = {"--am", "--ame", "--amen", "--amend"}
GIT_OPERAND_LIMIT = 12
PushPlan = namedtuple("PushPlan", "kinds remote changes ref_count prune bulk")
AmendInvalidations = namedtuple("AmendInvalidations", "locations resolved")
AmendLocation = namedtuple("AmendLocation", "worktree common_dir")


def __getattr__(name):
    if name == "segments":
        from shell_read import segments

        return segments
    raise AttributeError(name)


def resolve_target(target, cwd):
    if cwd is None or any(char in target for char in ("$", "%", "`")):
        return None
    target = os.path.expanduser(target)
    if os.name == "nt":
        target = re.sub(r"^/([a-zA-Z])(?:/|$)", lambda m: m[1].upper() + ":/", target)
    return os.path.realpath(os.path.join(cwd, target))


def safe_roots(candidates):
    roots = []
    home = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    for root in candidates:
        root = root.strip()
        if not root or not os.path.isabs(root):
            continue
        root = os.path.normcase(os.path.realpath(root))
        if os.path.dirname(root) == root:
            continue
        try:
            if os.path.commonpath([home, root]) == root:
                continue
        except ValueError:
            pass
        roots.append(root)
    return roots


def is_temp(target):
    import tempfile

    configured = os.environ.get("DESTRUCTIVE_GUARD_TEMP_ROOTS")
    if configured is not None:
        roots = configured.split(os.pathsep)
    else:
        roots = [tempfile.gettempdir()]
        if os.name != "nt":
            roots.append("/tmp")
        if os.environ.get("LOCALAPPDATA"):
            roots.append(os.path.join(os.environ["LOCALAPPDATA"], "Temp"))
    target = os.path.normcase(os.path.realpath(target))
    roots = safe_roots(roots)
    if target in roots or target in {os.path.join(root, "claude") for root in roots}:
        return False
    for root in roots:
        try:
            if os.path.commonpath([target, root]) == root:
                return True
        except ValueError:
            pass
    return False


def add_counts(left, right):
    if "unmeasured" in (left, right):
        return "unmeasured"
    total = 0
    capped = new = known = False
    for value in (left, right):
        text = str(value)
        new = new or text.endswith("new")
        text = "" if text == "new" else text.removesuffix(",new").removesuffix("+new")
        capped = capped or text.endswith("+")
        if text:
            known = True
            try:
                total += int(text.rstrip("+"))
            except ValueError:
                return "unmeasured"
    if capped:
        return f"{total}+" + (",new" if new else "")
    if new:
        return f"{total}+new" if known else "new"
    return total


def delete_targets(words, tool_name="Bash"):
    from shell_read import unquote

    name = words[0].lower()
    recursive = False
    targets = []
    literal = False
    for word in words[1:]:
        lower = word.lower()
        if literal:
            targets.append(word)
        elif word == "--":
            literal = True
        elif lower.startswith("-"):
            switch, _, value = word.partition(":")
            switch = switch.lower()
            if len(switch) >= 3 and "-whatif".startswith(switch):
                if not value or value.lower() in {"true", "$true"}:
                    return None
                continue
            if (len(switch) >= 2 and "-recurse".startswith(switch)) or (
                name == "rm" and tool_name == "Bash" and (
                    lower == "--recursive"
                    or (not word.startswith("--") and "r" in word[1:].lower())
                )
            ):
                recursive = True
            if switch in {"-path", "-literalpath"} and value:
                targets.append(unquote(value))
        elif (
            (name in {"rd", "rmdir"} and tool_name != "PowerShell")
            or (name in {"del", "erase"} and tool_name == "cmd")
        ) and lower in {"/s", "/q", "/f"}:
            recursive = recursive or lower == "/s"
        else:
            targets.append(word)
    return targets if recursive else None


def brace_targets(targets):
    expanded = []
    for target in targets:
        choices = [""]
        while target:
            opening = target.find("{")
            closing = target.find("}")
            if opening < 0:
                if closing >= 0:
                    return None
                choices = [choice + target for choice in choices]
                break
            if closing < opening or "{" in target[opening + 1:closing]:
                return None
            body = target[opening + 1:closing]
            parts = body.split(",") if "," in body else ["{" + body + "}"]
            choices = [choice + target[:opening] + part for choice in choices for part in parts]
            target = target[closing + 1:]
        expanded.extend(choices)
    return expanded


def measure_delete(targets, cwd, recursive_glob=False):
    import fnmatch
    import glob
    import time

    try:
        cap = int(os.environ.get("DESTRUCTIVE_GUARD_CAP", "20000"))
    except ValueError:
        cap = 20000
    if cap < 1:
        cap = 20000
    deadline = time.monotonic() + 1.0
    count = 0
    resolved = [resolve_target(target, cwd) for target in targets if target]
    if None in resolved:
        return "unmeasured", ", ".join(targets)
    paths = ", ".join(path.replace("\\", "/") for path in resolved)

    def walk_error(error):
        raise error

    try:
        for path in resolved:
            if is_temp(path):
                continue
            pattern = None
            if recursive_glob and glob.has_magic(path):
                directory, pattern = os.path.split(path)
                if glob.has_magic(directory):
                    return "unmeasured", paths
                matches = [directory]
            else:
                matches = glob.glob(path) if "*" in path or "?" in path else [path]
            for match in matches:
                if is_temp(match):
                    continue
                if os.path.isfile(match) or os.path.islink(match):
                    count += 1
                elif os.path.isdir(match):
                    for _, _, files in os.walk(match, followlinks=False, onerror=walk_error):
                        count += sum(fnmatch.fnmatch(name, pattern) for name in files) if pattern else len(files)
                        if count >= cap:
                            return f"{cap}+", paths
                        if time.monotonic() >= deadline:
                            return "unmeasured", paths
                if count >= cap:
                    return f"{cap}+", paths
                if time.monotonic() >= deadline:
                    return "unmeasured", paths
    except OSError:
        return "unmeasured", paths
    return count, paths


class GitFailure(Exception):
    pass


class NotRepository(Exception):
    pass


def git_run(cwd, arguments, git_options=()):
    import subprocess

    try:
        result = subprocess.run(
            ["git", *git_options, *arguments], cwd=cwd, capture_output=True, text=True,
            timeout=1.5, check=False,
        )
    except Exception as error:
        raise GitFailure() from error
    if result.returncode and "not a git repository" in result.stderr.lower():
        raise NotRepository()
    return result


def git_output(cwd, arguments, git_options=()):
    result = git_run(cwd, arguments, git_options)
    if result.returncode:
        raise GitFailure()
    return result.stdout.strip()


def require_repository(cwd, git_options):
    git_output(cwd, ["rev-parse", "--git-dir"], git_options)


def ref_exists(cwd, ref, git_options=()):
    result = git_run(cwd, ["show-ref", "--verify", "--quiet", ref], git_options)
    if result.returncode not in (0, 1):
        raise GitFailure()
    return result.returncode == 0


def has_flag(options, long_name, short_letter):
    from shell_read import short_flag

    return any(word == long_name or short_flag(word, short_letter) for word in options)


def split_at_separator(args):
    if "--" not in args:
        return args, None
    index = args.index("--")
    return args[:index], args[index + 1:]


def operands(arguments):
    options, paths = split_at_separator(arguments)
    return [word for word in options if not word.startswith("-")] + (paths or [])


def reset_counts(args, cwd, detail, git_options):
    refs = operands(args)
    ref = refs[0] if refs else "HEAD"
    try:
        count = len(git_output(cwd, ["diff", "--name-only", ref], git_options).splitlines())
    except (GitFailure, ValueError):
        count = "unmeasured"
    drop = 0
    if refs:
        try:
            branch = git_output(cwd, ["rev-parse", "--abbrev-ref", "HEAD"], git_options)
            excluded = [] if branch == "HEAD" else [f"--exclude={branch}"]
            drop = int(git_output(cwd, ["rev-list", "--count", "HEAD", "--not", ref]
                                  + excluded + ["--branches", "--remotes"], git_options))
        except (GitFailure, ValueError):
            drop = "unmeasured"
    return [
        ("discard", count, f"{detail}: changes {count} tracked files"),
        ("drop", drop, f"{detail}: leaves behind {drop} commits"),
    ]


def discard_count(paths, tree, cwd, detail, git_options):
    args = ["diff", "--name-only"] + (["HEAD"] if tree else []) + ["--", *paths]
    count = len(set(git_output(cwd, args, git_options).splitlines()))
    return [("discard", count, f"{detail}: discards uncommitted changes in {count} tracked files")]


def explicit_discard_count(paths, tree, cwd, detail, git_options):
    # With two operands, diff can compare paths even outside a repository.
    if len(paths) + tree == 2:
        require_repository(cwd, git_options)
    return discard_count(paths, tree, cwd, detail, git_options)


def checkout_operands(options, explicit_paths):
    return [word for word in options if word not in CHECKOUT_PATH_OPTIONS
            and (not explicit_paths or not re.fullmatch(CHECKOUT_EXPLICIT_PATH_OPTION, word))
            and word not in CHECKOUT_CONFLICT_OPTIONS and not word.startswith("--conflict=")]


def checkout_discards(operands, explicit_paths):
    if any(word.startswith("-") for word in operands):
        return False
    if explicit_paths is not None:
        return bool(explicit_paths) and len(operands) <= 1
    return bool(operands)


def checkout_path_exists(word, cwd):
    path = resolve_target(word, cwd)
    return path is not None and os.path.exists(path)


def resolves_to_commit(word, cwd, git_options):
    ref = git_run(cwd, ["rev-parse", "--verify", "--quiet", "--end-of-options",
                        word + "^{commit}"], git_options)
    if ref.returncode not in (0, 1):
        raise GitFailure()
    return ref.returncode == 0


def checkout_counts(operands, explicit_paths, cwd, detail, git_options):
    if explicit_paths is not None:
        return explicit_discard_count(explicit_paths, bool(operands), cwd, detail, git_options)
    if len(operands) > GIT_OPERAND_LIMIT:
        require_repository(cwd, git_options)
        return [("discard", "unmeasured", f"{detail}: discard unmeasured (more than {GIT_OPERAND_LIMIT} operands)")]
    if not os.path.isdir(cwd):
        raise GitFailure()
    first, *paths = operands
    if first.startswith(":"):
        return explicit_discard_count(operands, False, cwd, detail, git_options)
    if any(word.startswith(":") or any(char in word for char in "*?[") for word in operands):
        tree = resolves_to_commit(first, cwd, git_options)
        if tree and not paths:
            return []
        return discard_count(paths if tree else operands, tree, cwd, detail, git_options)
    first_is_path = checkout_path_exists(first, cwd)
    if not (paths or first_is_path) or not all(checkout_path_exists(path, cwd) for path in paths):
        return []
    if resolves_to_commit(first, cwd, git_options):
        return discard_count(paths, True, cwd, detail, git_options) if paths else []
    if first_is_path and not any(resolves_to_commit(path, cwd, git_options) for path in paths):
        return discard_count(operands, False, cwd, detail, git_options)
    return []


def restore_arguments(args):
    flags = set()
    paths = []
    short = {"S": "--staged", "W": "--worktree", "p": "--patch", "s": "--source"}
    words = iter(args)
    for word in words:
        if word == "--":
            paths.extend(words)
        elif word.startswith("--"):
            option = word.split("=", 1)[0]
            if option.startswith("--no-"):
                flags.discard("--" + option[5:])
            else:
                flags.add(option)
            if word in {"--source", "--pathspec-from-file", "--conflict"}:
                next(words, None)
        elif word.startswith("-") and word != "-":
            switches, source, attached = word[1:].partition("s")
            flags.update(short[switch] for switch in switches + source if switch in short)
            if source and not attached:
                next(words, None)
        else:
            paths.append(word)
    return flags, paths


def branch_delete(options):
    from shell_read import short_flag

    return any(short_flag(word, "D") for word in options) or (
        has_flag(options, "--delete", "d") and has_flag(options, "--force", "f")
    )


def branch_move_count(args, cwd, detail, git_options):
    branch, *refs = operands(args)
    ref = f"refs/heads/{branch}"
    count = 0
    if ref_exists(cwd, ref, git_options):
        start = refs[0] if refs else "HEAD"
        count = int(git_output(cwd, ["rev-list", "--count", ref, "--not", start,
                                     f"--exclude={branch}", "--branches", "--remotes"], git_options))
    return [("drop", count, f"{detail}: leaves behind {count} commits")]


def push_arguments(args):
    options = []
    names = []
    remote = None
    words = iter(args)
    for word in words:
        if word == "--":
            names.extend(words)
        elif word.startswith("-"):
            option, separator, value = word.partition("=")
            if option in PUSH_VALUE_OPTIONS:
                value = value if separator else next(words, None)
                if option == "--repo":
                    remote = value
            else:
                options.append(word)
        else:
            names.append(word)
    return options, remote, names


def push_forces(options):
    return has_flag(options, "--force", "f") or any(
        word == "--mirror" or word.split("=", 1)[0] == "--force-with-lease" for word in options
    )


def push_deletes(ref):
    return ref.startswith((":", "+:")) and ref not in {":", "+:"}


def push_plan(args, before_separator):
    if has_flag(before_separator, "--dry-run", "n"):
        return None
    options, option_remote, names = push_arguments(args)
    remote = names[0] if names else (option_remote or None)
    refs = names[1:]
    ref_count = len(refs)
    delete = has_flag(options, "--delete", "d")
    prune = "--prune" in options
    bulk = any(word in PUSH_BULK_OPTIONS for word in args)
    targets = [("drop" if delete or push_deletes(ref) else "overwrite", ref) for ref in refs]
    if delete or prune or any(kind == "drop" for kind, _ in targets):
        force = push_forces(options)
        changes = [(kind, ref) for kind, ref in targets if kind == "drop" or force or ref.startswith("+")]
        if force and not refs and not delete:
            changes.append(("overwrite", None))
        kinds = ["drop"]
        if any(kind == "overwrite" for kind, _ in changes):
            kinds.append("overwrite")
        return PushPlan(kinds, remote, changes, ref_count, prune, bulk and "overwrite" in kinds)
    if push_forces(args) or any(word.startswith("+") for word in args):
        changes = [("overwrite", ref) for ref in refs or [None]]
        return PushPlan(["overwrite"], remote, changes, ref_count, False, bulk)
    return None


def upstream_remote(cwd, git_options):
    upstream = git_run(cwd, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], git_options)
    if upstream.returncode and not any(text in upstream.stderr.lower() for text in (
        "no upstream configured", "no such branch", "head does not point to a branch",
    )):
        raise GitFailure()
    return upstream.stdout.strip().split("/", 1)[0] if not upstream.returncode else "origin"


def push_head(cwd, git_options, includes_drop):
    # Preserve the abbreviation for force-only pushes and the branch name for mixed pushes.
    result = git_run(cwd, ["rev-parse", "--symbolic-full-name", "HEAD", "--abbrev-ref", "HEAD"], git_options)
    names = result.stdout.splitlines()
    if result.returncode:
        if includes_drop and names == ["HEAD"]:
            return "HEAD"
        raise GitFailure()
    full, short = names
    return full.removeprefix("refs/heads/") if includes_drop else short


def bulk_overwrite(detail):
    return ("overwrite", "unmeasured", f"{detail}: every branch or tag on the remote can be rewritten")


def push_counts(plan, cwd, detail, git_options):
    if plan.ref_count > GIT_OPERAND_LIMIT:
        require_repository(cwd, git_options)
        return [(kind, "unmeasured", f"{detail}: {kind} unmeasured (more than {GIT_OPERAND_LIMIT} refs)")
                for kind in plan.kinds]
    changes = plan.changes
    results = []
    if plan.prune:
        results.append(("drop", "unmeasured", f"{detail}: every branch on the remote without a local branch is deleted"))
    if plan.bulk:
        results.append(bulk_overwrite(detail))
        changes = [change for change in changes if change[0] != "overwrite"]
    if not changes:
        require_repository(cwd, git_options)
        if not results:
            raise GitFailure()
        return results
    remote = plan.remote if plan.remote is not None else upstream_remote(cwd, git_options)
    return results + push_ref_counts(cwd, remote, changes, detail, git_options, "drop" in plan.kinds)


def push_ref_counts(cwd, remote, changes, detail, git_options, includes_drop):
    results = []
    head = None
    for kind, name in changes:
        refspec = "HEAD" if name is None else name
        refspec = refspec.removeprefix("+") if includes_drop else refspec.lstrip("+")
        src, separator, dst = refspec.partition(":")
        if not separator:
            dst = src
            if kind == "overwrite" and src == "HEAD":
                if head is None:
                    head = push_head(cwd, git_options, includes_drop)
                dst = head
                if name is None and not includes_drop:
                    src = head
        tracking = f"{remote}/{dst.removeprefix('refs/heads/')}"
        ref = f"refs/remotes/{tracking}"
        if not ref_exists(cwd, ref, git_options):
            count = "new"
            message = (f"unknown commits on {tracking}; "
                       f"run git fetch {remote} first if the branch might exist on the remote")
        else:
            exclude = ["--branches", f"--exclude={tracking}", "--remotes"] if kind == "drop" else [src]
            count = int(git_output(cwd, ["rev-list", "--count", ref, "--not", *exclude], git_options))
            message = (f"deletes {tracking}, dropping {count} commits found nowhere else" if kind == "drop"
                       else f"overwrites {count} commits on {tracking}")
        results.append((kind, count, f"{detail}: {message}"))
    return results


def git_arguments(words, cwd):
    arguments = words[1:]
    git_options = []
    while arguments:
        option = arguments[0]
        name, equals, _ = option.partition("=")
        if option == "-C" and len(arguments) >= 2:
            cwd = resolve_target(arguments[1], cwd)
            arguments = arguments[2:]
        elif option in GIT_CONTEXT_OPTIONS and len(arguments) >= 2:
            git_options.extend(arguments[:2])
            arguments = arguments[2:]
        elif option in GIT_CONTEXT_FLAGS or (equals and name in GIT_CONTEXT_OPTIONS):
            git_options.append(option)
            arguments = arguments[1:]
        elif option == "--super-prefix":
            arguments = arguments[2:]
        elif option.startswith("-"):
            arguments = arguments[1:]
        else:
            break
    return arguments, cwd, git_options


def commit_amends(args):
    words = iter(args)
    for word in words:
        if word == "--":
            break
        if word in AMEND_OPTIONS:
            return True
        if word.startswith("--"):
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


def amend_count(cwd, detail, git_options):
    head = git_run(cwd, ["rev-parse", "--verify", "--quiet", "HEAD"], git_options)
    if head.returncode == 1 and not head.stderr:
        refs = git_run(cwd, ["for-each-ref", "--format=%(refname)", "refs/heads"], git_options)
        if refs.returncode or refs.stderr:
            raise GitFailure()
        return [("overwrite", 0, f"{detail}: 0 (unborn HEAD)")]
    if head.returncode or not head.stdout.strip():
        raise GitFailure()
    refs = git_output(cwd, ["for-each-ref", "--sort=refname", "--contains", head.stdout.strip(),
                            "--format=%(refname)%09%(symref)%09%(HEAD)%09%(upstream)",
                            "refs/heads", "refs/remotes"], git_options)
    upstream = None
    tracking = []
    for line in refs.splitlines():
        ref, symref, current, tracked = (line + "\t\t\t").split("\t")[:4]
        if ref.startswith("refs/remotes/") and not (symref and ref.endswith("/HEAD")):
            tracking.append(ref)
        elif current == "*":
            upstream = tracked
    if not tracking:
        return [("overwrite", 0, f"{detail}: 0 remote tracking branches contain HEAD")]
    branch = (upstream if upstream in tracking else tracking[0]).removeprefix("refs/remotes/")
    return [("overwrite", 1, f"{detail}: amends a commit that is already on {branch}; "
                             "a pushed commit gets a follow-up commit instead")]


def git_kinds(subcommand, args, options, explicit_paths, *, strict=True, plan=None, allow_amend=True):
    from shell_read import short_flag

    kinds = []
    if subcommand == "clean":
        if not strict or (has_flag(options, "--force", "f") and not has_flag(options, "--dry-run", "n")):
            kinds = ["delete"]
    elif subcommand == "reset" and "--hard" in args:
        kinds = ["discard", "drop"] if operands(args) else ["discard"]
    elif subcommand == "checkout":
        if not strict or checkout_discards(options, explicit_paths):
            kinds = ["discard"]
    elif subcommand == "restore":
        if not strict:
            return ["discard"]
        flags, paths = restore_arguments(args)
        if (paths or "--pathspec-from-file" in flags) and "--patch" not in flags and (
            "--staged" not in flags or "--worktree" in flags
        ):
            kinds = ["discard"]
    elif subcommand == "stash" and args and args[0] in {"drop", "clear"}:
        kinds = ["drop"]
    elif subcommand == "branch":
        if branch_delete(options):
            kinds = ["drop"]
        elif has_flag(options, "--force", "f") and operands(args):
            if not any(
                word.split("=", 1)[0] in BRANCH_NON_MOVE_OPTIONS
                or any(short_flag(word, flag) for flag in "mMcCarlvu") for word in options
            ):
                kinds = ["drop"]
    elif subcommand == "push":
        plan = plan or push_plan(args, options)
        if plan:
            kinds = plan.kinds
    elif subcommand == "commit" and allow_amend and commit_amends(args):
        kinds = ["overwrite"]
    return kinds


def resolve_amend_location(location, resolved):
    if location is None:
        return None
    if location not in resolved:
        cwd, git_options = location
        resolved[location] = None
        try:
            result = git_run(cwd, ["rev-parse", "--show-toplevel", "--git-common-dir"], git_options)
        except (GitFailure, NotRepository):
            pass
        else:
            paths = result.stdout.splitlines()
            if not result.returncode and len(paths) == 2 and all(path.strip() for path in paths):
                worktree, common_dir = (os.path.normcase(os.path.realpath(os.path.join(cwd, path))) for path in paths)
                resolved[location] = AmendLocation(worktree, common_dir)
    return resolved[location]


def amend_locations_match(prior, current, shared_refs):
    if prior is None:
        return True
    if shared_refs:
        return prior.common_dir == current.common_dir
    return prior.worktree == current.worktree


def record_amend_invalidation(cwd, git_options, amend_invalidations, check_amend, shared_refs):
    location = (os.path.realpath(cwd), tuple(git_options)) if cwd is not None else None
    locations, resolved = amend_invalidations
    already_invalidated = False
    if check_amend and location is not None:
        current = resolve_amend_location(location, resolved)
        if current is None:
            already_invalidated = bool(locations)
        else:
            already_invalidated = any(amend_locations_match(resolve_amend_location(prior, resolved), current, shared)
                                      for prior, shared in locations)
    locations.add((location, shared_refs))
    return already_invalidated


def measure_git(words, cwd, remote=False, *, amend_invalidations=None, allow_amend=True, measure=True):
    from shell_read import short_flag

    arguments, cwd, git_options = git_arguments(words, None if remote else cwd)
    if not arguments:
        return []
    subcommand, *args = arguments
    subcommand = subcommand.lower()
    options, explicit_paths = split_at_separator(args)
    if subcommand == "checkout":
        options = checkout_operands(options, explicit_paths)
    plan = push_plan(args, options) if measure and subcommand == "push" else None
    kinds = []
    if measure and (subcommand != "push" or plan is not None):
        kinds = git_kinds(subcommand, args, options, explicit_paths, plan=plan, allow_amend=allow_amend)
    amend_invalidated = False
    if allow_amend and amend_invalidations is not None and subcommand in AMEND_INVALIDATING_SUBCOMMANDS:
        amend_invalidated = record_amend_invalidation(cwd, git_options, amend_invalidations,
                                                      check_amend=subcommand == "commit" and bool(kinds),
                                                      shared_refs=subcommand in AMEND_SHARED_REF_SUBCOMMANDS)
    if not kinds:
        return []
    detail = " ".join(words)
    if subcommand == "push" and plan.bulk and "drop" not in kinds:
        return [bulk_overwrite(detail)]
    if remote or cwd is None:
        if subcommand == "checkout" and explicit_paths is None:
            return []
        location = "target is remote" if remote else "working directory is unmeasured"
        return [(kind, "unmeasured", f"{detail}: {kind} unmeasured ({location})") for kind in kinds]
    try:
        if subcommand == "commit":
            if amend_invalidated:
                return [("overwrite", "unmeasured", f"{detail}: amend unmeasured "
                         "(an earlier command in the line changes HEAD or what is pushed)")]
            return amend_count(cwd, detail, git_options)
        if subcommand == "clean":
            flags = []
            for word in options:
                if word == "--force":
                    continue
                if short_flag(word, "f"):
                    word = "-" + word[1:].replace("f", "")
                    if word == "-":
                        continue
                flags.append(word)
            if explicit_paths is not None:
                flags.extend(["--", *explicit_paths])
            output = git_output(cwd, ["clean", "-n"] + flags, git_options)
            count = sum(line.startswith("Would remove") for line in output.splitlines())
            return [("delete", count, f"{detail}: {count} paths from git clean")]
        if subcommand == "reset":
            return reset_counts(args, cwd, detail, git_options)
        if subcommand == "checkout":
            return checkout_counts(options, explicit_paths, cwd, detail, git_options)
        if subcommand == "restore":
            flags, paths = restore_arguments(args)
            if "--pathspec-from-file" in flags:
                require_repository(cwd, git_options)
                raise GitFailure()
            tree = bool(flags & {"--source", "--staged"})
            return explicit_discard_count(paths, tree, cwd, detail, git_options)
        if subcommand == "stash":
            entries = git_output(cwd, ["stash", "list"], git_options).splitlines()
            count = len(entries) if args[0] == "clear" else int(bool(entries))
            return [("drop", count, f"{detail}: drops {count} stash entries")]
        if subcommand == "branch":
            if not branch_delete(options):
                return branch_move_count(args, cwd, detail, git_options)
            branches = [branch for branch in dict.fromkeys(operands(args))
                        if ref_exists(cwd, f"refs/heads/{branch}", git_options)]
            count = int(git_output(cwd, ["rev-list", "--count"]
                                   + [f"refs/heads/{branch}" for branch in branches] + ["--not"]
                                   + [f"--exclude={branch}" for branch in branches]
                                   + ["--branches", "--remotes"], git_options)) if branches else 0
            return [("drop", count, f"{detail}: drops {count} unique commits")]
        return push_counts(plan, cwd, detail, git_options)
    except NotRepository:
        return [(kind, 0, f"{detail}: 0 (not a repository)") for kind in kinds]
    except (GitFailure, ValueError):
        return [(kind, "unmeasured", f"{detail}: {kind} unmeasured") for kind in kinds]


def preserve_existing_targets(segment, targets, cwd, tool_name):
    from shell_read import command_words, leading_words, syntax_segment

    if "\\" not in segment:
        return targets
    syntax, _ = syntax_segment(segment, tool_name)
    words = command_words(syntax, posix=False, split_lists=tool_name != "Bash", keep_quotes=tool_name == "PowerShell")
    words = leading_words(words, tool_name)
    preserved = delete_targets(words, tool_name) if words else None
    if preserved is None or len(preserved) != len(targets):
        return targets
    result = []
    for target, alternative in zip(targets, preserved):
        path = resolve_target(target, cwd)
        literal_path = resolve_target(alternative, cwd)
        if (
            "\\" in alternative and path is not None and literal_path is not None
            and not os.path.exists(path) and os.path.exists(literal_path)
        ):
            target = alternative
        result.append(target)
    return result


def directory_target(words):
    from shell_read import unquote

    for word in words[1:]:
        if word.lower().startswith(("-path:", "-literalpath:")):
            return unquote(word.split(":", 1)[1])
        if not word.startswith("-"):
            return word
    return "~" if len(words) == 1 else "$unresolved"


def push_directory_target(words, tool_name):
    args = words[1:]
    if tool_name == "Bash" and args[:1] == ["--"]:
        args = args[1:]
    if len(args) == 1:
        word = args[0]
        if tool_name == "PowerShell" and word.lower().startswith(("-path:", "-literalpath:")):
            return directory_target(words) or None
        if not word.startswith("-") and (tool_name != "Bash" or not re.fullmatch(r"\+\d+", word)):
            return word or None
    elif len(args) == 2 and tool_name == "PowerShell" and args[0].lower() in {"-path", "-literalpath"}:
        return args[1] or None
    return None


def changed_directory(target, cwd, remote):
    if remote or target in (None, "-"):
        return None
    path = resolve_target(target, cwd)
    return path if path is not None and os.path.isdir(path) else None


def indirect_delete(words):
    from shell_read import command_name, leading_words, xargs_arguments

    if words[0] == "find":
        if "-delete" in words:
            return "find -delete", 0
        for index, word in enumerate(words[:-1]):
            if word in {"-exec", "-execdir"} and command_name(words[index + 1]) == "rm":
                return f"find {word} rm", index + 1
    if words[0] == "xargs":
        args = leading_words(xargs_arguments(words))
        if args and args[0] == "rm" and delete_targets(args) is not None:
            return "xargs recursive rm", len(words) - len(args)
    return None


def destructive_substitution(command):
    from shell_read import command_words, leading_words, segments

    for match in re.finditer(r"(?=\$\(([^)]*)\)|`([^`]*)`)", command):
        inner = match[1] if match[1] is not None else match[2]
        for segment in segments(inner):
            words = leading_words(command_words(segment))
            if words and words[0] == "rm" and delete_targets(words) is not None:
                return "$(...) substitution" if match[1] is not None else "backtick substitution"
    return None


def unread_git_kinds(words, allow_amend):
    arguments, _, _ = git_arguments(words, None)
    if not arguments:
        return []
    subcommand, *args = arguments
    subcommand = subcommand.lower()
    options, explicit_paths = split_at_separator(args)
    return git_kinds(subcommand, args, options, explicit_paths, strict=False, allow_amend=allow_amend)


def measurement_segment(segment, tool_name):
    from shell_read import command_parts, command_words, syntax_segment

    syntax, inserted = syntax_segment(segment, tool_name)
    words = command_words(syntax, posix=tool_name == "Bash", keep_quotes=tool_name == "PowerShell")
    return syntax, inserted, command_parts(words, tool_name)


def measured_word_end(segment, syntax, inserted, index, tool_name):
    from shell_read import argument_start, source_position

    end = source_position(argument_start(syntax, index, tool_name), inserted)
    return len(segment[:end].rstrip()) if end is not None else None


def writes_document(words, segment):
    from shell_read import redirections, skip_options

    if words and words[0] == "tee":
        files = words[1:]
        skip_options(files, (), stop_at_separator=True)
        return bool(files)
    if words and words[0] == "cat":
        return any(
            operator[0] in {">", ">>"} and segment[start:operator.start()] in {"", "1", "&"}
            and segment[operator.end():end].strip()
            for start, end, operator in redirections(segment, "Bash")
        )
    return False


def document_heredocs(command, parts, offset=0, *, commit_messages=False):
    from shell_read import command_words, heredoc_bodies, leading_words, without_redirections

    remaining = iter(parts)
    header = next(remaining, None)
    for body in heredoc_bodies(command):
        while header and header[0] + len(header[1]) <= body.opener:
            header = next(remaining, None)
        if header is None:
            return
        position, segment = header
        if position <= body.opener:
            following = command[position + len(segment):].lstrip(" \t\r")
            if not commit_messages and following.startswith("|") and not following.startswith("||"):
                continue
            words = leading_words(command_words(without_redirections(segment, "Bash")))
            if commit_messages:
                arguments, _, _ = git_arguments(words, None) if words[:1] == ["git"] else ([], None, None)
                document = arguments[:1] == ["commit"]
            else:
                document = writes_document(words, segment)
            if document:
                yield body._replace(start=offset + body.start, body_end=offset + body.body_end, end=offset + body.end)


def fallback_substitutions(command, tool_name, documents, offset=0):
    from shell_read import substitutions

    parts = []
    expansions = []
    cursor = 0
    for body in documents:
        start, end = body.start - offset, body.end - offset
        parts.extend((command[cursor:start], re.sub(r"[^\r\n]", " ", command[start:end])))
        cursor = end
        if not body.quoted:
            text = command[start:body.body_end - offset]
            expansions.extend(
                (body.start + left, body.start + right, inner)
                for left, right, inner in substitutions(text, "Bash", heredoc=True)
            )
    parts.append(command[cursor:])
    for left, right, inner in substitutions("".join(parts), tool_name):
        yield offset + left, offset + right, command[right - len(inner) - 1:right - 1]
    yield from expansions


def rm_subcommand(occurrence, words, tool_name):
    from shell_read import command_name, shell_characters, unquote

    if occurrence.previous and command_name(unquote(occurrence.previous)) in RM_SUBCOMMANDS:
        return True
    if not words or words[0] not in RM_SUBCOMMANDS:
        return False
    # A nested command belongs to its own shell context.
    prefix = occurrence.prefix.lstrip("({ \t")
    depth = 0
    for _, char, _ in shell_characters(prefix, tool_name):
        if char in "({":
            depth += 1
        elif char in ")}" and depth:
            depth -= 1
    return depth == 0


def unmeasured_occurrences(segment, tool_name, words, command_end, offset, reached, excluded, allow_amend):
    from shell_read import command_words, syntax_segment, unread_occurrences, without_redirections

    for occurrence in unread_occurrences(segment, tool_name, GUARDED_NAMES, words, command_end):
        if offset + occurrence.end in reached or any(
            start <= offset + occurrence.start < end for start, end in excluded
        ):
            continue
        if occurrence.name == "rm" and rm_subcommand(occurrence, words, tool_name):
            continue
        tail, _ = syntax_segment(occurrence.arguments, tool_name)
        if occurrence.name == "git":
            tail = without_redirections(tail, tool_name)
        args = command_words(tail, posix=tool_name == "Bash")
        while args and args[-1] in (")", "}"):
            args.pop()
        words = [occurrence.name, *args]
        if occurrence.name == "git":
            kinds = unread_git_kinds(words, allow_amend)
        else:
            kinds = ["delete"] if delete_targets(words, tool_name) is not None else []
        for kind in kinds:
            detail = f"{occurrence.line}: {kind} not at a command position the guard can read, unmeasured"
            yield kind, "unmeasured", detail


def substitution_occurrences(command, tool_name, offset, children, reached, legacy, amend_bodies, depth=0):
    from shell_read import heredoc_bodies, segments

    if depth >= 20:
        return
    for start, _, inner in children:
        allow_amend = amend_bodies is not None and not in_heredoc(start, amend_bodies)
        inner_offset = start + (2 if command[start - offset:start - offset + 2] == "$(" else 1)
        parts = list(segments(inner, tool_name, with_offsets=True))
        inner_documents = list(document_heredocs(inner, parts, inner_offset)) if tool_name == "Bash" else []
        nested = list(fallback_substitutions(inner, tool_name, inner_documents, inner_offset))
        excluded = [(body.start, body.end) for body in inner_documents] + [(left, right) for left, right, _ in nested]
        bodies = [(inner_offset + body.start, inner_offset + body.end)
                  for body in heredoc_bodies(inner)] if allow_amend and tool_name == "Bash" else []
        for start, segment in parts:
            syntax, inserted, parsed = measurement_segment(segment, tool_name)
            end = None
            if legacy and parsed.words and parsed.words[0] == "rm" and delete_targets(parsed.words) is not None:
                end = measured_word_end(segment, syntax, inserted, parsed.index, tool_name)
            position = inner_offset + start
            yield from unmeasured_occurrences(segment, tool_name, parsed.words, end, position, reached, excluded,
                                              allow_amend and not in_heredoc(position, bodies))
        yield from substitution_occurrences(inner, tool_name, inner_offset, nested, reached, legacy,
                                            bodies if allow_amend else None, depth + 1)


def bash_group_counts(segment, offset, children):
    from shell_read import BASH_GROUP, shell_characters

    head = BASH_GROUP.match(segment)
    opens = head[0].count("(") if head else 0
    if head and re.match(r"[^()\s]+\s*\)\s*\S", segment[head.end():]):
        opens -= 1
    tail = len(segment.rstrip(" \t)}"))
    closes = 0
    if tail < len(segment):
        closes = sum(
            char == ")" and index >= tail and not any(left <= offset + index < right for left, right, _ in children)
            for index, char, _ in shell_characters(segment, "Bash")
        )
    return opens, closes


def in_heredoc(offset, bodies):
    return any(start <= offset < end for start, end in bodies)


def measure_command(command, cwd, tool_name="Bash", remote=False, depth=0, amend_invalidations=None, *, measure=True):
    from shell_read import (
        NESTED, command_name, command_parts, command_words, heredoc_bodies, leading_words, nested_command,
        segments, substitutions, without_heredocs, without_redirections, xargs_arguments,
    )

    measurements = []
    unmeasured = []
    comments = []
    tokens = []
    reached = set()
    groups = []
    location_stack = []
    closes = 0
    if depth == 0 and AMEND_CANDIDATE.search(command):
        amend_invalidations = AmendInvalidations(set(), {})
    amend_bodies = []
    if tool_name == "Bash" and amend_invalidations is not None:
        amend_bodies = [(body.start, body.end) for body in heredoc_bodies(command)]
    children = list(substitutions(command, tool_name))
    parts = list(segments(command, tool_name, comments, with_offsets=True))
    commit_messages = list(document_heredocs(command, parts, commit_messages=True)) if amend_bodies else []
    if commit_messages:
        masked = command
        for body in commit_messages:
            blank = re.sub(r"[^\r\n]", " ", command[body.start:body.end])
            masked = masked[:body.start] + blank + masked[body.end:]
        comments.clear()
        parts = list(segments(masked, tool_name, comments, with_offsets=True))
        children = list(substitutions(masked, tool_name))
    documents = list(document_heredocs(command, parts)) if tool_name == "Bash" else []
    if commit_messages:
        documents = sorted([*documents, *commit_messages])
    net_children = list(fallback_substitutions(command, tool_name, documents)) if documents else children
    excluded = [(body.start, body.end) for body in documents] + [(left, right) for left, right, _ in net_children]
    expansions = iter(sorted(net_children)) if amend_invalidations is not None else iter(())
    expansion = next(expansions, None)
    substitution = destructive_substitution("; ".join(part for _, part in parts)) if measure else None
    if substitution:
        location = " (target is remote)" if remote else ""
        measurements.append(("delete", "unmeasured", f"{substitution}: delete unmeasured{location}"))
    for offset, segment in parts:
        allow_amend = amend_invalidations is not None and not in_heredoc(offset, amend_bodies)
        if tool_name == "Bash":
            for _ in range(min(closes, len(groups))):
                cwd, location_stack = groups.pop()
            opens, closes = bash_group_counts(segment, offset, children)
            groups.extend((cwd, location_stack.copy()) for _ in range(opens))
        while expansion and expansion[0] < offset + len(segment):
            if depth < 20 and "git" in expansion[2].lower() and not in_heredoc(expansion[0], amend_bodies):
                measure_command(expansion[2], cwd, tool_name, remote, depth + 1, amend_invalidations, measure=False)
            expansion = next(expansions, None)
        syntax, inserted, parsed = measurement_segment(segment, tool_name)
        words = parsed.words
        name = words[0] if words else None
        if name == "git" or name in LOCATION_STACK_COMMANDS:
            operands = without_redirections(syntax, tool_name)
            if operands != syntax:
                syntax = operands
                raw_words = command_words(syntax, posix=tool_name == "Bash", keep_quotes=tool_name == "PowerShell")
                parsed = command_parts(raw_words, tool_name)
                words = parsed.words
        indirect = indirect_delete(words) if measure and words else None
        if measure and name not in NESTED:
            index = parsed.index + (indirect[1] if indirect else 0)
            end = measured_word_end(segment, syntax, inserted, index, tool_name) if words else None
            if end is not None:
                reached.add(offset + end)
            if name == "git" and "rm" in words[1:]:
                arguments, _, _ = git_arguments(words, None)
                if arguments[:1] == ["rm"]:
                    subcommand = index + len(words) - len(arguments)
                    subcommand_end = measured_word_end(segment, syntax, inserted, subcommand, tool_name)
                    if subcommand_end is not None:
                        reached.add(offset + subcommand_end)
            unmeasured.extend(unmeasured_occurrences(segment, tool_name, words, end, offset, reached, excluded, allow_amend))
        if not words:
            continue
        if indirect:
            location = " (target is remote)" if remote else ""
            measurements.append(("delete", "unmeasured", f"{segment}: {indirect[0]}, delete unmeasured{location}"))
            continue
        if name in NESTED:
            inner, inner_tool, inner_remote = nested_command(words)
            if inner and depth < 20:
                measure_inner = measure and CANDIDATE.search(inner) is not None
                if measure_inner or (allow_amend and "git" in inner.lower()):
                    measured, inner_tokens = measure_command(inner, cwd, inner_tool, remote or inner_remote, depth + 1,
                                                             amend_invalidations if allow_amend else None, measure=measure_inner)
                    measurements.extend((kind, count, f"{segment}: {detail}") for kind, count, detail in measured)
                    tokens.extend(inner_tokens)
            continue
        if name in {"cd", "set-location", "sl", "chdir"}:
            cwd = changed_directory(directory_target(words), cwd, remote)
            continue
        if name in LOCATION_STACK_COMMANDS:
            if name in LOCATION_PUSH_COMMANDS:
                target = push_directory_target(words, tool_name)
                destination = changed_directory(target, cwd, remote)
                if destination is not None:
                    location_stack.append(cwd)
                    cwd = destination
                    continue
            else:
                plain_pop = len(words) == 1 or (tool_name == "Bash" and words[1:] == ["--"])
                if plain_pop and location_stack:
                    cwd = location_stack.pop()
                    continue
            cwd = None
            location_stack.clear()
            continue
        if name == "git":
            measured = measure_git(words, cwd, remote, amend_invalidations=amend_invalidations,
                                   allow_amend=allow_amend, measure=measure)
            if measured:
                prefix = len(" ".join(words)) + 2
                detail = segment + ": " + "; ".join(detail[prefix:] for _, _, detail in measured)
                measurements.extend((kind, count, detail) for kind, count, _ in measured)
        elif not measure and allow_amend and name == "xargs":
            arguments = xargs_arguments(words)
            if arguments and command_name(arguments[0]) == "git":
                measure_git(arguments, None, amend_invalidations=amend_invalidations, measure=False)
        elif measure and name in DELETE_NAMES:
            if tool_name != "Bash":
                words = command_words(syntax, posix=False, split_lists=True, keep_quotes=tool_name == "PowerShell")
                words = leading_words(words, tool_name)
            targets = delete_targets(words, tool_name)
            if targets is not None:
                supplied = bool(targets)
                if tool_name == "Bash":
                    targets = brace_targets(targets)
                if targets is not None:
                    targets = [target for target in targets if target]
                    if supplied and not targets:
                        continue
                if remote or cwd is None or not targets:
                    count = "unmeasured"
                    paths = "target is remote" if remote else "unresolved targets or working directory"
                else:
                    targets = preserve_existing_targets(segment, targets, cwd, tool_name)
                    count, paths = measure_delete(targets, cwd, recursive_glob=tool_name == "cmd" and name in {"del", "erase"})
                detail = f"{segment}: {count} files under {paths}"
                measurements.append(("delete", count, detail))
    if not measure:
        return [], []
    if amend_bodies:
        comments = []
        list(segments(without_heredocs(command), tool_name, comments))
    tokens.extend(TOKENS.findall("\n".join(comments)))
    unmeasured.extend(substitution_occurrences(command, tool_name, 0, net_children, reached, substitution,
                                               amend_bodies if amend_invalidations is not None else None))
    return measurements + unmeasured, tokens


def inspect_command(command, cwd, tool_name="Bash"):
    measurements, tokens = measure_command(command, cwd, tool_name)
    totals = {}
    for kind, count, _ in measurements:
        totals[kind] = add_counts(totals[kind], count) if kind in totals else count
    required = {kind: str(totals[kind]) for kind in KINDS if totals.get(kind, 0) != 0}
    if all((kind, count) in tokens for kind, count in required.items()):
        return 0
    lines = ["Destructive command: measured before it runs."]
    details = dict.fromkeys(detail for _, count, detail in measurements if count != 0)
    lines.extend("- " + detail for detail in details)
    lines.extend(
        f"confirm-{kind}={value} does not match the measured {required[kind]}"
        for kind, value in tokens if kind in required and value != required[kind]
    )
    lines.extend([
        "Rerun the same command with the counts appended as a comment:",
        "  # " + " ".join(f"confirm-{kind}={count}" for kind, count in required.items()),
        "A count that does not match what is there now is refused. The count proves the command "
        "was checked; the user's approval rule for irreversible actions still applies.",
    ])
    sys.stderr.write("\n".join(lines) + "\n")
    return 2


def main():
    try:
        payload = read_payload()
        if not payload or payload.get("tool_name") not in {"Bash", "PowerShell"}:
            return 0
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return 0
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip() or not CANDIDATE.search(command):
            return 0
        return inspect_command(command, payload.get("cwd") or os.getcwd(), payload["tool_name"])
    except Exception as error:
        sys.stderr.write(f"destructive_guard: internal error {type(error).__name__}\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
