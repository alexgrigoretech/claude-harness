import contextlib
import datetime
import json
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from glob import glob
from pathlib import Path

from _common import atomic_write_text, emit_context, file_lock, hooks_home, load_machine, normalize_session_id, nudge_stamp, read_payload


LOW_DISK_BYTES = 10 * 1024**3


def reason(exc):
    text = str(exc).strip().replace("\r", " ").replace("\n", " ")
    return text[:160] or exc.__class__.__name__


def git_run(cwd, arguments, *, timeout=2, allow_exit_one=False):
    completed = subprocess.run(
        ["git"] + arguments,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if allow_exit_one and completed.returncode == 1:
        return None
    if completed.returncode != 0:
        message = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(message or f"git exited {completed.returncode}")
    return completed.stdout.strip()


def start_update_fetch(folder):
    if os.name == "nt":
        detached = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        detached = {"start_new_session": True}
    subprocess.Popen(
        ["git", "-C", str(folder), "fetch", "--quiet", "origin"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"), **detached,
    )


def read_update_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and all(
            key not in state or datetime.date.fromisoformat(state[key]).isoformat() == state[key]
            for key in ("fetched", "checked", "notified")
        ):
            return state
    except (OSError, TypeError, ValueError):
        pass
    return {}


def describe_update(folder, installed, run_git):
    def is_ancestor(commit, ref):
        return run_git(["merge-base", "--is-ancestor", commit, ref], allow_exit_one=True) is not None

    try:
        upstream = run_git(["rev-parse", "--abbrev-ref", "origin/HEAD"])
    except RuntimeError:
        upstream = "origin/main"
    latest = run_git(["rev-parse", "--verify", upstream])
    installed_in_upstream = is_ancestor(installed, upstream)
    installed_in_clone = is_ancestor(installed, "HEAD")
    behind = int(run_git(["rev-list", "--count", f"{installed}..{upstream}"])) if installed_in_upstream else 0
    pending = int(run_git(["rev-list", "--count", f"{installed}..HEAD"])) if installed_in_clone else 0
    if not behind and not pending:
        return None

    branch = run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    on_upstream_branch = branch == upstream.removeprefix("origin/")
    head_in_upstream = on_upstream_branch and is_ancestor("HEAD", upstream)
    head = run_git(["rev-parse", "--verify", "HEAD"]) if pending and head_in_upstream else None
    install = f'python "{folder}/install.py"'
    ask = "Ask first; never update without the user's yes."
    # When HEAD is contained in upstream, matching tips mean the clone already pulled the update.
    upstream_in_clone = head == latest
    pending_install = head is not None and (not behind or upstream_in_clone)
    dirty = (
        on_upstream_branch and (behind or pending_install)
        and bool(run_git(["status", "--porcelain", "--untracked-files=no"]))
    )
    if pending_install and not dirty:
        uninstalled = "commit that was never installed" if pending == 1 else "commits that were never installed"
        notice = (f"Harness clone at {folder} has {pending} {uninstalled} "
                  f'(installed {installed[:7]}, clone {head[:7]}). Say "update harness" to install them.')
        return notice, f"update: {notice} If the user agrees, run: {install}. {ask}"

    if not behind or upstream_in_clone:
        return None
    blocked = None
    if not on_upstream_branch:
        blocked = f"on branch {branch}"
    elif dirty:
        blocked = "uncommitted changes"
    elif not head_in_upstream:
        blocked = f"diverged from {upstream}"
    commits = "commit" if behind == 1 else "commits"
    if blocked:
        notice = (f"Harness is {behind} {commits} behind {upstream}, but {folder} cannot fast-forward "
                  f"({blocked}); update it by hand.")
        return notice, f"update: {notice} Explain the reason; do not run git commands to force it."
    notice = (f"Harness update available: {behind} {commits} behind {upstream} "
              f'(installed {installed[:7]}, latest {latest[:7]}). Say "update harness" to install it.')
    return notice, (
        f'update: {notice} If the user agrees, run: git -C "{folder}" pull --ff-only, then {install}. {ask}'
    )


def update_notice(payload):
    try:
        seconds = float(os.environ.get("HARNESS_UPDATE_CHECK_SECONDS", "2"))
    except ValueError:
        seconds = 2
    if not math.isfinite(seconds) or seconds <= 0:
        seconds = 2
    deadline = time.monotonic() + seconds

    def run_git(arguments, *, allow_exit_one=False):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("update check timed out")
        return git_run(folder, arguments, timeout=remaining, allow_exit_one=allow_exit_one)

    try:
        if payload.get("source") not in ("startup", "clear"):
            return None
        local = hooks_home() / ".claude" / "local"
        record = json.loads((local / "installed.json").read_text(encoding="utf-8"))
        folder = Path(record["folder"])
        installed = record["commit"]
        if not folder.is_absolute() or not isinstance(installed, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", installed):
            return None
        if not (folder / ".git").is_dir():
            return None
        path = local / "update-check.json"
        with file_lock(path, timeout=0):
            today = datetime.date.today().isoformat()
            state = read_update_state(path)
            if state.get("fetched") != today:
                with contextlib.suppress(OSError):
                    start_update_fetch(folder)
                state["fetched"] = today
                atomic_write_text(path, json.dumps(state) + "\n")
            if state.get("checked") == today or state.get("notified") == today:
                return None
            update = describe_update(folder, installed, run_git)
            if time.monotonic() >= deadline:
                return None
            state["checked"] = today
            if update is not None:
                state["notified"] = today
            atomic_write_text(path, json.dumps(state) + "\n")
            return update
    except Exception:
        pass
    return None


def process_context():
    own = {os.getpid(), os.getppid()}
    counts = {"codex": 0, "claude": 0, "node": 0}
    if platform.system().lower() == "windows":
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.strip() or "tasklist failed")
        for line in completed.stdout.splitlines():
            fields = line.strip().strip('"').split('\",\"')
            if len(fields) < 2:
                continue
            try:
                pid = int(fields[1])
            except ValueError:
                continue
            if pid in own:
                continue
            image = fields[0].lower()
            if image.startswith("codex"):
                counts["codex"] += 1
            elif image.startswith("claude"):
                counts["claude"] += 1
            elif image == "node.exe":
                counts["node"] += 1
    else:
        completed = subprocess.run(
            ["ps", "-eo", "pid,comm,args"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.strip() or "ps failed")
        for line in completed.stdout.splitlines()[1:]:
            fields = line.strip().split(None, 2)
            if len(fields) < 2:
                continue
            try:
                pid = int(fields[0])
            except ValueError:
                continue
            if pid in own:
                continue
            text = " ".join(fields[1:]).lower()
            if "codex" in text:
                counts["codex"] += 1
            elif "claude" in text:
                counts["claude"] += 1
    present = [f"{name}: {count}" for name, count in counts.items() if count]
    return ", ".join(present) if present else "none"


def expected_identity(machine, cwd, home):
    identities = machine.get("identities")
    if not isinstance(identities, dict):
        return None
    cwd_norm = str(Path(cwd).resolve()).replace("\\", "/").rstrip("/").lower()
    choices = []
    for key, value in identities.items():
        if key == "default" or not isinstance(value, str):
            continue
        expanded = os.path.expanduser(str(key))
        if str(key).startswith("~"):
            expanded = str(home) + str(key)[1:]
        prefix = expanded.replace("\\", "/").rstrip("/").lower()
        if cwd_norm == prefix or cwd_norm.startswith(prefix + "/"):
            choices.append((len(prefix), value))
    if choices:
        return max(choices)[1]
    default = identities.get("default")
    return default if isinstance(default, str) else None


def health_context(health):
    label = str(health.get("label") or "health")
    if health.get("type") != "newest_log":
        raise ValueError(f"unsupported type {health.get('type')}")
    paths = [Path(path) for path in glob(str(health.get("glob", "")))]
    files = [path for path in paths if path.is_file()]
    if not files:
        return f"{label}: no log found"
    newest = max(files, key=lambda path: path.stat().st_mtime)
    age = max(0, int((time.time() - newest.stat().st_mtime) / 3600))
    content = newest.read_text(encoding="utf-8", errors="replace")
    pattern = re.compile(str(health.get("error_regex", "")), re.I)
    errors = sum(1 for line in content.splitlines() if pattern.search(line))
    marker = str(health.get("done_marker", ""))
    completion = "done marker present" if marker and marker in content else "no completion marker"
    return (
        f"{label}: {newest.name} ({age}h ago), {errors} error lines, "
        f"{completion}"
    )


def low_disk_context(home):
    try:
        temp = Path(tempfile.gettempdir())
        home_device, temp_device = (path.stat().st_dev for path in (home, temp))
        home_drive, temp_drive = (path.drive.upper() for path in (home, temp))
        if home_device == temp_device or (home_drive and home_drive == temp_drive):
            checks = [(home, home_device, "home and Temp")]
        else:
            checks = [(home, home_device, "home"), (temp, temp_device, "Temp")]

        warnings = []
        for path, device, label in checks:
            usage = shutil.disk_usage(path)
            if usage.free >= min(LOW_DISK_BYTES, usage.total // 10):
                continue
            volume = path.drive.upper()
            if not volume:
                volume = path.resolve(strict=True)
                while volume != volume.parent and volume.parent.stat().st_dev == device:
                    volume = volume.parent
            if label == "home":
                action = f"Free space on {volume}."
            else:
                action = f"Clear old folders in {temp} or run temp_sweep.py."
            warnings.append(
                f"Low disk: {usage.free / 1024**3:.1f} GB free of {usage.total / 1024**3:.1f} GB on {volume} "
                f"({label}); test suites and builds fail when it fills. {action}"
            )
        return warnings
    except OSError:
        return []


def build_context(payload):
    lines = []
    try:
        cwd = str(payload.get("cwd") or os.getcwd())
        lines.append(f"cwd: {cwd}")
    except Exception as exc:
        cwd = os.getcwd()
        lines.append(f"cwd: unavailable ({reason(exc)})")

    is_repo = False
    try:
        is_repo = git_run(cwd, ["rev-parse", "--is-inside-work-tree"]) == "true"
        if is_repo:
            lines.append(f"branch: {git_run(cwd, ['rev-parse', '--abbrev-ref', 'HEAD'])}")
        else:
            lines.append("branch: not a git repo")
    except Exception as exc:
        message = reason(exc).lower()
        if "not a git repository" in message:
            lines.append("branch: not a git repo")
        else:
            lines.append(f"branch: unavailable ({reason(exc)})")

    if is_repo:
        try:
            try:
                output = git_run(
                    cwd,
                    [
                        "reflog", "-3", "--date=relative",
                        "--format=%h %gd %gs (%cr)",
                    ],
                )
            except Exception:
                output = git_run(cwd, ["reflog", "-3"])
            lines.append("reflog: " + " | ".join(output.splitlines()))
        except Exception as exc:
            lines.append(f"reflog: unavailable ({reason(exc)})")
        try:
            dirty = git_run(cwd, ["status", "--porcelain"])
            count = len(dirty.splitlines()) if dirty else 0
            lines.append(f"dirty: {count} files")
        except Exception as exc:
            lines.append(f"dirty: unavailable ({reason(exc)})")

    try:
        lines.append(f"agents: {process_context()}")
    except Exception as exc:
        lines.append(f"agents: unavailable ({reason(exc)})")

    newest = None
    handoff_failed = False
    try:
        handoffs = [path for path in Path(cwd).glob("HANDOFF-*.md") if path.is_file()]
        if handoffs:
            newest = max(handoffs, key=lambda path: path.stat().st_mtime)
            lines.append(f"handoff: {newest}")
        else:
            lines.append("handoff: none")
    except Exception as exc:
        handoff_failed = True
        lines.append(f"handoff: unavailable ({reason(exc)})")

    home = hooks_home()
    lines.extend(low_disk_context(home))
    if payload.get("source") == "compact":
        if handoff_failed:
            lines.insert(0, "compacted: the context was just compacted; the handoff lookup failed, check the working folder for HANDOFF files before continuing")
        elif newest is not None:
            lines.insert(0, f"compacted: the context was just compacted; read {newest} before continuing, it is the newest handoff in this folder")
        else:
            lines.insert(0, "compacted: the context was just compacted and no handoff exists in this folder; the pre-compaction detail is gone, rely on the summary")
        try:
            session_id = normalize_session_id(payload.get("session_id"))
            if session_id is not None:
                stamp = nudge_stamp(home, session_id)
                with contextlib.ExitStack() as stack:
                    try:
                        stack.enter_context(file_lock(stamp, timeout=2.0, discard=True))
                    except OSError:
                        pass
                    stamp.unlink(missing_ok=True)
                    try:
                        stamp.with_name(stamp.name + ".write-error").unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            pass
    try:
        identity = git_run(cwd, ["config", "user.email"]) if is_repo else "unknown"
        try:
            machine = load_machine(home)
            if machine is None:
                expected = "no machine.json"
                mismatch = ""
            else:
                expected = expected_identity(machine, cwd, home) or "unknown"
                mismatch = " MISMATCH" if identity != "unknown" and expected != "unknown" and identity != expected else ""
            lines.append(f"identity: {identity}; expected: {expected}{mismatch}")
        except Exception as exc:
            lines.append(f"identity: {identity}; expected: unavailable ({reason(exc)})")
    except Exception as exc:
        lines.append(f"identity: unavailable ({reason(exc)})")

    try:
        machine = load_machine(home)
        health = machine.get("health") if machine else None
        if health is not None:
            if not isinstance(health, dict):
                raise ValueError("health is not an object")
            lines.append(f"health: {health_context(health)}")
    except Exception as exc:
        lines.append(f"health: unavailable ({reason(exc)})")
    return "\n".join(lines)


def main():
    payload = read_payload()
    if payload is None:
        return 0
    try:
        context = build_context(payload)
    except Exception as exc:
        context = f"session context: unavailable ({reason(exc)})"
    update = update_notice(payload)
    if update is None:
        emit_context("SessionStart", context)
    else:
        notice, line = update
        emit_context("SessionStart", context + "\n" + line, system_message=notice)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
