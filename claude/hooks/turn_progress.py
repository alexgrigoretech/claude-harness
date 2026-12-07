import argparse
from collections import deque
import json
import math
import os
from pathlib import Path
import re
import shlex
from stat import S_ISLNK, S_ISREG
from statistics import median
import sys
import time
from time import sleep
import unicodedata

from _common import (
    append_jsonl, atomic_write_text, emit_context, file_lock, hooks_home, load_machine,
    normalize_session_id, read_payload,
)


SYSTEM_NOTIFICATION_PREFIXES = ("<task-notification", "<system-reminder", "<agent-message")
AGENT_MESSAGE_PREFIX = "Another Claude session sent a message"
LIVE_STATE_MAX_AGE = 43200
LIVE_STATE_MAX_TOTAL_AGE = 172800
PROMPT_WRAPPER_TAGS = (
    "command-name", "command-message", "command-args", "local-command-stdout", "local-command-stderr",
    "local-command-caveat", "bash-input", "bash-stdout", "bash-stderr",
)
TAG_ATTRIBUTES = r"""(?:\s(?:[^<>"'/]|"[^"]*"|'[^']*')*)?"""
PROMPT_TAG = re.compile(rf"</?(?:{'|'.join(PROMPT_WRAPPER_TAGS)}){TAG_ATTRIBUTES}/?>")
COMMAND_MESSAGE = re.compile(rf"<command-message{TAG_ATTRIBUTES}>.*?</command-message\s*>", re.DOTALL)


def now():
    return time.time()


def session_key(value):
    key = normalize_session_id(value)
    return key if key and key.lower() != "job-times" else None


def describe(text):
    if not isinstance(text, str):
        return "prompt"
    return " ".join(text.split()[:10]) or "prompt"


def fresh_state(prompt, now):
    return {
        "state": "working",
        "description": describe(prompt),
        "started_at": now,
        "finished_at": None,
        "steps_done": 0,
        "steps_total": 0,
        "first_estimate_minutes": None,
        "eta_at": None,
    }


def read_json_object(path):
    for attempt in range(5):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError, IsADirectoryError, NotADirectoryError):
            return {}
        except OSError as error:
            # Opening a directory can raise PermissionError on Windows.
            if isinstance(error, PermissionError) and os.path.isdir(path):
                return {}
            if attempt == 4:
                raise
            sleep(0.05 * (attempt + 1))


def finite_nonnegative(value):
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def read_state(path):
    # An empty mapping marks damaged state. None marks an absent file.
    state = read_json_object(path)
    if state is None:
        return None
    if not isinstance(state.get("state"), str) or type(state.get("started_at")) is not int:
        return {}
    defaults = fresh_state("", state["started_at"])
    state = {**defaults, **state}
    if not isinstance(state["description"], str):
        state["description"] = ""
    integer_fields = ("steps_done", "steps_total", "updated_at")
    for field in ("finished_at", "eta_at", "first_estimate_minutes", "minutes", "estimated_at", *integer_fields):
        if field not in state:
            continue
        value = state[field]
        if finite_nonnegative(value) and (field not in integer_fields or type(value) is int):
            continue
        if field in defaults:
            state[field] = defaults[field]
        else:
            del state[field]
    if running_job(state) is None:
        state.pop("job", None)
    return state


def running_job(state):
    job = state.get("job")
    if (
        isinstance(job, dict) and isinstance(job.get("name"), str) and finite_nonnegative(job.get("started_at"))
    ):
        return job
    return None


def filter_job_times(history):
    return {
        name: [duration for duration in durations if finite_nonnegative(duration)]
        for name, durations in history.items()
        if isinstance(durations, list)
    }


def read_job_times(path):
    return filter_job_times(read_json_object(path) or {})


def write_json(path, value):
    text = json.dumps(value, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8")
    atomic_write_text(path, text + "\n")


def calibration(log):
    ratios = deque(maxlen=30)
    try:
        handle = log.open(encoding="utf-8")
    except FileNotFoundError:
        return 1.0
    with handle:
        for line in handle:
            try:
                row = json.loads(line)
                first = row["first_estimate_minutes"]
                if first is not None and first > 0:
                    ratios.append(row["actual_minutes"] / first)
            except (ValueError, KeyError, TypeError):
                continue
    return min(3.0, max(0.5, median(ratios))) if len(ratios) >= 5 else 1.0


def estimate_eta(state, log, *, history=None):
    estimates = []
    job = running_job(state)
    minutes = state.get("minutes")
    estimated_at = state.get("estimated_at")
    if finite_nonnegative(minutes) and finite_nonnegative(minutes * 180) and finite_nonnegative(estimated_at):
        model_eta = int(estimated_at) + int(minutes * (calibration(log) * 60))
        if job and estimated_at >= job["started_at"]:
            return model_eta
        estimates.append(model_eta)
    if job:
        if history is None:
            history = read_job_times(log.with_name("job-times.json"))
        if durations := history.get(job["name"]):
            duration = median(durations)
            if finite_nonnegative(duration):
                estimates.append(int(job["started_at"]) + int(duration))
    return max(estimates, default=None)


def env_number(value, default):
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"[0-9]+", value)):
        return value
    return default


def save_state(path, state, now):
    state["updated_at"] = now
    description = "".join(
        char for char in describe(state["description"])
        if char != "\\" and unicodedata.category(char) not in ("Cc", "Cf", "Cs")
    )
    fields = {
        "STATE": state["state"],
        "DESC": describe(description),
        "STARTED_AT": state["started_at"],
        "FINISHED_AT": state["finished_at"],
        "STEPS_DONE": env_number(state["steps_done"], 0),
        "STEPS_TOTAL": env_number(state["steps_total"], 0),
        "ETA_AT": env_number(state["eta_at"], None),
        "UPDATED_AT": state["updated_at"],
    }
    write_json(path, state)
    atomic_write_text(path.with_suffix(".env"), "".join(
        f"{key}={value if value is not None else ''}\n" for key, value in fields.items()
    ))


def stale_pair(paths, cutoff):
    return all(path.stat().st_mtime < cutoff for path in paths if path.exists())


def prune_states(folder, now, active_path):
    cutoff = now - 7 * 86400
    for key in {path.stem for path in folder.iterdir() if path.suffix in (".json", ".env")}:
        path = folder / f"{key}.json"
        if path == active_path or not session_key(key):
            continue
        paths = [path, path.with_suffix(".env")]
        try:
            if stale_pair(paths, cutoff):
                with file_lock(paths[0], timeout=0):
                    if stale_pair(paths, cutoff):
                        for path in paths:
                            path.unlink(missing_ok=True)
        except OSError:
            continue

    titles_folder = folder.parent / "titles"
    active_title = titles_folder / active_path.with_suffix(".txt").name
    try:
        titles = list(titles_folder.glob("*.txt"))
    except OSError:
        return
    for path in titles:
        if path == active_title:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                with file_lock(path, timeout=0, discard=True):
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
        except OSError:
            continue


def log_finished(log, key, state):
    if state.get("background") is True:
        return
    try:
        with file_lock(log, timeout=2):
            first = state["first_estimate_minutes"]
            append_jsonl(log, {
                "session_id": key,
                "started_at": state["started_at"],
                "finished_at": state["finished_at"],
                "actual_minutes": max(0, state["finished_at"] - state["started_at"]) / 60,
                "first_estimate_minutes": first if finite_nonnegative(first) else None,
            })
            with log.open(encoding="utf-8") as handle:
                rows = deque(handle, maxlen=201)
            rewrite = len(rows) > 200
            if rewrite:
                rows.popleft()
            for index, line in enumerate(rows):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "description" in row:
                    del row["description"]
                    rows[index] = json.dumps(row, ensure_ascii=False) + "\n"
                    rewrite = True
            if rewrite:
                atomic_write_text(log, "".join(rows))
    except TimeoutError:
        return


def project_name(cwd):
    if not isinstance(cwd, str) or not cwd:
        return ""
    start = Path(cwd)
    try:
        for folder in (start, *start.parents):
            git = folder / ".git"
            try:
                mode = git.lstat().st_mode
            except FileNotFoundError:
                continue
            try:
                if S_ISLNK(mode):
                    mode = git.stat().st_mode
                if not S_ISREG(mode):
                    return folder.name
                with git.open("rb") as handle:
                    line = handle.readline().decode("utf-8").rstrip("\r\n")
            except (OSError, ValueError):
                return folder.name
            prefix, _, target = line.partition(" ")
            if prefix == "gitdir:" and target.strip() and "\0" not in target:
                gitdir = (folder / target).resolve()
                if gitdir.parent.name == "worktrees":
                    common = gitdir.parent.parent
                    return common.parent.name if common.name == ".git" else common.name.removesuffix(".git")
            return folder.name
    except (OSError, ValueError):
        pass
    return start.name


def clean_title(name):
    name = "".join(char for char in name if unicodedata.category(char) not in ("Cc", "Cf", "Cs"))
    return " ".join(name.split())


def title_text(base, state, timestamp):
    phase = state.get("state") if state else None
    if phase not in ("working", "waiting"):
        return f"{base} ✓"

    label = f"{base} ⏳" if phase == "waiting" else base
    eta = state.get("eta_at")
    if eta is None:
        return label if phase == "waiting" else f"{base} …"
    left = eta - timestamp
    if left < -1800:
        return label if phase == "waiting" else f"{base} …"
    elapsed = max(0, timestamp - state["started_at"])
    percent = min(95, int(elapsed * 100 // (elapsed + left))) if left > 0 else 95
    return f"{label} ~{percent}%"


def terminal_sequence(path, cwd, state):
    try:
        try:
            base = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            base = project_name(cwd)
        title = title_text(clean_title(base) or "Claude", state, int(now()))
        return "\x1b]2;" + title + "\x07"
    except Exception:
        return None


def finish_turn(path, log, key):
    if not path.is_file():
        return
    with file_lock(path, timeout=2):
        timestamp = int(now())
        state = read_state(path)
        if state is None or (state and state["state"] != "working"):
            return
        log_completion = bool(state)
        if not state:
            state = fresh_state("", timestamp)
        state.update(state="done", finished_at=timestamp)
        save_state(path, state, timestamp)
    if log_completion:
        log_finished(log, key, state)


def hook():
    payload = read_payload()
    if not payload:
        return
    event = payload.get("hook_event_name")
    key = session_key(payload.get("session_id"))
    if not key or event not in ("UserPromptSubmit", "Stop", "PostToolUse"):
        return
    home = hooks_home()
    machine = load_machine(home) or {}
    if machine.get("progress_line") is False:
        return
    title_enabled = machine.get("terminal_title") is not False
    if event == "PostToolUse":
        if not title_enabled or payload.get("tool_name") not in ("Bash", "PowerShell"):
            return
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, str) or not re.search(r"turn_progress\.py[\"']?\s+(set|title)\b", command):
            return

    folder = home / ".claude" / "local" / "progress"
    path = folder / f"{key}.json"
    log = folder / "log.jsonl"
    title_path = folder.parent / "titles" / f"{key}.txt"
    if event != "UserPromptSubmit":
        if event == "Stop":
            finish_turn(path, log, key)
        if title_enabled:
            sequence = terminal_sequence(title_path, payload.get("cwd"), read_state(path))
            if sequence is not None:
                print(json.dumps({"terminalSequence": sequence}))
        return

    with file_lock(path, timeout=2):
        timestamp = int(now())
        prompt = payload.get("prompt")
        prompt = prompt.lstrip() if isinstance(prompt, str) else ""
        notification = prompt.startswith(SYSTEM_NOTIFICATION_PREFIXES) or (
            prompt.startswith(AGENT_MESSAGE_PREFIX) and "<agent-message" in prompt[len(AGENT_MESSAGE_PREFIX):]
        )
        state = read_state(path) if notification else None
        if not (
            state and state["state"] in ("working", "waiting")
            and (updated_at := state.get("updated_at")) is not None
            and timestamp - updated_at <= LIVE_STATE_MAX_AGE
            and timestamp - state["started_at"] <= LIVE_STATE_MAX_TOTAL_AGE
        ):
            if not notification and PROMPT_TAG.match(prompt):
                prompt = PROMPT_TAG.sub(" ", COMMAND_MESSAGE.sub(" ", prompt))
            state = fresh_state("background update" if notification else prompt, timestamp)
            if notification:
                state["background"] = True
        save_state(path, state, timestamp)

    interpreter = shlex.quote(Path(sys.executable).as_posix())
    hook_path = shlex.quote(Path(__file__).resolve().as_posix())
    sequence = terminal_sequence(title_path, payload.get("cwd"), state) if title_enabled else None
    emit_context(event, f'Progress row: for multi-step work run "{interpreter} {hook_path} set --session {key} --desc <ten words> --steps <done>/<total> --minutes <left>" at the start and when a step finishes; add --waiting before ending a turn with background work still running.', terminal_sequence=sequence)
    prune_states(folder, timestamp, path)


class ProgressParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, f"{self.prog}: {' '.join(message.splitlines())}\n")


def step_counts(value):
    if re.fullmatch(r"[0-9]+/[0-9]+", value):
        done, total = map(int, value.split("/"))
        if done <= total:
            return done, total
    raise argparse.ArgumentTypeError("expected done/total with 0 <= done <= total")


def minutes_left(value):
    try:
        minutes = float(value)
    except ValueError:
        minutes = -1
    if minutes < 0 or not math.isfinite(minutes * 180):
        raise argparse.ArgumentTypeError("expected a finite non-negative number of minutes")
    return minutes


def set_progress():
    parser = ProgressParser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser("set", allow_abbrev=False)
    update.add_argument("--session", required=True)
    update.add_argument("--desc")
    update.add_argument("--steps", type=step_counts)
    update.add_argument("--minutes", type=minutes_left)
    update.add_argument("--waiting", action="store_true")
    update.add_argument("--job")
    update.add_argument("--job-done")
    title = commands.add_parser("title", allow_abbrev=False)
    title.add_argument("--session", required=True)
    title.add_argument("--name", required=True)
    args = parser.parse_args()
    key = session_key(args.session)
    if not key:
        (title if args.command == "title" else update).error("invalid session id")

    if args.command == "title":
        name = clean_title(args.name)
        if len(name) > 60:
            title.error("name must be at most 60 characters")
        path = hooks_home() / ".claude" / "local" / "titles" / f"{key}.txt"
        with file_lock(path, discard=True):
            if name:
                atomic_write_text(path, name)
            else:
                path.unlink(missing_ok=True)
        if name and not name.isascii() and sys.stdout.encoding:
            sys.stdout.reconfigure(encoding="utf-8")
        print(f"title set: {name}" if name else "title cleared")
        return

    folder = hooks_home() / ".claude" / "local" / "progress"
    path = folder / f"{key}.json"
    log = folder / "log.jsonl"
    with file_lock(path):
        observed_at = now()
        timestamp = int(observed_at)
        state = read_state(path) or fresh_state("", timestamp)
        if state["state"] == "done":
            background = state.get("background") is True
            state = fresh_state(state["description"], timestamp)
            if background:
                state["background"] = True
        state.update(state="waiting" if args.waiting else "working", finished_at=None)
        if args.steps is not None or args.minutes is not None:
            state.pop("background", None)
        if args.desc is not None:
            state["description"] = describe(args.desc)
        if args.steps is not None:
            state["steps_done"], state["steps_total"] = args.steps
        if args.minutes is not None:
            state.update(minutes=args.minutes, estimated_at=observed_at)
            if not finite_nonnegative(state["first_estimate_minutes"]):
                state["first_estimate_minutes"] = args.minutes
        finished_job = None
        job = running_job(state)
        if job and args.job_done == job["name"]:
            finished_job = state.pop("job")
        if args.job is not None:
            state["job"] = {"name": args.job, "started_at": observed_at}
        if finished_job:
            history_path = folder / "job-times.json"
            with file_lock(history_path):
                history = read_json_object(history_path) or {}
                job_times = filter_job_times(history)
                name = finished_job["name"]
                durations = job_times.get(name, [])
                duration = max(0, timestamp - int(finished_job["started_at"]))
                # Rewrite only the finished job's list and keep all other entries as found.
                history[name] = job_times[name] = (durations + [duration])[-10:]
                state["eta_at"] = estimate_eta(state, log, history=job_times)
                write_json(history_path, history)
        else:
            state["eta_at"] = estimate_eta(state, log)
        save_state(path, state, timestamp)


def main():
    if len(sys.argv) > 1:
        try:
            set_progress()
        except OSError as error:
            message = " ".join(str(error).split())
            print(f"Could not update progress ({message})", file=sys.stderr)
            return 1
        except Exception as error:
            message = "".join(char for char in str(error) if char.isprintable())[:200]
            print(f"turn_progress.py set: could not update progress ({type(error).__name__}: {message})", file=sys.stderr)
            return 1
    else:
        try:
            hook()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
