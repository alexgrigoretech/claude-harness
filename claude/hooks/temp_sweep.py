"""Remove old Chrome and harness test leftovers from the Temp root."""

import argparse
import datetime
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from _common import atomic_write_text, file_lock, hooks_home, read_payload


SCOPED_DIR = re.compile(r"scoped_dir\d+_\d+")
CHROME_DIR = re.compile(r"chrome_\w*Unpacker_BeginUnzipping\d+_\d+|HeadlessChrome\d+")
HARNESS_TEST_DIR_PREFIX = "harness-test-"
GUID_TMP = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.tmp", re.IGNORECASE
)
DEFAULT_AGE_HOURS = 24


def default_root():
    local = os.environ.get("LOCALAPPDATA")
    if local:
        root = Path(local) / "Temp"
        if root.is_dir():
            return root
    return Path(tempfile.gettempdir())


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def has_crx_header(path):
    with path.open("rb") as handle:
        return handle.read(4) in (b"", b"Cr24")


def directory_contents(path, info, scoped):
    newest = info.st_mtime
    files = {}
    pending = [path]
    while pending:
        parent = pending.pop()
        for child in parent.iterdir():
            child_info = os.lstat(child)
            if is_link(child_info):
                return None
            is_dir = stat.S_ISDIR(child_info.st_mode)
            is_file = stat.S_ISREG(child_info.st_mode)
            if scoped and parent == path:
                if is_dir and child.name == "CRX_INSTALL":
                    pass
                elif not (is_file and GUID_TMP.fullmatch(child.name) and has_crx_header(child)):
                    return None
            newest = max(newest, child_info.st_mtime)
            if is_dir:
                pending.append(child)
            elif is_file:
                files[child] = child_info.st_size
    return newest, files


def is_missing(path):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def remove_directory(path, files):
    failed = False

    def retry_read_only(function, failed_path, exc_info):
        nonlocal failed
        if os.name == "nt" and isinstance(exc_info[1], PermissionError) and function in (os.unlink, os.rmdir):
            try:
                info = os.lstat(failed_path)
                if not is_link(info) and info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                    os.chmod(failed_path, stat.S_IWRITE)
                    function(failed_path)
                    return
            except OSError:
                pass
        failed = True

    try:
        shutil.rmtree(path, onerror=retry_read_only)
    except (OSError, RecursionError):
        failed = True
    if not failed or is_missing(path):
        return True, sum(files.values())
    return False, sum(size for child, size in files.items() if is_missing(child))


def sweep(root, *, dry_run=False, max_age_hours=DEFAULT_AGE_HOURS):
    counts = {
        "root": str(root), "dry_run": dry_run, "removed_dirs": 0, "removed_files": 0,
        "bytes_freed": 0, "skipped_young": 0, "skipped_locked": 0, "skipped_unknown": 0,
    }
    cutoff = time.time() - max_age_hours * 3600
    try:
        if is_link(os.lstat(root)):
            counts["skipped_unknown"] += 1
            return counts, 0
        children = list(root.iterdir())
    except FileNotFoundError:
        return counts, 1
    except OSError:
        counts["skipped_locked"] += 1
        return counts, 0

    for path in children:
        scoped = SCOPED_DIR.fullmatch(path.name) is not None
        directory = (
            scoped or CHROME_DIR.fullmatch(path.name) is not None or path.name.startswith(HARNESS_TEST_DIR_PREFIX)
        )
        if not directory and not GUID_TMP.fullmatch(path.name):
            continue
        try:
            info = os.lstat(path)
            if is_link(info):
                counts["skipped_unknown"] += 1
                continue
            if directory:
                if not stat.S_ISDIR(info.st_mode):
                    continue
                contents = directory_contents(path, info, scoped)
                if contents is None:
                    counts["skipped_unknown"] += 1
                    continue
                newest, files = contents
            else:
                if not stat.S_ISREG(info.st_mode):
                    continue
                if not has_crx_header(path):
                    counts["skipped_unknown"] += 1
                    continue
                newest = info.st_mtime
            if newest >= cutoff:
                counts["skipped_young"] += 1
                continue
            if directory:
                removed, size = (True, sum(files.values())) if dry_run else remove_directory(path, files)
                counts["removed_dirs" if removed else "skipped_locked"] += 1
            else:
                if not dry_run:
                    path.unlink()
                size = info.st_size
                counts["removed_files"] += 1
            counts["bytes_freed"] += size
        except OSError:
            counts["skipped_locked"] += 1
    return counts, 0


def read_stamp(path):
    try:
        stamp = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return stamp if isinstance(stamp, dict) else {}


def run_hook():
    try:
        read_payload()
        if sys.platform != "win32":
            return 0
        path = hooks_home() / ".claude" / "local" / "temp-sweep.json"
        today = datetime.date.today().isoformat()
        if read_stamp(path).get("last_run") == today:
            return 0
        with file_lock(path, timeout=0):
            stamp = read_stamp(path)
            if stamp.get("last_run") == today:
                return 0
            stamp["last_run"] = today
            atomic_write_text(path, json.dumps(stamp))
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--run-from-hook"],
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )
    except Exception:
        pass
    return 0


def run_from_hook():
    try:
        if sys.platform == "win32":
            counts, _ = sweep(default_root())
            path = hooks_home() / ".claude" / "local" / "temp-sweep.json"
            with file_lock(path):
                stamp = read_stamp(path)
                stamp["last_result"] = counts
                stamp["finished"] = datetime.datetime.now().astimezone().isoformat()
                atomic_write_text(path, json.dumps(stamp))
    except Exception:
        pass
    return 0


def positive_hours(value):
    try:
        hours = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive number of hours") from None
    if not math.isfinite(hours) or hours <= 0:
        raise argparse.ArgumentTypeError("expected a positive number of hours")
    return hours


def format_size(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:g} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.1f} TB"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-age-hours", type=positive_hours, default=DEFAULT_AGE_HOURS)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--json", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--hook", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--run-from-hook", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.hook:
        return run_hook()
    if args.run_from_hook:
        return run_from_hook()
    if sys.platform != "win32" and args.root is None:
        print("temp_sweep: Windows only, nothing to do")
        return 0
    counts, status = sweep(args.root or default_root(), dry_run=args.dry_run, max_age_hours=args.max_age_hours)
    if args.json:
        print(json.dumps(counts))
    else:
        verb = "would remove" if args.dry_run else "removed"
        print(
            f"temp_sweep: {verb} {counts['removed_dirs']} folders and {counts['removed_files']} files, "
            f"{format_size(counts['bytes_freed'])} freed; skipped {counts['skipped_young']} young, "
            f"{counts['skipped_locked']} locked, {counts['skipped_unknown']} unknown_content (root {counts['root']})"
        )
    return status


if __name__ == "__main__":
    sys.exit(main())
